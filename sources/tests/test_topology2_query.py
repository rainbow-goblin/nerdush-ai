"""Query semantics, full declaration coverage, real lazy Live and cursor isolation."""

import asyncio
import json
from dataclasses import fields
from decimal import Decimal

import pytest
from nerdush.config import Topology2QuerySettings
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.livestatus import LivestatusError, build_reader
from nerdush.topology2.model import Run, Snapshot
from nerdush.topology2.query import GraphQueryService
from nerdush.topology2.query_schema import QuerySchema
from nerdush.topology2.records import (
    Address,
    Controller,
    Dataset,
    Hardware,
    Host,
    Interface,
    Memory,
    MonitoringTarget,
    NetworkSection,
    Service,
    Subnet,
    ZfsPool,
)
from nerdush.topology2.repository import ResidentGraph, Topology2Repository
from nerdush.topology2.sql import SqlExecution, SqlGeneration


@pytest.fixture
def environment(monkeypatch):
    """Provide only topology2 records and its real reader with fake wire responses."""
    catalogue = default_catalogue()
    reader = build_reader("/unused", catalogue, timeout_seconds=2)
    hosts = {}
    for index, (name, size) in enumerate(
        (("alpha", 512), ("beta", 256), ("gamma", None))
    ):
        asset = f"asset:sha256:{index:064x}"
        host = Host(
            asset=asset,
            name=name,
            identity_anchor="product_uuid",
            platform="linux",
            machine_type="physical",
            criticality="normal",
            hardware=Hardware(memory=Memory(usable_bytes=size)),
        )
        host.services["check.Memory.with.dots"] = Service(
            kind="checkmk_check",
            source="checkmk",
            checkmk_host_name=name,
            checkmk_description="Memory",
            check_command="check_mk-mem_linux",
        )
        hosts[asset] = host
    first = next(iter(hosts.values()))
    first.hardware.controllers["nvme"] = Controller(cls="NVMe", model="storage")
    first.network = NetworkSection(
        interfaces={
            "eth0": Interface(
                name="eth0",
                addresses={"192.0.2.1": Address(prefix=24, dns_names=("alpha",))},
                network_id="lan",
            ),
            "eth1": Interface(name="eth1", addresses={}, network_id=None),
        }
    )
    first.storage.zfs["tank"] = ZfsPool(
        filesystems={"home": Dataset(filesystems={"user": Dataset(nfs_export=True)})}
    )
    snapshot = Snapshot(
        hosts=hosts,
        subnets={"lan": Subnet(cidr="192.0.2.0/24", declaration="configured")},
        monitoring_targets={
            "ping": MonitoringTarget(name="ping", criticality="normal")
        },
        by_name={"shared": set(hosts)},
        runs={
            (first.asset, "inventory"): Run(
                asset=first.asset, function="inventory", attempted_at="t"
            )
        },
    )
    repository = Topology2Repository(reader)
    repository._resident = ResidentGraph(snapshot, "g1", "static-time")
    calls = []
    fault = {}

    async def wire(self, lines):
        """Exercise real batched LQL/projection rather than fake Python properties."""
        calls.append(lines)
        name_prefix = (
            "Filter: name = " if lines[0] == "GET hosts" else "Filter: host_name = "
        )
        names = [
            line[len(name_prefix) :] for line in lines if line.startswith(name_prefix)
        ]
        if any(fault.get(name) == "transport" for name in names):
            raise LivestatusError("transport")
        columns = next(
            line[9:].split() for line in lines if line.startswith("Columns: ")
        )
        rows = []
        for name in names:
            if fault.get(name) == "absent":
                continue
            values = {
                "name": name,
                "host_name": name,
                "description": "Memory",
                "state": 0,
                "hard_state": 0,
                "plugin_output": f"observation-{len(calls)}",
                "long_plugin_output": "details",
                "perf_data": "mem_used_percent=50;80;90 mem_used=10 precise=0.12345678901234567890123456789 same=1 same=2",
                "last_check": 100.0,
                "next_check": 200.0,
                "last_state_change": 50.0,
                "acknowledged": 0,
                "scheduled_downtime_depth": 0,
            }
            row = [values[column] for column in columns]
            rows.extend([row] * (2 if fault.get(name) == "duplicate" else 1))
        return rows

    monkeypatch.setattr(type(reader), "_request", wire)
    service = GraphQueryService(repository, Topology2QuerySettings(page_size=2))
    return service, repository, snapshot, calls, fault


