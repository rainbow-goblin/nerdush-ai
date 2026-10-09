"""Verify measured graph evidence survives the complete query and result lifecycle."""
from copy import copy, deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from nerdush.config import load_settings
from nerdush.infrastructure_query.engine import InfrastructureQueryService
from nerdush.observations.adapters import (
    normalize_result,
    observe_value,
    resolve_origin,
)
from nerdush.topology2.build import build
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.enrichment import EnrichmentPass
from nerdush.topology2.enrichment_collectors import load_standard
from nerdush.topology2.enrichment_provenance import attach
from nerdush.topology2.query import GraphQueryService
from nerdush.topology2.query_language import execute
from nerdush.topology2.query_schema import QuerySchema
from nerdush.topology2.sources import RawData

CAPTURED = "2000-01-01T00:00:00+00:00"
REFRESHED = "2000-01-02T00:00:00+00:00"
UUID = "e14dc6c4-bdc1-11f1-a018-b083feda78f1"
MAC = "b0:83:fe:da:78:f1"


@pytest.mark.parametrize("query", [
    "GET hosts\nColumns: name hardware.memory.usable_bytes\nFilter: name = srv",
    "GET hosts.hardware.disks\nColumns: host.name key size_bytes\nFilter: host.name = srv",
    "GET hosts.hardware.disks\nStats: sum size_bytes AS capacity\nFilter: host.name = srv",
    "GET hosts.network.interfaces.lldp_neighbors\nColumns: host.name key system\nFilter: key =~ 0",
])
def test_final_indexes_preserve_measured_provenance(snapshot, settings, query):
    """Index the reconciled facts/LLDP and preserve their exact cell evidence."""
    fallback = copy(snapshot)
    fallback.indexes = None
    schema = QuerySchema(default_catalogue())
    assert execute(snapshot, query, schema, settings.agent.topology2_query) == execute(
        fallback, query, schema, settings.agent.topology2_query)
    scope = snapshot.indexes.scopes["hosts.hardware.disks"]
    assert scope.fields["size_bytes"].postings[1048576]


