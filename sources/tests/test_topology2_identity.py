"""Verify physical MAC identity independently of source order and logical NICs."""

import hashlib
from copy import deepcopy
from pathlib import Path

import pytest
import yaml
from nerdush.topology2.build import build
from nerdush.topology2.collectors import asset_of, host_ports
from nerdush.topology2.identity import select_identity_port
from nerdush.topology2.normalization import normalize
from nerdush.topology2.schema import Declaration, SchemaError
from nerdush.topology2.sources import RawData

MAC0 = "02:aa:bb:cc:dd:00"
MAC1 = "02:00:00:00:00:01"


def tree(rows, system=None):
    """Create inventory evidence with an optional independent hardware anchor."""

    return {"Nodes": {
        "networking": {"Nodes": {"interfaces": {"Table": {"Rows": rows}}}},
        "hardware": {"Nodes": {"system": {"Attributes": {"Pairs": system or {}}}}},
    }}


def asset(mac):
    """Compute the existing MAC material format to check registration compatibility."""

    return "asset:sha256:" + hashlib.sha256(f"base_mac={mac}".encode()).hexdigest()


def test_first_physical_index_wins_over_smallest_mac_and_row_order():
    ports = {"nic1": {"kind": "physical", "mac": MAC1, "snmp_index": 3},
             "nic0": {"kind": "physical", "mac": MAC0, "snmp_index": 2}}
    selected = select_identity_port(ports, platform="linux")
    assert (selected.name, selected.mac) == ("nic0", MAC0)
    assert selected == select_identity_port(dict(reversed(list(ports.items()))), platform="linux")
    assert asset_of(None, ports, platform="linux") == ("base_mac", asset(MAC0))


@pytest.mark.parametrize("index", [None, True, -1, 0, "1"])
def test_positive_indexes_precede_missing_or_invalid_indexes(index):
    ports = {"nic0": {"mac": MAC0, "snmp_index": index}, "nic1": {"mac": MAC1, "snmp_index": 2}}
    assert select_identity_port(ports).name == "nic1"


def test_missing_indexes_and_ties_use_natural_names_not_lexical_numbers():
    ports = {"nic10": {"mac": MAC1}, "nic2": {"mac": MAC0}}
    assert select_identity_port(ports).name == "nic2"
    for port in ports.values():
        port["snmp_index"] = 2
    assert select_identity_port(ports).name == "nic2"


@pytest.mark.parametrize(("name", "platform"), [
    ("bond0", "linux"), ("bond0.70", "linux"), ("vbr72", "linux"),
    ("sbr0", "linux"), ("docker0", "linux"), ("tap101i0", "linux"),
    ("vlan", "junos"), ("vme", "junos"), ("me0.0", "junos"),
    ("em1", "junos"), ("cbp0", "junos"), ("Vlan-interface22", "comware"),
    ("po1", "supermicro"),
])
def test_logical_and_internal_interfaces_cannot_supply_an_asset_even_if_mislabelled(name, platform):
    ports = {name: {"kind": "physical", "mac": MAC1, "snmp_index": 1},
             "nic0": {"kind": "physical", "mac": MAC0, "snmp_index": 20}}
    assert select_identity_port(ports, platform=platform).name == "nic0"
    assert select_identity_port({name: ports[name]}, platform=platform) is None


@pytest.mark.parametrize("management", ["me0", "em0", "fxp0"])
def test_junos_management_nic_precedes_front_panel_and_stays_eligible_when_down(management):
    rows = [{"name": "xe-0/0/0", "index": 1, "phys_address": MAC1},
            {"description": management, "index": 33, "phys_address": MAC0, "oper_status": 2}]
    inventory = tree(rows)
    ports = host_ports(inventory, "now", platform="junos").value
    assert ports[management]["kind"] == "physical"
    assert ports[management]["oper_status"] == "down"
    assert select_identity_port(ports, platform="junos").name == management
    assert asset_of(inventory, ports, platform="junos") == ("base_mac", asset(MAC0))


def test_junos_falls_back_to_first_physical_port_when_management_mac_is_unusable():
    rows = [{"name": "me0", "index": 33, "phys_address": "00:00:00:00:00:00"},
            {"name": "vlan", "index": 2, "phys_address": MAC1},
            {"name": "xe-0/0/1", "index": 20, "phys_address": MAC0}]
    ports = host_ports(tree(rows), "now", platform="junos").value
    assert set(ports) == {"me0", "xe-0/0/1"}
    assert "mac" not in ports["me0"]
    assert select_identity_port(ports, platform="junos").name == "xe-0/0/1"


def test_other_platforms_do_not_inherit_junos_management_preference():
    ports = {"em0": {"mac": MAC0, "snmp_index": 33}, "ix0": {"mac": MAC1, "snmp_index": 1}}
    assert select_identity_port(ports, platform="freebsd").name == "ix0"


@pytest.mark.parametrize("invalid", ["00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff", "broken"])
def test_invalid_macs_never_become_identity_material(invalid):
    assert select_identity_port({"nic0": {"mac": invalid, "snmp_index": 1}}) is None


def test_uuid_and_serial_keep_priority_over_the_new_mac_fallback():
    ports = {"me0": {"mac": MAC0, "snmp_index": 33}}
    assert asset_of(tree([], {"uuid": "db938000-fd74-11e7-8000-d85ed344ae8c"}),
                    ports, platform="junos")[0] == "product_uuid"
    assert asset_of(tree([], {"serial": "SERIAL"}), ports, platform="junos")[0] == "serial"


def test_registration_records_and_logs_the_selected_mac_origin(caplog):
    rows = [{"description": "me0", "index": 33, "phys_address": MAC0},
            {"name": "xe-0/0/0", "index": 1, "phys_address": MAC1}]
    raw = RawData(hosts={"switch": {"labels": {"cmk/os_family": "junos"}}},
                  inventory={"switch": tree(rows)})
    with caplog.at_level("INFO"):
        snapshot = build(raw, paths={"hardware.ports": {"extract": "ports"}})
    host = snapshot.hosts[asset(MAC0)]
    assert (host.identity_interface, host.identity_mac) == ("me0", MAC0)
    assert "TOPOLOGY2 MAC identity" in caplog.text and "interface=me0" in caplog.text


def test_schema_controls_preference_and_rejects_invalid_mac_ordering():
    document = yaml.safe_load((Path(__file__).parents[1] / "topology_spec/schema.yml").read_text())
    original = deepcopy(document)
    document["identity"]["mac_anchor"]["preferred_interfaces"]["junos"] = ["^em0$", "^me0$"]
    declaration = Declaration(document)
    ports = {"me0": {"mac": MAC1, "snmp_index": 1}, "em0": {"mac": MAC0, "snmp_index": 33}}
    assert select_identity_port(ports, platform="junos", declaration=declaration).name == "em0"
    assert normalize({"name": "vlan"}, "Port", declaration, source="checkmk.interface").value["kind"] == "vlan"
    original["identity"]["mac_anchor"]["order"] = ["mac", "natural_name"]
    with pytest.raises(SchemaError, match="identity"):
        Declaration(original)
