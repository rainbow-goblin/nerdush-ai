"""Compare indexed execution with traversal, including sparse hardware and nulls."""

from copy import copy

import pytest

from nerdush.config import Topology2QuerySettings
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.class_factory import from_mapping
from nerdush.topology2.merge import reindex
from nerdush.topology2.model import Snapshot
from nerdush.topology2.query_language import execute
from nerdush.topology2.query_schema import QuerySchema


@pytest.fixture
def graph():
    """Build repeated models, missing attributes, source patches and both IP families."""
    hosts = {}
    for index, (name, vendor, model, ram) in enumerate([
        ("alpha", "Dell", "PowerEdge R620", 512),
        ("beta", "Dell", "PowerEdge R620", 256),
        ("gamma", "Dell", "PowerEdge R720", None),
        ("delta", None, "PowerEdge R620", 128),
        ("epsilon", "Dell", None, None),
    ]):
        asset = f"asset:sha256:{index:064x}"
        server = {"vendor": vendor, "model": model, "form_factor": "Rack Mount Chassis"}
        server = {key: value for key, value in server.items() if value is not None}
        hosts[asset] = {
            "asset": asset, "name": name, "aliases": [name.upper()],
            "identity_anchor": "product_uuid", "platform": "linux",
            "machine_type": "physical", "device_type": "server", "criticality": "normal",
            "checkmk_address": ["192.0.2.1", "192.0.2.2", "198.51.100.1", "2001:db8::1", "invalid"][index],
            "hardware": {
                "server": server,
                "cpu": {"model": "Xeon", "architecture": "x86_64", "vcpus": 16},
                "memory": {"usable_bytes": ram, "modules": {"DIMM0": {
                    "manufacturer": "Samsung", "part_number": "M1", "type": "DDR4", "size_bytes": 64,
                }}},
                "disks": {"sda": {"vendor": vendor, "model": model, "type": "ssd", "bus": "sata", "size_bytes": 1024, "serial": f"disk-{name}"}},
                "ports": {"eno1": {"name": "eno1", "kind": "physical", "driver": "ixgbe", "speed_mbps": 10000}},
                "gpus": {"pci0": {"pci_address": "0000:01:00.0", "vendor": "NVIDIA", "model": "A100"}} if index == 0 else {},
            },
            "network": {"interfaces": {"eno1": {"name": "eno1", "kind": "physical", "addresses": {
                f"192.0.2.{index + 1}": {"prefix": 24, "dns_names": [name]},
                f"2001:db8::{index + 1}": {"prefix": 64, "dns_names": []},
                f"fe80::{index + 1}%eno1": {"prefix": 64, "dns_names": []},
            }}}},
            "sources": {"ansible_facts": {
                "patch": {"hardware": {"server": server}},
                "metadata": {"adapter": "ansible_facts", "state": "ok"}, "coverage": {},
            }},
        }
    snapshot = from_mapping(Snapshot, {"hosts": hosts})
    reindex(snapshot)
    return snapshot, QuerySchema(default_catalogue()), Topology2QuerySettings()


def compare(graph, query):
    """Require identical rows, ordering, coverage and provenance to the scan path."""
    snapshot, schema, limits = graph
    metrics = {}
    indexed = execute(snapshot, query, schema, limits, metrics=metrics)
    traversal = copy(snapshot)
    traversal.indexes = None
    assert indexed == execute(traversal, query, schema, limits)
    return indexed, metrics


