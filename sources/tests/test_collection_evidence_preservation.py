"""Retain typed collection evidence without confusing empty and failed reads."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.collectors import host_lldp
from nerdush.topology2.enrichment import EnrichmentPass, stamp
from nerdush.topology2.enrichment_collectors import BoundedSnmpService, load_standard
from nerdush.topology2.enrichment_projection import lldp_rows, project
from nerdush.topology2.records import LldpNeighbor, LldpObservation, from_mapping

CAPTURED = "2026-10-07T18:00:00+00:00"
REFRESHED = "2026-10-08T18:00:00+00:00"


@pytest.fixture
def declaration():
    return default_catalogue().declaration


@pytest.fixture
def standard(declaration):
    return load_standard(str(Path(__file__).parents[1] / "YAML/enrichment.yml"), declaration)


def projected(payload, standard, declaration, complete=True, observed_at=CAPTURED):
    return {item.path: item for item in project("snmp", payload, standard, declaration,
        platform="junos", observed_at=observed_at, complete=complete)}


@pytest.mark.parametrize("components", [[], [{"name": "chassis", "class": 3, "serial_number": "chassis-1"}]])
def test_complete_empty_module_selection_emits_replacement(standard, declaration, components):
    item = projected({"components": components}, standard, declaration)["hardware.modules"]
    assert item.value == {}
    assert item.complete


@pytest.mark.parametrize("refresh", ["complete", "partial", "failed"])
def test_module_refresh_replaces_only_complete_evidence(standard, declaration, refresh):
    old = projected({"components": [{"name": "linecard", "index": 1, "class": 9,
        "model": "PSU", "serial_number": "psu-1"}]}, standard, declaration)["hardware.modules"]
    assert old.value
    stamp(old)
    key = ("switch", "snmp", "hardware.modules")
    stage = EnrichmentPass(standard, SimpleNamespace(source_priority=["snmp"]), declaration=declaration)
    stage.previous_observations[key] = old
    if refresh != "failed":
        current = projected({"components": []}, standard, declaration,
            complete=refresh == "complete", observed_at=REFRESHED)["hardware.modules"]
        stamp(current)
        stage.observations[key] = current
    result = stage._source(*key)
    if refresh == "complete":
        assert result.value == {}
        assert result.observed_at == REFRESHED
    else:
        assert result.value == old.value
        assert not result.complete
        for leaf in old.origins:
            assert result.origins[leaf]["observed_at"] == CAPTURED


@pytest.mark.parametrize("names", [("eth0", "eth0"), (" eth0 ", "eth0")])
def test_duplicate_interface_keys_survive_normalization_and_reordering(standard, declaration, names):
    rows = [{"name": name, "index": index, "interface_type": 6, "speed_mbps": index * 100}
            for index, name in enumerate(names, 1)]
    first = projected({"interfaces": rows}, standard, declaration)
    second = projected({"interfaces": list(reversed(rows))}, standard, declaration)
    interfaces = first["network"].value["interfaces"]
    assert set(interfaces) == {"eth0/if1", "eth0/if2"}
    assert interfaces == second["network"].value["interfaces"]
    assert {row["name"] for row in interfaces.values()} == {"eth0"}
    assert {row["snmp_index"] for row in interfaces.values()} == {1, 2}
    assert set(first["hardware.ports"].value) == set(interfaces)


@pytest.mark.parametrize("row", [None, {"class": 9, "model": "linecard"}])
def test_malformed_collection_row_does_not_claim_complete_empty(standard, declaration, row):
    item = projected({"components": [row]}, standard, declaration)["hardware.modules"]
    assert not item.complete
    assert item.issues


def test_netconf_port_description_reaches_typed_neighbor(standard, declaration):
    payload = {"ansible_net_neighbors": [{"local_interface": "xe-0/0/0", "remote_system": "peer",
        "remote_port_id": "xe-0/0/1", "remote_port_description": "rack uplink"}]}
    rows = lldp_rows("netconf", payload, standard)
    fragment = host_lldp(None, {}, CAPTURED, declaration=declaration,
        interfaces={"xe-0/0/0": {"name": "xe-0/0/0"}}, rows=rows)
    neighbor = from_mapping(LldpNeighbor, fragment.value["interfaces"]["xe-0/0/0"]["lldp_neighbors"][0])
    assert neighbor.port_label == "rack uplink"


@pytest.mark.parametrize("subtype,local_id", [(1, "7"), (7, "7"), (5, "7")])
def test_lldp_local_ids_and_numbers_are_not_ifindexes(standard, declaration, subtype, local_id):
    rows = lldp_rows("snmp", {"neighbors": [{"local_port_id": local_id,
        "local_port_id_subtype": subtype, "local_port_number": "7", "remote_system": "peer",
        "remote_port": "uplink"}]}, standard)
    fragment = host_lldp(None, {}, CAPTURED, declaration=declaration,
        interfaces={"eth0": {"name": "eth0", "snmp_index": 7}}, rows=rows)
    assert not fragment.value["interfaces"]["eth0"].get("lldp_neighbors")
    observation = from_mapping(LldpObservation, fragment.value["lldp_unresolved"][0])
    assert observation.neighbor.local_port_id == local_id
    assert observation.neighbor.local_port_id_subtype == subtype
    assert observation.neighbor.local_port_number == 7


def test_typed_lldp_name_matches_and_retains_local_evidence(standard, declaration):
    rows = lldp_rows("snmp", {"neighbors": [{"local_port_id": "eth0", "local_port_id_subtype": 5,
        "local_port_number": "9", "remote_system": "peer", "remote_port": "uplink"}]}, standard)
    fragment = host_lldp(None, {}, CAPTURED, declaration=declaration,
        interfaces={"eth0": {"name": "eth0", "snmp_index": 7}}, rows=rows)
    neighbor = from_mapping(LldpNeighbor, fragment.value["interfaces"]["eth0"]["lldp_neighbors"][0])
    assert neighbor.local_port_number == 9
    assert neighbor.local_port_id == "eth0"


@pytest.mark.parametrize("local_complete", [False, True])
async def test_local_lldp_collection_preserves_other_snmp_branches(standard, local_complete):
    service = object.__new__(BoundedSnmpService)
    service.standard = standard["sources"]["snmp"]
    service.settings = SimpleNamespace(snmp_tool_max_table_rows=100)

    async def inventory(**kwargs):
        return {"system": {}, "components": [], "coverage": {"complete": True}}

    async def interfaces(**kwargs):
        return {"interfaces": [], "coverage": {"complete": True}}

    async def neighbors(**kwargs):
        return {"data": [{"local_port_number": "7", "remote_system": "peer"}], "coverage": {"complete": True}}

    async def local_column(**kwargs):
        if not local_complete:
            raise TimeoutError("no response")
        root = kwargs["root"]
        value = "5" if root == service.standard["lldp_local"]["subtype"] else "eth0"
        return {"rows": [{"oid": root + ".7", "value": value}], "coverage": {"complete": True}}

    service.query_inventory = inventory
    service.query_interfaces = interfaces
    service.query_standard = neighbors
    service.query_subtree = local_column
    payload, complete, issues = await service.collect(SimpleNamespace(name="switch", address="192.0.2.1"))
    assert complete == local_complete
    assert bool(issues) != local_complete
    if local_complete:
        assert payload["neighbors"][0]["local_interface"] == "eth0"
        assert payload["neighbors"][0]["local_port_id"] == "eth0"
        assert payload["neighbors"][0]["local_port_id_subtype"] == 5
    assert payload["components"] == []
    assert payload["neighbors"][0]["local_port_number"] == "7"
    assert payload["_branch_complete"]["hardware.modules"]
    assert payload["_branch_complete"]["lldp"] == local_complete


def test_partial_lldp_does_not_collapse_different_local_port_numbers(standard, declaration):
    stage = EnrichmentPass(standard, SimpleNamespace(source_priority=["snmp"]), declaration=declaration)
    row = {"neighbor_name": "peer", "neighbor_port": "uplink", "local_port_number": 1}
    stage.previous_lldp[("switch", "snmp")] = {"rows": [row], "complete": True, "observed_at": CAPTURED}
    stage.lldp[("switch", "snmp")] = {"rows": [{**deepcopy(row), "local_port_number": 2}],
        "complete": False, "observed_at": REFRESHED}
    result = stage._lldp_source("switch", "snmp")
    assert {item["local_port_number"] for item in result["rows"]} == {1, 2}
    assert {item["observed_at"] for item in result["captures"]} == {CAPTURED, REFRESHED}


def test_malformed_interface_collection_retains_physical_port_coverage(standard, declaration):
    observations = projected({"interfaces": [None]}, standard, declaration)
    assert not observations["network"].complete
    assert not observations["hardware.ports"].complete



@pytest.mark.parametrize("label_field", ["port_description", "neighbor_port_label"])
def test_source_port_description_is_distinct_from_device_description(declaration, label_field):
    row = {"local_port": "eth0", "neighbor_name": "switch", "neighbor_port": "519",
           label_field: "Compute VLANs", "system_description": "Juniper JUNOS device"}
    fragment = host_lldp(None, {}, CAPTURED, declaration=declaration,
        interfaces={"eth0": {"name": "eth0"}}, rows=[row])
    neighbor = from_mapping(LldpNeighbor, fragment.value['interfaces']['eth0']['lldp_neighbors'][0])
    assert neighbor.port_label == "Compute VLANs"
    assert neighbor.system_description == "Juniper JUNOS device"
    assert neighbor.port == "519"