async def query(environment, sql, **parts):
    return await environment[0].query({"sql": sql, **parts}, scope="turn")


def test_complete_generated_catalogue():
    schema = QuerySchema(default_catalogue())
    assert set(schema.roots) == {field.name for field in fields(Snapshot)}
    for spec in schema.kinds.values():
        for field in spec["fields"].values():
            assert field["description"]
            if "live_alias" not in field:
                assert field["description"] in schema.description()
    assert "DuckDB" in schema.description()
    assert "one complete plan" in schema.description()
    assert "zero-based" not in schema.description()


def test_tool_guidance_is_loaded_from_yaml_catalogue():
    """Semantic tool policy can change without adding an instruction to Python."""
    from copy import deepcopy
    from dataclasses import replace

    catalogue = default_catalogue()
    document = deepcopy(catalogue.document)
    document["llm"]["guide"] = "CUSTOM DECLARATIVE QUERY POLICY"
    schema = QuerySchema(replace(catalogue, document=document))
    assert schema.description().startswith("CUSTOM DECLARATIVE QUERY POLICY")
    assert "request at most 7" in schema.description(page_size=7)


def test_missing_tool_policy_is_reported_explicitly():
    """Do not silently substitute a hardcoded instruction for a broken declaration."""
    from copy import deepcopy
    from dataclasses import replace

    catalogue = default_catalogue()
    document = deepcopy(catalogue.document)
    del document["llm"]["guide"]
    with pytest.raises(ValueError, match=r"DuckDB prompt lacks guide"):
        QuerySchema(replace(catalogue, document=document))


async def test_owner_counts_and_nonempty_address_maps_after_join(environment):
    result = await query(
        environment,
        "SELECT count(DISTINCT h.ref) AS hosts, count(DISTINCT i.ref) AS interfaces, "
        "count(DISTINCT i.ref) FILTER (WHERE coalesce(cardinality(i.addresses),0)>0) "
        "AS interfaces_with_addresses FROM hosts h LEFT JOIN interface i ON i.host_ref=h.ref",
    )
    assert result["rows"] == [
        {"hosts": 3, "interfaces": 2, "interfaces_with_addresses": 1}
    ]


async def test_sql_stages_are_correlated_and_do_not_log_query_values(
    environment, caplog
):
    with caplog.at_level("INFO", logger="nerdush.topology2.sql"):
        result = await query(
            environment, "SELECT name FROM hosts WHERE name=?", parameters=["alpha"]
        )
    assert result["row_count"] == 1
    stages = [
        json.loads(record.message.removeprefix("TOPOLOGY2_SQL_STAGE "))
        for record in caplog.records
        if record.message.startswith("TOPOLOGY2_SQL_STAGE ")
    ]
    assert {
        "initialize",
        "index",
        "materialize",
        "bind",
        "select",
        "prepare",
        "collect",
        "finish",
        "execution",
    } <= {stage["stage"] for stage in stages}
    assert all(stage["duration_ms"] >= 0 for stage in stages)
    assert all("request_id" in stage for stage in stages)
    assert "alpha" not in caplog.text and "SELECT name" not in caplog.text


async def test_nested_static_and_native_sql_aggregation(environment):
    result = await query(
        environment,
        "SELECT name,hardware.memory.usable_bytes AS ram FROM hosts ORDER BY name",
        summaries={
            "totals": {
                "sql": "SELECT count(*) AS inputs, count(hardware.memory.usable_bytes) AS known, count(*)-count(hardware.memory.usable_bytes) AS unknown, sum(hardware.memory.usable_bytes) AS total FROM hosts"
            }
        },
    )
    assert result["rows"] == [
        {"name": "alpha", "ram": 512},
        {"name": "beta", "ram": 256},
    ]
    assert result["summaries"]["totals"] == [
        {"inputs": 3, "known": 2, "unknown": 1, "total": 768}
    ]
    assert len(environment[0].result(result["result_ref"], scope="turn")["rows"]) == 3
    assert not environment[3]


