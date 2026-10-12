"""Query semantics, full declaration coverage, real lazy Live and cursor isolation."""

from dataclasses import fields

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

async def query(environment, text, **parts):
    return await environment[0].query({"query": text, **parts}, scope="turn")


def test_catalogue_describes_static_types_without_virtual_live_fields():
    schema = QuerySchema(default_catalogue())
    runtime_fields = set(default_catalogue().declaration.kinds["Snapshot"]["runtime_fields"])
    aliases = set(default_catalogue().declaration.query_aliases.get("Snapshot", {}))
    assert set(schema.roots) == ({field.name for field in fields(Snapshot)} - runtime_fields) | aliases
    assert not set(schema.roots).intersection(runtime_fields)
    assert "live" not in schema.kinds["Host"]["fields"]
    assert "SQL" not in schema.document()
    assert "MATCH (h:Host)" in schema.description()


async def test_full_rows_and_coverage_are_retained_beyond_preview(environment):
    result = await query(environment, "GET hosts\nColumns: name AS host, hardware.memory.usable_bytes AS ram_bytes\nOrderBy: name")
    assert result["row_count"] == 3 and len(result["rows"]) == 2
    retained = environment[0].result(result["result_ref"], scope="turn")
    assert retained["rows"][2] == {"host": "gamma", "ram_bytes": None}
    assert retained["coverage"]["fields"]["ram_bytes"] == {"known": 2, "unknown": 1}
    assert result["generation"] == "g1" and result["static_cache"]["observed_at"] == "static-time"
    assert not environment[3]


async def test_nullable_filter_reports_unknown_instead_of_absence(environment):
    result = await query(environment, "GET hosts\nColumns: name\nFilter: hardware.memory.usable_bytes > 300")
    assert result["rows"] == [{"name": "alpha"}]
    assert result["coverage"]["unknown_filters"] == 1


async def test_missing_comparison_is_not_selected_by_negation(environment):
    result = await query(environment, "GET hosts\nColumns: name\nFilter: hardware.memory.usable_bytes > 300\nNegate:")
    assert result["rows"] == [{"name": "beta"}]
    assert result["coverage"]["unknown_filters"] == 1


async def test_nested_objects_keep_host_owner_and_nullable_fields(environment):
    from nerdush.topology2.records import Gpu
    first = next(iter(environment[2].hosts.values()))
    first.hardware.gpus = {"pci": Gpu(pci_address="01:00.0")}
    result = await query(environment, "GET hosts.hardware.gpus\nColumns: host.name AS host, pci_address, model, vendor")
    assert result["rows"] == [{"host": "alpha", "pci_address": "01:00.0", "model": None, "vendor": None}]
    assert not environment[3]


async def test_recursive_paths_preserve_static_data(environment):
    result = await query(environment, "GET hosts.storage.zfs.filesystems.filesystems\nColumns: host.name AS host, nfs_export")
    assert result["rows"] == [{"host": "alpha", "nfs_export": True}]


async def test_grouping_counts_all_children_and_keeps_unknown_group(environment):
    result = await query(environment, "GET hosts.network.interfaces\nStatsGroupBy: host.name AS host, network_id\nStats: count AS interfaces")
    assert result["rows"] == [{"host": "alpha", "network_id": "lan", "interfaces": 1},
                               {"host": "alpha", "network_id": None, "interfaces": 1}]


async def test_full_scope_aggregates_and_known_count(environment):
    result = await query(environment, "GET hosts\nStats: count AS inputs\nStats: count hardware.memory.usable_bytes AS known\nStats: sum hardware.memory.usable_bytes AS ram_bytes")
    assert result["rows"] == [{"inputs": 3, "known": 2, "ram_bytes": 768}]


async def test_empty_aggregate_is_unknown_rather_than_zero(environment):
    result = await query(environment, "GET hosts\nFilter: name = missing\nStats: count AS inputs\nStats: sum hardware.memory.usable_bytes AS ram_bytes")
    assert result["rows"] == [{"inputs": 0, "ram_bytes": None}]