@pytest.mark.parametrize("query", [
    "GET hosts\nColumns: name\nFilter: hardware.server.model contains PowerEdge",
    "GET hosts\nColumns: name\nFilter: hardware.server.model icontains POWEREDGE",
    "GET hosts\nColumns: name\nFilter: hardware.server.model ~ ^PowerEdge R6",
    "GET hosts\nColumns: name\nFilter: hardware.server.model !~~ ^poweredge r6",
    "GET hosts\nColumns: name\nFilter: hardware.cpu.architecture = x86_64\nFilter: hardware.cpu.vcpus >= 16",
    "GET hosts.hardware.server\nColumns: host.name, vendor, model\nFilter: vendor = Dell\nFilter: model = PowerEdge R620",
    "GET hosts.hardware.cpu\nColumns: host.name, model\nFilter: architecture = x86_64\nFilter: model = Xeon",
    "GET hosts.hardware.memory.modules\nColumns: host.name, key\nFilter: type = DDR4\nFilter: size_bytes = 64",
    "GET hosts.hardware.disks\nColumns: host.name, key, model\nFilter: type = ssd\nFilter: bus = sata",
    "GET hosts.hardware.ports\nColumns: host.name, name\nFilter: kind = physical\nFilter: speed_mbps = 10000",
    "GET hosts.hardware.gpus\nColumns: host.name, model\nFilter: vendor = NVIDIA\nFilter: model = A100",
    "GET hosts.sources.patch.hardware.server\nColumns: host.name, vendor, model\nFilter: sourceevidence.metadata.adapter = ansible_facts\nFilter: vendor = Dell\nFilter: model = PowerEdge R620",
    "GET hosts\nColumns: name\nFilter: aliases ~~ ^ALPHA$",
    "GET hosts\nColumns: name\nFilter: aliases !~ ^ALPHA$",
    "GET hosts\nColumns: name\nFilter: checkmk_address in_cidr 192.0.2.0/24",
    "GET hosts\nColumns: name\nFilter: checkmk_address !in_cidr 192.0.2.0/24",
    "GET hosts\nColumns: name\nFilter: checkmk_address in_cidr 2001:db8::/64",
    "GET hosts.network.interfaces.addresses\nColumns: host.name, key\nFilter: key in_cidr 2001:db8::/64",
    "GET hosts.network.interfaces.addresses\nColumns: host.name, key\nFilter: key in_cidr fe80::/64",
    "GET hosts.network.interfaces.addresses\nColumns: host.name, key\nFilter: host.name = alpha\nFilter: key !in_cidr 192.0.2.0/24",
    "GET hosts\nColumns: name\nFilter: len(hardware.disks) = 1\nFilter: hardware.server.model !exists",
    "GET hosts\nStatsGroupBy: hardware.server.vendor\nStats: count AS hosts\nFilter: hardware.server.model contains PowerEdge",
])
def test_supported_hardware_address_and_source_queries_use_indexes(graph, query):
    """Exact and value-dictionary/range lookups must never invoke row predicates."""
    _, metrics = compare(graph, query)
    assert metrics["access"] == "indexed_filter"
    assert metrics["predicate_evaluations"] == 0
    assert metrics["indexed_fields"]


def test_sparse_composite_is_consumed_and_retains_unknown_rows(graph):
    """Missing vendor/model values must not disable the composite or become false."""
    result, metrics = compare(graph, "GET hosts.hardware.server\nColumns: host.name\nFilter: vendor = Dell\nFilter: model = PowerEdge R620")
    assert result["rows"] == [{"host.name": "alpha"}, {"host.name": "beta"}]
    assert result["coverage"]["unknown_filters"] == 2
    assert "hosts.hardware.server:(vendor,model)" in metrics["indexed_fields"]