async def test_exact_map_keys_and_struct_fields(environment):
    result = await query(
        environment,
        "SELECT services['check.Memory.with.dots'].checkmk_description AS description, hardware.controllers['nvme'].class AS controller FROM hosts WHERE name='alpha'",
    )
    assert result["rows"] == [{"description": "Memory", "controller": "NVMe"}]


async def test_recursive_descendants_and_full_json_edge(environment):
    result = await query(
        environment,
        "WITH RECURSIVE descendants AS (SELECT ref,parent_ref,nfs_export FROM dataset UNION SELECT d.ref,d.parent_ref,d.nfs_export FROM dataset d JOIN descendants p ON p.ref=d.parent_ref) SELECT count(*) AS datasets, count(*) FILTER (WHERE nfs_export) AS exports FROM descendants",
    )
    assert result["rows"] == [{"datasets": 2, "exports": 1}]
    result = await query(
        environment,
        "SELECT storage.zfs['tank'].filesystems['home'].filesystems AS children FROM hosts WHERE name='alpha'",
    )
    assert json.loads(result["rows"][0]["children"]["user"])["nfs_export"] is True


async def test_root_identity_candidates_and_compound_run_key(environment):
    result = await query(environment, "SELECT key,value FROM by_name")
    assert json.loads(result["rows"][0]["key"]) == "shared"
    assert set(result["rows"][0]["value"]) == set(environment[2].hosts)
    result = await query(environment, "SELECT key,function FROM runs")
    assert json.loads(result["rows"][0]["key"])[1] == "inventory"


async def test_batch_live_before_final_sql_and_summaries(environment):
    result = await query(
        environment,
        "SELECT h.name,l.state,l.plugin_output FROM hosts h JOIN host_live l ON l.ref=h.ref ORDER BY h.name",
        live={"sql": "SELECT ref FROM hosts"},
        summaries={
            "states": {
                "sql": "SELECT state,count(*) AS hosts FROM host_live GROUP BY state"
            }
        },
    )
    assert "error" not in result, result
    assert len(environment[3]) == 1
    assert "Or: 3" in environment[3][0]
    assert not any(line.startswith("Limit:") for line in environment[3][0])
    assert result["summaries"]["states"] == [{"state": 0, "hosts": 3}]
    assert result["coverage"]["live_source_reads"] == 1
    assert len(result["live_provenance"]) == 3
    assert result["live_provenance"][0]["last_check"] == 100
    original = result["rows"][0]["plugin_output"]
    continued = await environment[0].query(
        {"operation": "continue", "cursor": result["next_cursor"]}, scope="turn"
    )
    assert continued["rows"][0]["plugin_output"] == original
    assert len(environment[3]) == 1
    assert not hasattr(environment[2], "live_observations")


async def test_component_and_service_share_one_source_batch(environment):
    result = await query(
        environment,
        "SELECT m.mem_used_percent,s.state FROM memory_live m JOIN service s0 ON s0.host_ref=(SELECT host_ref FROM memory WHERE ref=m.ref) JOIN service_live s ON s.ref=s0.ref",
        live={
            "sql": "SELECT ref FROM service UNION ALL SELECT ref FROM memory UNION ALL SELECT ref FROM service"
        },
    )
    assert "error" not in result, result
    assert len(environment[3]) == 1
    assert "And: 2" in environment[3][0] and "Or: 3" in environment[3][0]
    assert result["coverage"]["live_owners"] == 6
    assert result["rows"][0]["mem_used_percent"] == 50.0


async def test_exact_decimal_and_duplicate_metric_occurrences(environment):
    result = await query(
        environment,
        "SELECT metric.name,metric.value,metric.unit FROM service_live, unnest(metrics.observations) AS t(metric) WHERE metric.name IN ('precise','same') ORDER BY metric.name",
        live={"sql": "SELECT ref FROM service WHERE checkmk_host_name='alpha'"},
    )
    assert "error" not in result, result
    stored = environment[0].result(result["result_ref"], scope="turn")["rows"]
    assert len(stored) == 3
    assert stored[0]["value"] == {"decimal": "0.12345678901234567890123456789"}
    assert sorted(Decimal(row["value"]["decimal"]) for row in stored[1:]) == [1, 2]


