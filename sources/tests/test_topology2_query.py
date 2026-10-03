"""Query semantics, full declaration coverage, real lazy Live and cursor isolation."""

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


def path(value):
    """Make a path expression without obscuring test query syntax."""
    return {"path": value}


def literal(value):
    """Make an explicit JSON literal, including null and exact decimals."""
    return {"literal": value}


def op(name, *args):
    """Make one expression from the documented operator grammar."""
    return {"op": name, "args": list(args)}


def select(**columns):
    """Preserve selected column order in a test query."""
    return [{"name": name, "value": value} for name, value in columns.items()]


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
        """Exercise named-query projection/validation instead of mocking Live properties."""
        calls.append(lines)
        name_prefix = (
            "Filter: name = " if lines[0] == "GET hosts" else "Filter: host_name = "
        )
        name = next(
            line[len(name_prefix) :] for line in lines if line.startswith(name_prefix)
        )
        if name in fault:
            raise LivestatusError(fault[name])
        columns = next(
            line[9:].split() for line in lines if line.startswith("Columns: ")
        )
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
        return [[values[column] for column in columns]]

    monkeypatch.setattr(type(reader), "_request", wire)
    service = GraphQueryService(repository, Topology2QuerySettings(page_size=2))
    return service, repository, snapshot, calls, fault


async def query(environment, **parts):
    """Execute one independently observed request within the same test scope."""
    return await environment[0].query(
        {"operation": "query", "from": {"root": "hosts", "as": "h"}, **parts},
        scope="turn",
    )


def test_complete_catalogue_documents_every_declared_field_and_live_binding():
    schema = QuerySchema(default_catalogue())
    description = schema.description()
    for kind, spec in schema.kinds.items():
        assert spec["description"]
        for name, field in spec["fields"].items():
            assert len(field["description"]) > 15, (kind, name)
            if "live_alias" not in field:
                assert field["description"] in description
    assert set(schema.roots) == {field.name for field in fields(Snapshot)}
    assert set(schema.kinds["Run"]["fields"]) == {field.name for field in fields(Run)}
    assert schema.kinds["Memory"]["fields"]["live"]["type"] == "MemoryLive"
    assert schema.kinds["Controller"]["fields"]["class"]["description"]
    assert "observed_at" not in schema.kinds["Host"]["fields"]
    assert "observed_at" in schema.kinds["HostLive"]["fields"]


async def test_static_projection_sorts_preserves_zero_and_does_not_read_live(
    environment,
):
    result = await query(
        environment,
        select=select(host=path("h.name"), ram=path("h.hardware.memory.usable_bytes")),
        order_by=[{"column": "ram", "direction": "desc"}],
    )
    assert result["rows"] == [
        {"host": "alpha", "ram": 512},
        {"host": "beta", "ram": 256},
    ]
    assert result["next_cursor"]
    last = await environment[0].query(
        {"operation": "continue", "cursor": result["next_cursor"]}, scope="turn"
    )
    assert last["rows"] == [{"host": "gamma", "ram": None}]
    assert last["delivery_complete"]
    assert not result["query_complete"]
    assert environment[3] == []


async def test_recursive_paths_literal_map_keys_and_controller_alias(environment):
    result = await query(
        environment,
        pre_where=op("eq", path("h.name"), literal("alpha")),
        select=select(
            controller=path("h.hardware.controllers.nvme.class"),
            export=path(
                "h.storage.zfs.tank.filesystems.home.filesystems.user.nfs_export"
            ),
            service=path(
                ["h", "services", "check.Memory.with.dots", "checkmk_description"]
            ),
            names=path(
                [
                    "h",
                    "network",
                    "interfaces",
                    "eth0",
                    "addresses",
                    "192.0.2.1",
                    "dns_names",
                ]
            ),
        ),
    )
    assert result["rows"] == [
        {"controller": "NVMe", "export": True, "service": "Memory", "names": ["alpha"]}
    ]
    assert result["query_complete"]


async def test_correlated_quantifiers_and_empty_all(environment):
    result = await query(
        environment,
        where={
            "op": "any",
            "collection": path("h.network.interfaces"),
            "as": "i",
            "where": op(
                "and",
                op("eq", path("i.name"), literal("eth0")),
                op("eq", path("i.network_id"), literal("lan")),
            ),
        },
        select=select(host=path("h.name")),
    )
    assert result["rows"] == [{"host": "alpha"}]
    none = await query(
        environment,
        where={
            "op": "all",
            "collection": path("h.network.interfaces"),
            "as": "i",
            "where": op("eq", path("i.name"), literal("no-match")),
        },
        select=select(host=path("h.name")),
    )
    assert none["rows"] == [{"host": "beta"}, {"host": "gamma"}]