@pytest.mark.parametrize("filters", [
    "Filter: name = alpha\nFilter: hardware.memory.usable_bytes / 2 >= 200",
    "Filter: hardware.memory.usable_bytes / 2 >= 200\nFilter: name = alpha",
    "Filter: name = alpha\nFilter: hardware.memory.usable_bytes / 2 >= 200\nAnd: 2",
    "Filter: name = alpha\nFilter: hardware.memory.usable_bytes / 2 >= 200\nAnd: 2\nNegate:",
    "Filter: name = beta\nFilter: hardware.memory.usable_bytes / 2 >= 200\nOr: 2",
    "Filter: hardware.memory.usable_bytes / 2 >= 200\nFilter: name = beta\nOr: 2\nNegate:",
    "Filter: hardware.server.vendor = Dell\nFilter: hardware.server.model = PowerEdge R620\nFilter: hardware.memory.usable_bytes / 2 >= 200",
])
def test_mixed_boolean_plans_keep_indexed_terms_and_null_semantics(graph, filters):
    """Residual arithmetic must not cause a full scan when a filter index exists."""
    _, metrics = compare(graph, "GET hosts\nColumns: name\n" + filters)
    assert metrics["access"] == "indexed_filter_residual"
    assert metrics["predicate_evaluations"] < metrics["scope_rows"]
    assert metrics["indexed_fields"]


def test_rebuild_removes_old_model_and_address_postings(graph):
    """Index rebuilding must follow mutations and leave a pinned bundle coherent."""
    snapshot, schema, limits = graph
    old = copy(snapshot)
    # Replace the host record rather than mutating the record held by the old index.
    first = next(iter(snapshot.hosts.values()))
    changed = from_mapping(type(first), {
        "asset": first.asset, "name": first.name, "identity_anchor": "product_uuid",
        "platform": "linux", "machine_type": "physical", "criticality": "normal",
        "hardware": {"server": {"vendor": "Supermicro", "model": "New model"}},
        "network": {"interfaces": {"eno1": {"addresses": {"203.0.113.1": {"prefix": 24, "dns_names": []}}}}},
    })
    snapshot.hosts = {**snapshot.hosts, first.asset: changed}
    reindex(snapshot)
    result, _ = compare(graph, "GET hosts\nColumns: name\nFilter: hardware.server.model = New model")
    assert result["rows"] == [{"name": "alpha"}]
    assert "192.0.2.1" not in snapshot.by_ip and snapshot.by_ip["203.0.113.1"] == {first.asset}
    assert execute(old, "GET hosts\nColumns: name\nFilter: hardware.server.model = New model", schema, limits)["rows"] == []


@pytest.mark.asyncio
async def test_public_query_service_logs_actual_index_execution(graph, caplog):
    """Verify the real tool path consumes and logs indexes, not just a test executor."""
    from nerdush.topology2.livestatus import build_reader
    from nerdush.topology2.query import GraphQueryService
    from nerdush.topology2.repository import ResidentGraph, Topology2Repository

    snapshot, _, limits = graph
    repository = Topology2Repository(build_reader("/unused", default_catalogue(), timeout_seconds=1))
    repository._resident = ResidentGraph(snapshot, "indexed-test", "2026-10-09T00:00:00+00:00")
    service = GraphQueryService(repository, limits)
    caplog.set_level("INFO", logger="nerdush.topology2.query")
    result = await service.query({"query": "GET hosts.hardware.server\nColumns: host.name\nFilter: vendor = Dell\nFilter: model = PowerEdge R620"}, scope="test")
    assert result["row_count"] == 2
    assert "access=indexed_filter" in caplog.text
    assert "predicate_evaluations=0" in caplog.text
    assert "hosts.hardware.server:(vendor,model)" in caplog.text


@pytest.mark.parametrize("first", [
    "Filter: hardware.server.model = PowerEdge R620",
    "Filter: hardware.memory.usable_bytes / 2 >= 200",
    "Filter: hardware.server.vendor = Dell",
])
@pytest.mark.parametrize("second", [
    "Filter: hardware.server.model = PowerEdge R720",
    "Filter: hardware.memory.usable_bytes / 2 >= 100",
    "Filter: name = beta",
])
@pytest.mark.parametrize("operator", ["And", "Or"])
def test_nested_boolean_plans_preserve_three_valued_logic(graph, first, second, operator):
    """Check reordered residuals inside nested NOT/OR/AND with unknown operands."""
    compare(graph, f"GET hosts\nColumns: name\n{first}\n{second}\n{operator}: 2\nNegate:\nFilter: name = gamma\nOr: 2")