@pytest.fixture(scope="module")
def settings():
    """Use production declarations and policy while leaving transports disconnected."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "provenance-test-token")
        yield load_settings(Path(__file__).parents[1] / "config.yml")


def facts(*, memory=1024, uuid=UUID, mac=MAC):
    """Supply source measurements that project to real memory, disk and interface types."""
    return {"ansible_system": "Linux", "ansible_distribution": "Debian",
        "ansible_distribution_version": "13", "ansible_product_uuid": uuid,
        "ansible_system_vendor": "Measured vendor", "ansible_product_name": "Measured server",
        "ansible_memtotal_mb": memory, "ansible_interfaces": ["eno1"],
        "ansible_eno1": {"macaddress": mac, "pciid": "0000:3e:00.0", "mtu": 1500},
        "ansible_devices": {"sda": {"sectors": "2048", "sectorsize": "512", "model": "Measured disk"}}}


def source_rows(names=("srv",)):
    """Model monitoring candidates without inventing any monitoring inventory age."""
    return RawData(hosts={name: {"name": name, "address": f"192.0.2.{index + 1}",
        "labels": {"cmk/os_family": "linux"}} for index, name in enumerate(names)})


def enrichment_pass(settings, previous=None):
    """Exercise retained source branches through the production reconciliation pass."""
    catalogue = default_catalogue()
    standard = load_standard(settings.topology.enrichment.standard_file, catalogue.declaration)
    return EnrichmentPass(standard, settings.topology.enrichment, previous=previous)


@pytest.fixture
def snapshot(settings):
    """Build the actual typed graph with facts and an independently observed LLDP row."""
    enrichment = enrichment_pass(settings)
    declaration = default_catalogue().declaration
    enrichment.add("srv", "ansible_facts", facts(), declaration, CAPTURED)
    enrichment.add("srv", "snmp", {
        "interfaces": [{"name": "eno1", "index": 1, "interface_type": 6, "mac": MAC}],
        "neighbors": [{"local_interface": "eno1", "remote_system": "switch",
                       "remote_port": "xe-0/0/1"}]}, declaration, CAPTURED)
    return build(source_rows(), enrichment=enrichment)


class Repository:
    """Pin an acquired graph while exercising real query compilation and retention."""

    def __init__(self, snapshot):
        """Keep the full generation available without Checkmk or other source I/O."""
        self.snapshot = snapshot
        self.reader = SimpleNamespace(catalogue=default_catalogue())

    def capture(self):
        """A publication timestamp is deliberately distinct from source observation time."""
        return SimpleNamespace(snapshot=self.snapshot, generation="provenance-test", collected_at=REFRESHED)

    async def resolve_host_identity(self, selector):
        """Resolve the actual hardware asset instead of identifying rows by ordering."""
        hosts = [host for host in self.snapshot.hosts.values() if selector == host.name]
        return ({"status": "verified", "canonical_name": hosts[0].name, "asset_id": hosts[0].asset}
                if len(hosts) == 1 else {"status": "unverified"})


def engine(settings, snapshot):
    """Use GraphAdapter, merging, final LQL selection and the shared response standard."""
    repository = Repository(snapshot)
    graph = GraphQueryService(repository, settings.agent.topology2_query,
                              observations=settings.agent.observations)
    graph.begin_scope("provenance")
    return InfrastructureQueryService(graph, None, repository, priority=("cache",), enabled=lambda _: True,
        standard=settings.agent.interface_standard, settings=settings.agent.infrastructure_query,
        declaration=settings.agent.e0_declaration)


def origins(result, row, column):
    """Inspect the same per-cell references available to rendering and model consumers."""
    value = observe_value(result, row, column)
    groups = result["observations"]["groups"]
    return [resolve_origin(groups, reference) for reference in value.evidence_ids]


@pytest.mark.parametrize(("query", "column", "expected"), [
    ("GET hosts\nColumns: hardware.memory.usable_bytes / 1048576 AS mib", "mib", 1024),
    ("GET hosts\nStats: sum hardware.memory.usable_bytes AS ram", "ram", 1073741824),
    ("GET hosts\nColumns: len(hardware.disks) AS disks", "disks", 1),
    ("GET hosts\nStats: hardware.memory.usable_bytes > 0 AS hasram", "hasram", 1),
    ("GET hosts.network.interfaces.lldp_neighbors\nColumns: system AS neighbor", "neighbor", "switch"),
    ("GET hosts.hardware.disks\nColumns: hardware.memory.usable_bytes AS ram", "ram", 1073741824),
    ("GET hosts.hardware.disks\nColumns: parent.memory.usable_bytes AS ram", "ram", 1073741824),
])
@pytest.mark.parametrize("use_engine", [False, True])
async def test_computed_and_nested_cells_keep_measured_source(settings, snapshot, query, column, expected, use_engine):
    """Both the resident executor and universal tool preserve measured operands and age."""
    if use_engine:
        service = engine(settings, snapshot)
        preview = await service._query_legacy(query, scope="provenance")
        result = service.result(preview["result_ref"], scope="provenance")
    else:
        result = execute(snapshot, query, QuerySchema(default_catalogue()), settings.agent.topology2_query)
        cells = result.pop("_inventory_cells")
        result = attach(normalize_result(result), settings.agent.observations, cells)
    assert result["rows"][0][column] == expected
    measured = origins(result, 0, column)
    assert {item.source for item in measured} == ({"snmp"} if column == "neighbor" else {"ansible_facts"})
    assert {item.source_observed_at for item in measured} == {CAPTURED}
    assert {item.freshness()[0] for item in measured} == {"stale"}
    assert "_column_dependencies" not in result


async def test_whole_branch_and_retained_arithmetic_keep_descendant_evidence(settings, snapshot):
    """Reproject a retained container after nested leaf merging, then compute from it."""
    service = engine(settings, snapshot)
    projected = await service._query_legacy("GET hosts\nColumns: hardware.memory AS memory", scope="provenance")
    result = service.result(projected["result_ref"], scope="provenance")
    assert any(item.source == "ansible_facts" and item.source_observed_at == CAPTURED
               for item in origins(result, 0, "memory"))
    computed = await service._query_legacy("GET result\nResultRef: " + projected["result_ref"] +
        "\nColumns: memory.usable_bytes / 1048576 AS mib", scope="provenance")
    result = service.result(computed["result_ref"], scope="provenance")
    assert result["rows"] == [{"mib": 1024}]
    assert any(item.source == "ansible_facts" and item.source_observed_at == CAPTURED
               for item in origins(result, 0, "mib"))


async def test_retained_filter_without_projection_preserves_existing_cells(settings, snapshot):
    """Filtering complete retained rows must not replace their exceptional cell origins."""
    service = engine(settings, snapshot)
    projected = await service._query_legacy("GET hosts\nColumns: hardware.memory.usable_bytes AS ram", scope="provenance")
    filtered = await service._query_legacy("GET result\nResultRef: " + projected["result_ref"] +
        "\nFilter: ram > 0", scope="provenance")
    result = service.result(filtered["result_ref"], scope="provenance")
    assert result["rows"] == [{"ram": 1073741824}]
    assert {item.source for item in origins(result, 0, "ram")} == {"ansible_facts"}
    assert {item.source_observed_at for item in origins(result, 0, "ram")} == {CAPTURED}


async def test_sorting_limit_and_conditional_group_keep_correct_measurement(settings):
    """Row reordering and grouped predicate composition retain the proper source rows."""
    enrichment = enrichment_pass(settings)
    declaration = default_catalogue().declaration
    enrichment.add("small", "ansible_facts", facts(memory=1024), declaration, CAPTURED)
    enrichment.add("large", "ansible_facts", facts(memory=2048,
        uuid="b632bd36-550c-4e88-9b63-9d5720dd3c53", mac="b0:83:fe:da:78:f2"), declaration, REFRESHED)
    snapshot = build(source_rows(("small", "large")), enrichment=enrichment)
    service = engine(settings, snapshot)
    selected = await service._query_legacy("GET hosts\nColumns: name, hardware.memory.usable_bytes AS ram"
        "\nOrderBy: ram desc\nLimit: 1", scope="provenance")
    result = service.result(selected["result_ref"], scope="provenance")
    assert result["rows"][0]["name"] == "large"
    assert {item.source_observed_at for item in origins(result, 0, "ram")} == {REFRESHED}
    selected = await service._query_legacy("GET hosts\nStats: hardware.memory.usable_bytes > 0 AS positive"
        "\nStats: hardware.memory.usable_bytes < 3000000000 AS bounded\nStatsAnd: 2", scope="provenance")
    result = service.result(selected["result_ref"], scope="provenance")
    assert result["rows"] == [{"positive": 2}]
    assert {item.source_observed_at for item in origins(result, 0, "positive")} == {CAPTURED, REFRESHED}


async def test_partial_refresh_keeps_missing_measurement_timestamp(settings, snapshot):
    """A fresh partial source read cannot renew the age of a retained missing field."""
    enrichment = enrichment_pass(settings, previous=snapshot)
    partial = deepcopy(facts())
    partial.pop("ansible_memtotal_mb")
    enrichment.add("srv", "ansible_facts", partial, default_catalogue().declaration,
                   REFRESHED, complete=False)
    refreshed = build(source_rows(), enrichment=enrichment)
    service = engine(settings, refreshed)
    selected = await service._query_legacy("GET hosts\nColumns: hardware.memory.usable_bytes AS ram", scope="provenance")
    result = service.result(selected["result_ref"], scope="provenance")
    assert result["rows"] == [{"ram": 1073741824}]
    assert {item.source_observed_at for item in origins(result, 0, "ram")} == {CAPTURED}


@pytest.mark.parametrize("owner", ["parent", "hardware"])
async def test_collection_predicate_keeps_sibling_observation_age(settings, snapshot, owner):
    """A disk sum depending on retained RAM carries both independent capture times."""
    enrichment = enrichment_pass(settings, previous=snapshot)
    partial = facts()
    partial.pop("ansible_memtotal_mb")
    enrichment.add("srv", "ansible_facts", partial, default_catalogue().declaration,
                   REFRESHED, complete=False)
    refreshed = build(source_rows(), enrichment=enrichment)
    service = engine(settings, refreshed)
    selected = await service._query_legacy("GET hosts\nColumns: sum_where(hardware.disks, \"" + owner +
        ".memory.usable_bytes > 0\", \"size_bytes\") AS size", scope="provenance")
    result = service.result(selected["result_ref"], scope="provenance")
    assert result["rows"] == [{"size": 1048576}]
    assert {item.source for item in origins(result, 0, "size")} == {"ansible_facts"}
    assert {item.source_observed_at for item in origins(result, 0, "size")} == {CAPTURED, REFRESHED}


async def test_checkmk_inventory_age_stays_unknown(settings):
    """Graph publication never becomes the timestamp of historical Checkmk inventory."""
    raw = source_rows()
    raw.inventory["srv"] = {"Nodes": {"hardware": {"Nodes": {"system": {
        "Attributes": {"Pairs": {"uuid": UUID, "manufacturer": "Checkmk vendor"}}}}}}}
    snapshot = build(raw, enrichment=enrichment_pass(settings))
    service = engine(settings, snapshot)
    selected = await service._query_legacy("GET hosts\nColumns: hardware.server.vendor AS vendor", scope="provenance")
    result = service.result(selected["result_ref"], scope="provenance")
    assert result["rows"] == [{"vendor": "Checkmk vendor"}]
    assert {item.source for item in origins(result, 0, "vendor")} == {"check_mk"}
    assert {item.source_observed_at for item in origins(result, 0, "vendor")} == {None}
    assert {item.freshness()[0] for item in origins(result, 0, "vendor")} == {"unknown"}