@pytest.mark.parametrize(
    "fault,state",
    [("absent", "absent"), ("duplicate", "failed"), ("transport", "failed")],
)
async def test_live_gap_states_survive_sql_filters(environment, fault, state):
    environment[4]["alpha"] = fault
    result = await query(
        environment,
        "SELECT * FROM host_live WHERE state=2",
        live={"sql": "SELECT ref FROM hosts WHERE name='alpha'"},
        summaries={
            "coverage": {
                "sql": "SELECT data_state,count(*) AS owners FROM host_live GROUP BY data_state"
            }
        },
    )
    assert "error" not in result, result
    assert result["rows"] == []
    assert result["summaries"]["coverage"] == [{"data_state": state, "owners": 1}]
    assert result["issues"][0]["data_state"] == state
    assert not result["query_complete"]


async def test_disabled_live_has_explicit_state_and_no_source_read(environment):
    result = await environment[0].query(
        {
            "sql": "SELECT data_state,state FROM host_live",
            "live": {"sql": "SELECT ref FROM hosts"},
        },
        scope="turn",
        live_enabled=False,
    )
    assert result["rows"] == [{"data_state": "not_collected", "state": None}] * 2
    assert result["coverage"]["data_states"] == {"not_collected": 3}
    assert not environment[3]


async def test_static_null_has_no_fabricated_absence(environment):
    result = await query(
        environment,
        "SELECT v.data_state FROM value_states v JOIN memory m ON m.ref=v.ref JOIN hosts h ON h.ref=m.host_ref WHERE h.name='gamma' AND v.field='usable_bytes'",
    )
    assert result["rows"] == [{"data_state": "not_collected"}]


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM hosts",
        "SELECT 1; SELECT 2",
        "COPY hosts TO '/tmp/topology2-secret'",
        "SELECT unknown_field FROM hosts",
        "SELECT * FROM old_cards",
        "SELECT * FROM read_csv('/etc/passwd')",
    ],
)
async def test_invalid_sql_has_no_live_side_effects(environment, sql):
    result = await query(environment, sql, live={"sql": "SELECT ref FROM hosts"})
    assert result.get("error"), result
    assert not environment[3]


@pytest.mark.parametrize(
    "live",
    [
        "SELECT name FROM hosts",
        "SELECT 'unknown' AS ref",
        "SELECT ref FROM host_live",
        "SELECT ref FROM hardware",
    ],
)
async def test_invalid_live_selection(environment, live):
    result = await query(environment, "SELECT name FROM hosts", live={"sql": live})
    assert result.get("error"), result
    assert not environment[3]


async def test_rejected_summary_binds_before_source_reads(environment):
    result = await query(
        environment,
        "SELECT name FROM hosts",
        live={"sql": "SELECT ref FROM hosts"},
        summaries={"broken": {"sql": "SELECT nonexistent FROM hosts"}},
    )
    assert result.get("error")
    assert not environment[3]


async def test_real_batch_budget_and_chunking(environment):
    environment[0].limits = Topology2QuerySettings(
        live_batch_size=2, max_live_batches=1
    )
    result = await query(
        environment, "SELECT * FROM host_live", live={"sql": "SELECT ref FROM hosts"}
    )
    assert result["error"] == "live_batch_limit" and not environment[3]
    environment[0].limits = Topology2QuerySettings(
        live_batch_size=2, max_live_batches=2
    )
    result = await query(
        environment, "SELECT * FROM host_live", live={"sql": "SELECT ref FROM hosts"}
    )
    assert "error" not in result and len(environment[3]) == 2


async def test_unrequested_live_is_not_read_implicitly(environment):
    result = await query(
        environment,
        "SELECT h.name,coalesce(l.data_state,'not_collected') AS data_state FROM hosts h LEFT JOIN host_live l ON l.ref=h.ref",
    )
    assert result["rows"][0]["data_state"] == "not_collected"
    assert not environment[3]


async def test_new_plan_is_fresh_and_result_is_scope_isolated(environment):
    service = environment[0]
    request = {
        "sql": "SELECT plugin_output FROM host_live",
        "live": {"sql": "SELECT ref FROM hosts WHERE name='alpha'"},
    }
    first = await service.query(request, scope="one")
    second = await service.query(request, scope="two")
    assert first["rows"] != second["rows"] and len(environment[3]) == 2
    with pytest.raises(ValueError):
        service.result(first["result_ref"], scope="two")
    service.release("one")
    with pytest.raises(ValueError):
        service.result(first["result_ref"], scope="one")