async def test_explicit_left_and_cross_root_joins_preserve_keys(environment):
    result = await query(
        environment,
        pre_where=op("eq", path("h.name"), literal("alpha")),
        joins=[
            {"from": path("h.network.interfaces"), "as": "i"},
            {
                "from": {"root": "subnets"},
                "as": "n",
                "type": "left",
                "on": op("eq", path("i.network_id"), path("n.$key")),
            },
        ],
        select=select(interface=path("i.$key"), cidr=path("n.cidr")),
    )
    assert result["rows"] == [
        {"interface": "eth0", "cidr": "192.0.2.0/24"},
        {"interface": "eth1", "cidr": None},
    ]
    assert result["coverage"]["unknown_joins"] == 1


async def test_aggregation_having_and_input_coverage(environment):
    result = await query(
        environment,
        group_by=[{"name": "platform", "value": path("h.platform")}],
        aggregates=[
            {"name": "hosts", "op": "count_distinct", "value": path("h.asset")},
            {
                "name": "ram",
                "op": "sum",
                "value": path("h.hardware.memory.usable_bytes"),
            },
        ],
        having=op("ge", path("r.hosts"), literal(3)),
    )
    assert result["rows"] == [
        {"platform": "linux", "hosts": 3, "ram": {"decimal": "768"}}
    ]
    assert result["aggregate_coverage"][1]["omitted"] == 1
    assert not result["query_complete"]


async def test_empty_ungrouped_aggregates_are_defined(environment):
    result = await query(
        environment,
        where=literal(False),
        aggregates=[
            {"name": "count", "op": "count"},
            {
                "name": "sum",
                "op": "sum",
                "value": path("h.hardware.memory.usable_bytes"),
            },
        ],
    )
    assert result["rows"] == [{"count": 0, "sum": None}]


async def test_live_prefilter_reuses_owner_observation_and_new_query_is_fresh(
    environment,
):
    request = {
        "pre_where": op("eq", path("h.name"), literal("alpha")),
        "select": select(
            state=path("h.live.state"),
            alias=path("h.state"),
            output=path("h.live.plugin_output"),
            timestamp=path("h.live.last_check"),
        ),
    }
    first = await query(environment, **request)
    second = await query(environment, **request)
    assert first["rows"][0]["state"] == first["rows"][0]["alias"] == 0
    assert first["rows"][0]["output"] != second["rows"][0]["output"]
    assert len(environment[3]) == 2
    assert first["live_provenance"][0]["observed_at"]
    assert first["coverage"]["live_source_reads"] == 1


async def test_component_metrics_sources_exact_decimal_and_duplicate_labels(
    environment,
):
    result = await query(
        environment,
        pre_where=op("eq", path("h.name"), literal("alpha")),
        select=select(
            usage=path("h.hardware.memory.live.mem_used_percent"),
            precise=path(
                ["h", "hardware", "memory", "metrics", "Memory", "precise", "value"]
            ),
            sources=path("h.hardware.memory.live.sources"),
            duplicates=path(
                ["h", "services", "check.Memory.with.dots", "metrics", "observations"]
            ),
        ),
    )
    assert result["rows"][0]["usage"] == 50
    assert result["rows"][0]["precise"] == {
        "decimal": "0.12345678901234567890123456789"
    }
    assert result["rows"][0]["sources"][0]["observation"]["observed_at"]
    assert [item["name"] for item in result["rows"][0]["duplicates"]][-2:] == [
        "same",
        "same",
    ]
    duplicate = await query(
        environment,
        pre_where=op("eq", path("h.name"), literal("alpha")),
        select=select(
            value=path(
                ["h", "services", "check.Memory.with.dots", "metrics", "same", "value"]
            )
        ),
    )
    assert duplicate["rows"] == [{"value": None}]
    assert "ambiguous metric" in duplicate["issues"][0]["reason"]


async def test_live_failure_retains_valid_rows_and_reports_unknown_filter(environment):
    environment[4]["beta"] = "socket unavailable"
    result = await query(
        environment,
        where=op("eq", path("h.live.state"), literal(0)),
        select=select(host=path("h.name")),
    )
    assert result["rows"] == [{"host": "alpha"}, {"host": "gamma"}]
    assert result["coverage"]["unknown_filters"] == 1
    assert not result["query_complete"]