async def test_arithmetic_and_collection_length_preserve_null(environment):
    result = await query(environment, "GET hosts\nColumns: name, hardware.memory.usable_bytes / 256 AS units, len(hardware.controllers) AS controllers\nOrderBy: name")
    assert result["rows"][0] == {"name": "alpha", "units": 2.0, "controllers": 1}
    assert environment[0].result(result["result_ref"], scope="turn")["rows"][2]["units"] is None


async def test_boolean_groups_and_explicit_limit(environment):
    result = await query(environment, "GET hosts\nColumns: name\nFilter: name = alpha\nFilter: name = beta\nOr: 2\nOrderBy: name desc\nLimit: 1")
    assert result["rows"] == [{"name": "beta"}] and result["selection_limited"]
    assert result["coverage"]["matched"] == 2


@pytest.mark.parametrize("text", [
    "SELECT * FROM hosts", "GET hosts\nColumns: __class__", "GET hosts\nColumns: hardware.memory.unknown",
    "GET hosts\nColumns: __import__('os')", "GET hosts\nColumns: name.upper()", "GET hosts\nColumns: 2 ** 1000000",
    "GET hosts\nFilter: name = alpha\nOr: 2", "GET hosts\nLimit: -1", "GET hosts\nCOMMAND: restart",
    "GET hosts\nFilter: hardware.memory.usable_bytes > wrong", "GET hosts\nColumns: name AS a, platform AS a",
    "GET hosts\nColumns: state", "GET hosts\nColumns: hardware.memory.live",
])
async def test_invalid_queries_are_explicit_and_retain_no_selection(environment, text):
    result = await query(environment, text)
    assert "error" in result and not result["query_complete"]
    assert not environment[0].results and not environment[3]


async def test_schema_discovery_does_not_read_or_require_published_graph(environment):
    service, repository, *_ = environment
    repository._resident = None
    result = await service.query({"operation": "schema", "kinds": ["Host", "Memory"]}, scope="schema")
    assert set(result["kinds"]) == {"Host", "Memory"}
    # GET schema uses the same data-independent boundary.
    result = await service.query({"query": "GET schema Memory"}, scope="schema")
    assert set(result["kinds"]) == {"Memory"}


async def test_source_switch_and_failure_preserve_uncertainty(environment):
    result = await environment[0].query({"query": "GET hosts\nColumns: name"}, scope="off", static_enabled=False)
    assert result["error"] == "source_disabled"
    environment[2].source_failures["inventory"] = "transport"
    result = await query(environment, "GET hosts\nColumns: name")
    assert result["issues"] == [{"source": "inventory", "error": "transport"}]
    assert not result["query_complete"]


async def test_row_and_byte_limits_never_return_partial_success(environment):
    service = environment[0]
    service.limits = service.limits.model_copy(update={"max_rows": 1})
    result = await query(environment, "GET hosts\nColumns: name")
    assert "result_row_limit" in result["error"] and not service.results
    service.limits = service.limits.model_copy(update={"max_rows": 100, "max_result_bytes": 10})
    result = await query(environment, "GET hosts\nColumns: name")
    assert "result_size_limit" in result["error"] and not service.results


async def test_cursor_is_immutable_and_scope_isolated(environment):
    result = await query(environment, "GET hosts\nColumns: name\nOrderBy: name")
    next_page = await environment[0].query({"operation": "continue", "cursor": result["next_cursor"]}, scope="turn")
    assert next_page["rows"] == [{"name": "gamma"}]
    other = await environment[0].query({"operation": "continue", "cursor": result["next_cursor"]}, scope="other")
    assert "error" in other


async def test_map_keys_preserve_ip_addresses_and_owner_context(environment):
    result = await query(environment, "GET hosts.network.interfaces.addresses\nColumns: host.name AS host, key AS ip, prefix")
    assert result["rows"] == [{"host": "alpha", "ip": "192.0.2.1", "prefix": 24}]


async def test_resident_identity_indexes_are_queryable_without_losing_map_keys(environment):
    result = await query(environment, "GET by_name\nColumns: key AS alias, len(value) AS candidates")
    assert result["rows"] == [{"alias": "shared", "candidates": 3}]