async def test_resident_native_tables_and_live_observations_are_reused_within_ttl(
    environment,
):
    service, repository, snapshot, calls, _ = environment
    limits = Topology2QuerySettings(page_size=10, live_ttl_seconds=45)
    native = SqlGeneration(snapshot, repository.reader, limits)
    repository._resident = ResidentGraph(snapshot, "native", "2026-10-05T00:00:00+00:00", native)
    service.limits = limits
    try:
        first_static = await query(environment, "SELECT name FROM hosts ORDER BY name")
        second_static = await query(environment, "SELECT name FROM hosts ORDER BY name")
        assert first_static["rows"] == second_static["rows"]
        assert not calls

        request = {
            "sql": "SELECT h.name,l.plugin_output FROM hosts h JOIN host_live l USING(ref) ORDER BY h.name",
            "live": {"sql": "SELECT ref FROM hosts"},
        }
        first = await service.query(request, scope="native-one")
        reads = len(calls)
        second = await service.query(request, scope="native-two")
        assert first["rows"] == second["rows"]
        assert reads > 0 and len(calls) == reads
        assert second["coverage"]["live_source_reads"] == 0
        assert second["live_cache"]["ttl_seconds"] == 45
        assert not second["live_cache"]["stale"]
        await native.live_lock.acquire()
        try:
            during_refresh = await asyncio.wait_for(
                service.query(request, scope="native-during-refresh"), timeout=0.5
            )
        finally:
            native.live_lock.release()
        assert during_refresh["rows"] == first["rows"]
    finally:
        native.close()


async def test_failed_native_live_refresh_retains_previous_generation(environment):
    service, repository, snapshot, calls, fault = environment
    limits = Topology2QuerySettings(page_size=10, live_ttl_seconds=45)
    native = SqlGeneration(snapshot, repository.reader, limits)
    repository._resident = ResidentGraph(snapshot, "native", "2026-10-05T00:00:00+00:00", native)
    service.limits = limits
    request = {
        "sql": "SELECT h.name,l.plugin_output FROM hosts h JOIN host_live l USING(ref) ORDER BY h.name",
        "live": {"sql": "SELECT ref FROM hosts"},
    }
    try:
        first = await service.query(request, scope="before-failure")
        assert first["rows"] and not first["live_cache"]["last_refresh_error"]
        fault["alpha"] = "transport"
        await native.ensure_live(limits, force=True)
        reads_after_failure = len(calls)
        second = await service.query(request, scope="after-failure")
        assert second["rows"] == first["rows"]
        assert len(calls) == reads_after_failure
        assert second["live_cache"]["last_refresh_error"]
        assert second["live_cache"]["last_refresh_attempted_at"]
    finally:
        native.close()


async def test_live_refresh_uses_its_own_timeout_budget(environment):
    _, repository, snapshot, _, _ = environment
    build_limits = Topology2QuerySettings(timeout_seconds=2)
    refresh_limits = Topology2QuerySettings(
        timeout_seconds=0.001,
        live_refresh_timeout_seconds=2,
    )
    native = SqlGeneration(snapshot, repository.reader, build_limits)
    try:
        assert await native.ensure_live(refresh_limits, force=True) > 0
        assert native.live_updated is not None
        assert native.live_last_duration_seconds is not None
    finally:
        native.close()


async def test_native_live_refresh_replaces_tables_without_changing_pinned_read(
    environment,
):
    service, repository, snapshot, _, _ = environment
    limits = Topology2QuerySettings(page_size=10, live_ttl_seconds=45)
    native = SqlGeneration(snapshot, repository.reader, limits)
    repository._resident = ResidentGraph(snapshot, "native", "2026-10-05T00:00:00+00:00", native)
    service.limits = limits
    request = {
        "sql": "SELECT plugin_output FROM host_live ORDER BY ref",
        "live": {"sql": "SELECT ref FROM hosts"},
    }
    pinned = None
    try:
        first = await service.query(request, scope="before-refresh")
        pinned = native.connection.cursor()
        pinned.execute("BEGIN TRANSACTION")
        old_rows = pinned.execute(
            "SELECT plugin_output FROM _live.host_live ORDER BY ref"
        ).fetchall()

        await native.ensure_live(limits, force=True)
        assert pinned.execute(
            "SELECT plugin_output FROM _live.host_live ORDER BY ref"
        ).fetchall() == old_rows
        pinned.execute("COMMIT")

        second = await service.query(request, scope="after-refresh")
        assert second["rows"] != first["rows"]
    finally:
        if pinned is not None:
            pinned.close()
        native.close()