async def test_cursor_pins_generation_live_and_is_idempotent_scope_isolated(
    environment,
):
    first = await query(
        environment,
        select=select(name=path("h.name"), output=path("h.live.plugin_output")),
    )
    calls = len(environment[3])
    environment[1]._resident = ResidentGraph(Snapshot(), "g2", "other-time")
    service = environment[0]
    request = {"operation": "continue", "cursor": first["next_cursor"]}
    denied = await service.query(request, scope="different-turn")
    assert "cursor_expired_or_unknown" in denied["error"]
    last = await service.query(request, scope="turn")
    replay = await service.query(request, scope="turn")
    assert last == replay
    assert last["generation"] == "g1"
    assert len(environment[3]) == calls


async def test_source_switches_schema_and_unknown_live(environment):
    service = environment[0]
    schema = await service.query(
        {"operation": "schema", "kinds": ["MemoryLive"]},
        scope="turn",
        static_enabled=False,
        live_enabled=False,
    )
    assert list(schema["kinds"]) == ["MemoryLive"]
    request = {
        "operation": "query",
        "from": {"root": "hosts", "as": "h"},
        "select": select(name=path("h.name"), state=path("h.live.state")),
    }
    denied = await service.query(request, scope="turn", static_enabled=False)
    assert denied["error"] == "source_disabled"
    result = await service.query(request, scope="turn", live_enabled=False)
    assert result["rows"][0] == {"name": "alpha", "state": None}
    assert not result["query_complete"]
    assert not environment[3]


@pytest.mark.parametrize(
    "parts",
    [
        {"select": select(x=path("h.not_a_field"))},
        {"select": select(x=path("h.__dict__"))},
        {"select": select(x=op("eval", literal("1+1")))},
        {
            "joins": [{"from": {"root": "subnets"}, "as": "s"}],
            "select": select(x=path("h.name")),
        },
        {
            "where": op("eq", path("h.services.*.kind"), literal("checkmk_check")),
            "select": select(x=path("h.name")),
        },
        {"order_by": [{"column": "wrong"}], "select": select(x=path("h.name"))},
    ],
)
async def test_invalid_queries_are_actionable_and_do_not_read_live(environment, parts):
    result = await query(environment, **parts)
    assert "error" in result
    assert not result["query_complete"]
    assert not environment[3]


async def test_every_snapshot_root_is_readable_with_compound_keys_and_candidate_sets(
    environment,
):
    service, _, snapshot, _, _ = environment
    result = await service.query(
        {
            "operation": "query",
            "from": {"root": "graph", "as": "g"},
            "select": select(graph=path("g.$value")),
        },
        scope="turn",
    )
    if "row_fragment" in result:
        fragments = [result["row_fragment"]["json_text"]]
        while result["next_cursor"]:
            result = await service.query(
                {"operation": "continue", "cursor": result["next_cursor"]}, scope="turn"
            )
            fragments.append(result["row_fragment"]["json_text"])
        graph = json.loads("".join(fragments))["graph"]
    else:
        graph = result["rows"][0]["graph"]
    assert set(graph) == {field.name for field in fields(snapshot)}
    assert graph["runs"][0]["key"] == [next(iter(snapshot.hosts)), "inventory"]
    assert len(graph["by_name"]["shared"]) == 3
    assert not environment[3]


async def test_execution_budgets_never_return_partial_aggregate_totals(environment):
    environment[0].limits = Topology2QuerySettings(max_rows=1)
    result = await query(environment, aggregates=[{"name": "count", "op": "count"}])
    assert "row_limit" in result["error"]
    assert result["rows"] == []
    environment[0].limits = Topology2QuerySettings(max_live_reads=1)
    result = await query(environment, select=select(state=path("h.live.state")))
    assert "live_read_limit" in result["error"]
    assert len(environment[3]) == 1


async def test_large_cell_fragments_are_lossless_and_next_cursor_changes(environment):
    environment[0].limits = Topology2QuerySettings(page_chars=256)
    text = 'Значение \\"\n' * 400
    result = await query(
        environment,
        pre_where=op("eq", path("h.name"), literal("alpha")),
        select=select(text=literal(text)),
    )
    chunks, cursors = [], set()
    while True:
        chunks.append(result["row_fragment"]["json_text"])
        if not result["next_cursor"]:
            break
        assert result["next_cursor"] not in cursors
        cursors.add(result["next_cursor"])
        result = await environment[0].query(
            {"operation": "continue", "cursor": result["next_cursor"]}, scope="turn"
        )
    assert json.loads("".join(chunks)) == {"text": text}