def test_rebuild_removes_deleted_hosts_components_and_disabled_sources(graph):
    """Canonical, source and identity indexes must all discard obsolete postings."""
    from dataclasses import replace

    snapshot, _, _ = graph
    first = next(iter(snapshot.hosts.values()))
    removed = next(host for host in snapshot.hosts.values() if host.name == "gamma")
    snapshot.hosts = {asset: replace(host, sources={}) if asset == first.asset else host
                      for asset, host in snapshot.hosts.items() if asset != removed.asset}
    reindex(snapshot)
    assert "gamma" not in snapshot.by_name and "disk-gamma" not in snapshot.by_serial
    assert all(removed.asset not in assets for index in [snapshot.by_name, snapshot.by_ip, snapshot.by_mac, snapshot.by_serial, snapshot.by_reference]
               for assets in index.values())
    canonical, _ = compare(graph, "GET hosts.hardware.disks\nColumns: host.name key")
    sources, _ = compare(graph, "GET hosts.sources.patch.hardware.server\nColumns: host.name\nFilter: host.name = alpha")
    assert len(canonical["rows"]) == 4 and sources["rows"] == []


def test_invalid_asset_map_does_not_replace_existing_indexes(graph):
    """Reject a mismatched host key before building any identity/reference postings."""
    snapshot, _, _ = graph
    previous = snapshot.indexes
    host = next(iter(snapshot.hosts.values()))
    snapshot.hosts = {"incorrect-key": host}
    with pytest.raises(ValueError, match="asset keys"):
        reindex(snapshot)
    assert snapshot.indexes is previous


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
async def test_repository_rebuild_publishes_only_a_completed_bundle(graph, monkeypatch, outcome):
    """Pin readers during a worker rebuild and retain their bundle on failure/cancel."""
    import asyncio
    from threading import Event
    from nerdush.topology2 import repository as module
    from nerdush.topology2.indexes import check_cancel
    from nerdush.topology2.livestatus import build_reader
    from nerdush.topology2.repository import ResidentGraph, Topology2Repository

    snapshot, _, _ = graph
    repository = Topology2Repository(build_reader("/unused", default_catalogue(), timeout_seconds=1))
    original = ResidentGraph(snapshot, "same-generation", "same-time", "same-inventory")
    repository._resident = original
    entered, release, stopped = Event(), Event(), Event()
    received_cancel = []

    def rebuild(staged, declaration, *, cancel, generation):
        """Hold only the staged worker to inspect publication and cancellation."""
        received_cancel.append(cancel)
        assert generation == original.generation
        entered.set()
        try:
            if not release.wait(3):
                raise RuntimeError("test worker was not released")
            check_cancel(cancel)
            if outcome == "failure":
                raise RuntimeError("index failure")
            reindex(staged, declaration, cancel=cancel, generation=generation)
        finally:
            stopped.set()

    monkeypatch.setattr(module, "reindex", rebuild)
    task = asyncio.create_task(repository.rebuild_indexes())
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert repository.capture() is original
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert received_cancel[0].is_set()
            release.set()
            assert await asyncio.to_thread(stopped.wait, 3)
            assert repository.capture() is original
        else:
            release.set()
            if outcome == "failure":
                with pytest.raises(RuntimeError, match="index failure"):
                    await task
                assert repository.capture() is original
            else:
                rebuilt = await task
                assert repository.capture() is rebuilt and rebuilt.snapshot is not snapshot
                assert rebuilt.snapshot.indexes is not snapshot.indexes
                assert rebuilt.snapshot.indexes.build_id != snapshot.indexes.build_id
                assert (rebuilt.generation, rebuilt.collected_at, rebuilt.inventory_path) == (original.generation, original.collected_at, original.inventory_path)
                assert rebuilt.snapshot.hosts is snapshot.hosts
    finally:
        release.set()