async def test_cursors_pin_generation_and_retain_full_rows(environment):
    service, repository, _snapshot, _, _ = environment
    result = await query(environment, "SELECT name FROM hosts ORDER BY name")
    repository._resident = ResidentGraph(Snapshot(), "g2", "new-time")
    more = await service.query(
        {"operation": "continue", "cursor": result["next_cursor"]}, scope="turn"
    )
    assert more["rows"] == [{"name": "gamma"}]
    assert more["generation"] == "g1"
    wrong = await service.query(
        {"operation": "continue", "cursor": result["next_cursor"]}, scope="other"
    )
    assert "error" in wrong


async def test_row_and_retention_bounds(environment):
    service = environment[0]
    service.limits = Topology2QuerySettings(max_rows=2)
    assert "row_limit" in (await query(environment, "SELECT * FROM hosts"))["error"]
    service.limits = Topology2QuerySettings(max_retained_results=1)
    service.begin_scope("turn")
    assert "result_ref" in await query(
        environment, "SELECT count(*) AS hosts FROM hosts"
    )
    assert "result_retention_limit" in (await query(environment, "SELECT 1"))["error"]


async def test_concurrent_plans_have_independent_live_tables(environment):
    results = await asyncio.gather(
        *(
            environment[0].query(
                {
                    "sql": "SELECT count(*) AS hosts FROM host_live",
                    "live": {
                        "sql": "SELECT ref FROM hosts WHERE name=?",
                        "parameters": [name],
                    },
                },
                scope=name,
            )
            for name in ["alpha", "beta"]
        )
    )
    assert all(result["rows"] == [{"hosts": 1}] for result in results)
    assert len(environment[3]) == 2