async def test_null_missing_zero_three_valued_logic(environment):
    result = await query(
        environment,
        pre_where=op("eq", path("h.name"), literal("gamma")),
        select=select(
            exists=op("exists", path("h.hardware.memory.usable_bytes")),
            zero=op("coalesce", path("h.hardware.memory.usable_bytes"), literal(0)),
            null_exists=op("exists", literal(None)),
            null=op("is_null", literal(None)),
            conjunction=op(
                "and",
                literal(False),
                op("eq", path("h.hardware.memory.usable_bytes"), literal(0)),
            ),
            disjunction=op(
                "or",
                literal(True),
                op("eq", path("h.hardware.memory.usable_bytes"), literal(0)),
            ),
        ),
    )
    assert result["rows"] == [
        {
            "exists": False,
            "zero": 0,
            "null_exists": True,
            "null": True,
            "conjunction": False,
            "disjunction": True,
        }
    ]


async def test_exact_decimal_literals_and_numeric_order(environment):
    result = await query(
        environment,
        pre_where=op("eq", path("h.name"), literal("alpha")),
        select=select(
            equal=op("eq", literal({"decimal": "0.125"}), literal(0.125)),
            sum=op("add", literal({"decimal": "0.1"}), literal({"decimal": "0.2"})),
        ),
    )
    assert result["rows"] == [{"equal": True, "sum": {"decimal": "0.3"}}]
    assert Decimal(result["rows"][0]["sum"]["decimal"]) == Decimal("0.3")


async def test_arithmetic_does_not_round_long_finite_decimal_values(environment):
    value = "123456789012345678901234567890.123456789012345678901234567890"
    result = await query(
        environment,
        pre_where=op("eq", path("h.name"), literal("alpha")),
        select=select(
            sum=op("add", literal({"decimal": value}), literal(0)),
            null=op("coalesce", literal(None), literal(None)),
        ),
    )
    assert result["rows"] == [{"sum": {"decimal": value}, "null": None}]


async def test_model_tool_registration_source_policy_and_continuation_budget(
    environment, monkeypatch
):
    from nerdush.agent import tool_execution
    from nerdush.agent.tools import INTERNAL_RUNTIME_TOOL_NAMES, build_agent_tools
    from nerdush.config import ToolLoggingSettings
    from nerdush.tool_runtime import tool_request_scope

    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        enable_model_consultation=False,
        topology2=environment[1],
        topology2_query=Topology2QuerySettings(page_size=1),
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="json",
    )
    tool = next(item for item in tools if item.name == "query_topology2")
    assert tool.name not in INTERNAL_RUNTIME_TOOL_NAMES
    assert "mem_used_percent" in tool.description
    assert "TopologyRepository" not in tool.description

    def legacy_projection(*args, **kwargs):
        raise AssertionError("topology2 evidence must never consult another topology")

    monkeypatch.setattr(tool_execution, "project_static_model_view", legacy_projection)
    with tool_request_scope(
        "turn",
        max_model_tool_calls=10,
        max_identical_model_tool_calls=1,
        enabled_collector_sources=frozenset({"cache"}),
    ) as state:
        state.static_topology_snapshot = object()
        state.model_input_available_tokens = 10000
        first = json.loads(
            await tool.ainvoke(
                {
                    "request": {
                        "operation": "query",
                        "from": {"root": "hosts", "as": "h"},
                        "select": select(name=path("h.name")),
                    }
                }
            )
        )
        names = [first["rows"][0]["name"]]
        while first["next_cursor"]:
            first = json.loads(
                await tool.ainvoke(
                    {
                        "request": {
                            "operation": "continue",
                            "cursor": first["next_cursor"],
                        }
                    }
                )
            )
            names.append(first["rows"][0]["name"])
        assert names == ["alpha", "beta", "gamma"]
        disabled = json.loads(
            await tool.ainvoke(
                {
                    "request": {
                        "operation": "query",
                        "from": {"root": "hosts", "as": "h"},
                        "select": select(state=path("h.live.state")),
                    }
                }
            )
        )
        assert not disabled["query_complete"]
        assert not environment[3]


async def test_expired_cursor_and_result_size_limit(environment, monkeypatch):
    result = await query(environment, select=select(host=path("h.name")))
    monkeypatch.setattr("nerdush.topology2.query.time.monotonic", lambda: float("inf"))
    expired = await environment[0].query(
        {"operation": "continue", "cursor": result["next_cursor"]}, scope="turn"
    )
    assert "cursor_expired_or_unknown" in expired["error"]
    monkeypatch.undo()
    environment[0].limits = Topology2QuerySettings(max_result_bytes=1024)
    result = await query(environment, select=select(text=literal("x" * 2048)))
    assert "result_size_limit" in result["error"]
    assert not result["rows"]