async def test_cancelled_sql_worker_stops(environment):
    task = asyncio.create_task(
        query(
            environment,
            "SELECT sum(a.i*b.i) FROM range(1000000000) a(i),range(1000000000) b(i)",
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=3)
    assert "result_ref" in await query(environment, "SELECT 1 AS ok")


async def test_sql_deadline_returns_controlled_error(environment):
    environment[0].limits = Topology2QuerySettings(timeout_seconds=0.1)
    result = await query(
        environment,
        "SELECT sum(a.i*b.i) FROM range(1000000000) a(i),range(1000000000) b(i)",
    )
    assert "error" in result and not result["query_complete"]


@pytest.mark.parametrize("state", ["absent", "not_applicable", "failed"])
async def test_static_collector_gap_preserves_state_and_origin(environment, state):
    snapshot = environment[2]
    host = next(host for host in snapshot.hosts.values() if host.name == "gamma")
    snapshot.runs[host.asset, "memory"] = Run(
        asset=host.asset,
        function="memory",
        path="hardware.memory",
        attempted_at="attempt",
        observed_at="observation",
        state=state,
        reason="source-reason",
    )
    result = await query(
        environment,
        "SELECT v.data_state,v.collection_state,v.reason,v.observed_at,v.attempted_at FROM value_states v JOIN memory m ON m.ref=v.ref JOIN hosts h ON h.ref=m.host_ref WHERE h.name='gamma' AND v.field='usable_bytes'",
    )
    assert result["rows"] == [
        {
            "data_state": state,
            "collection_state": state,
            "reason": "source-reason",
            "observed_at": "observation",
            "attempted_at": "attempt",
        }
    ]


async def test_retained_static_value_is_marked_after_failed_run(environment):
    snapshot = environment[2]
    host = next(host for host in snapshot.hosts.values() if host.name == "alpha")
    snapshot.runs[host.asset, "memory"] = Run(
        asset=host.asset,
        function="memory",
        path="hardware.memory",
        attempted_at="new",
        observed_at="old",
        state="failed",
        reason="timeout",
    )
    result = await query(
        environment,
        "SELECT v.data_state,v.collection_state,v.value_retained,v.observed_at,m.usable_bytes FROM value_states v JOIN memory m ON m.ref=v.ref JOIN hosts h ON h.ref=m.host_ref WHERE h.name='alpha' AND v.field='usable_bytes'",
    )
    assert result["rows"] == [
        {
            "data_state": "present",
            "collection_state": "failed",
            "value_retained": True,
            "observed_at": "old",
            "usable_bytes": 512,
        }
    ]


async def test_parameterized_cte_and_literal_question_mark(environment):
    result = await query(
        environment,
        "WITH candidates AS (SELECT * FROM hosts WHERE name=?) SELECT name, '?' AS punctuation FROM candidates",
        parameters=["alpha"],
    )
    assert result["rows"] == [{"name": "alpha", "punctuation": "?"}]


async def test_dynamic_sql_cannot_bypass_relation_contract(environment):
    result = await query(
        environment,
        "SELECT * FROM query('SELECT * FROM hosts')",
        live={"sql": "SELECT ref FROM hosts"},
    )
    assert result["error"] == "dynamic_sql_not_allowed"
    assert not environment[3]


async def test_no_silent_precision_loss_for_large_metric(environment, monkeypatch):
    reader = environment[0].repository.reader
    original = type(reader)._request

    async def wire(self, lines):
        rows = await original(self, lines)
        columns = next(
            line[9:].split() for line in lines if line.startswith("Columns: ")
        )
        for row in rows:
            row[columns.index("perf_data")] = (
                "wide=0.123456789012345678901234567890123456789"
            )
        return rows

    monkeypatch.setattr(type(reader), "_request", wire)
    result = await query(
        environment,
        "SELECT metrics FROM host_live",
        live={"sql": "SELECT ref FROM hosts"},
    )
    assert "decimal_precision_limit" in result["error"]


async def test_oversized_row_is_exact_fragment_and_retained_for_renderer(environment):
    environment[0].limits = Topology2QuerySettings(page_chars=256)
    result = await query(environment, "SELECT repeat('x',1000) AS text")
    pieces = [result["row_fragment"]["json_text"]]
    while result["next_cursor"]:
        result = await environment[0].query(
            {"operation": "continue", "cursor": result["next_cursor"]}, scope="turn"
        )
        pieces.append(result["row_fragment"]["json_text"])
    assert json.loads("".join(pieces)) == {"text": "x" * 1000}
    assert environment[0].result(result["result_ref"], scope="turn")["rows"] == [
        {"text": "x" * 1000}
    ]


async def test_wrong_identity_is_failed_not_a_negative_observation(
    environment, monkeypatch
):
    reader = environment[0].repository.reader
    original = type(reader)._request

    async def wire(self, lines):
        rows = await original(self, lines)
        rows[0][0] = "not-requested"
        return rows

    monkeypatch.setattr(type(reader), "_request", wire)
    result = await query(
        environment,
        "SELECT data_state FROM host_live",
        live={"sql": "SELECT ref FROM hosts WHERE name='alpha'"},
    )
    assert result["rows"] == [{"data_state": "failed"}]
    assert result["coverage"]["data_states"] == {"failed": 1}


async def test_static_collection_state_can_filter_live_selection(environment):
    result = await query(
        environment,
        "SELECT count(*) AS owners FROM host_live",
        live={
            "sql": "SELECT h.ref FROM hosts h JOIN value_states v ON v.ref=h.hardware.memory.ref WHERE v.field='usable_bytes' AND v.data_state='present'"
        },
    )
    assert result["rows"] == [{"owners": 2}]
    assert len(environment[3]) == 1
    assert "Filter: name = gamma" not in environment[3][0]


async def test_row_counts_do_not_silently_omit_unknown_predicates(environment):
    result = await query(
        environment,
        "SELECT name FROM hosts WHERE hardware.memory.usable_bytes>300",
        summaries={
            "coverage": {
                "sql": "SELECT count(*) AS base_rows,count(*) FILTER (WHERE hardware.memory.usable_bytes>300) AS matched_rows,count(*) FILTER (WHERE hardware.memory.usable_bytes IS NULL) AS unknown_filters FROM hosts"
            }
        },
    )
    assert result["rows"] == [{"name": "alpha"}]
    assert result["summaries"]["coverage"] == [
        {"base_rows": 3, "matched_rows": 1, "unknown_filters": 1}
    ]


async def test_cte_can_shadow_its_input_relation(environment):
    result = await query(
        environment,
        "WITH hosts AS (SELECT ref,name FROM hosts WHERE name='alpha') SELECT name FROM hosts",
    )
    assert result["rows"] == [{"name": "alpha"}]


def test_sql_ingest_batch_rows_controls_table_loading(environment):
    repository = environment[0].repository
    execution = SqlExecution(
        repository._resident.snapshot,
        repository.reader,
        Topology2QuerySettings(sql_ingest_batch_rows=2),
        live_enabled=False,
    )

    class TrackingConnection:
        def __init__(self, inner):
            self.inner = inner
            self.inserts = 0

        def execute(self, sql, parameters=None):
            if sql.startswith('INSERT INTO "ingest_probe"'):
                self.inserts += 1
            if parameters is None:
                return self.inner.execute(sql)
            return self.inner.execute(sql, parameters)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    connection = TrackingConnection(execution.connection)
    execution.connection = connection
    try:
        execution.table(
            "ingest_probe",
            {"value": "BIGINT"},
            [{"value": value} for value in range(5)],
        )
        assert connection.inserts == 3
        assert connection.execute('SELECT count(*) FROM "ingest_probe"').fetchone() == (5,)
    finally:
        execution.close()


def test_sql_ingest_batch_bytes_controls_table_loading(environment):
    repository = environment[0].repository
    execution = SqlExecution(
        repository._resident.snapshot,
        repository.reader,
        Topology2QuerySettings(
            sql_ingest_batch_rows=10,
            sql_ingest_batch_bytes=1_024,
        ),
        live_enabled=False,
    )

    class TrackingConnection:
        def __init__(self, inner):
            self.inner = inner
            self.inserts = 0

        def execute(self, sql, parameters=None):
            if sql.startswith('INSERT INTO "ingest_byte_probe"'):
                self.inserts += 1
            if parameters is None:
                return self.inner.execute(sql)
            return self.inner.execute(sql, parameters)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    connection = TrackingConnection(execution.connection)
    execution.connection = connection
    try:
        execution.table(
            "ingest_byte_probe",
            {"value": "VARCHAR"},
            [{"value": str(value) * 700} for value in range(1, 4)],
        )
        assert connection.inserts == 3
        assert connection.execute(
            'SELECT count(*) FROM "ingest_byte_probe"'
        ).fetchone() == (3,)
    finally:
        execution.close()


async def test_native_sql_progress_reports_refresh_then_cache_without_extra_reads(environment):
    from nerdush.agent.progress import progress_callback_scope
    from nerdush.observability import llm_request_context
    service, repository, snapshot, calls, _ = environment
    limits = Topology2QuerySettings(page_size=10, live_ttl_seconds=45)
    native = SqlGeneration(snapshot, repository.reader, limits)
    repository._resident = ResidentGraph(snapshot, "native", "static-time", native)
    service.limits = limits
    request = {"sql": "SELECT h.name,l.plugin_output FROM hosts h JOIN host_live l USING(ref)",
               "live": {"sql": "SELECT ref FROM hosts"}}
    events = []
    try:
        with llm_request_context("progress-query"), progress_callback_scope(events.append):
            first = await service.query(request, scope="first")
            assert "error" not in first
            assert any(e.phase == "live_refresh" and e.status == "completed" for e in events)
            assert any(e.phase == "source_read" and e.status == "completed" for e in events)
            assert any(e.phase == "sql_execute" and e.status == "completed" and e.metadata["rows"] == 3 for e in events)
            reads = len(calls)
            events.clear()
            second = await service.query(request, scope="second")
            assert "error" not in second
        assert len(calls) == reads
        assert not any(e.phase in {"source_read", "live_refresh"} for e in events)
        cache = [e for e in events if e.phase == "live_cache" and e.status == "completed"]
        assert cache and cache[0].metadata["cached"] and not cache[0].metadata["stale"]
        assert cache[0].metadata["ttl_seconds"] == 45
    finally:
        native.close()
