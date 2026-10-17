"""Exercise schema rules through projection and merge, including damaged evidence."""

import importlib
from copy import deepcopy
from pathlib import Path

import pytest
import yaml
from nerdush.topology2.collectors import host_ports
from nerdush.topology2.inventory import network, server
from nerdush.topology2.merge import MergeRejected, merge
from nerdush.topology2.model import Fragment, Snapshot
from nerdush.topology2.normalization import normalize
from nerdush.topology2.schema import Declaration, SchemaError
from nerdush.topology2.sources import RawData

SCHEMA = Path(__file__).parents[1] / "YAML/schema.yml"


def document():
    """Read an independent declaration for tests that edit projection rules."""

    return yaml.safe_load(SCHEMA.read_text())


def tree(rows):
    """Make the Checkmk interface subtree without bringing old topology into tests."""

    return {"Nodes": {"networking": {"Nodes": {"interfaces": {"Table": {"Rows": rows}}}}}}


def test_schema_changes_source_projection_without_changing_collector():
    doc = document()
    before = deepcopy(doc)
    declaration = Declaration(doc)
    assert doc == before
    Declaration(doc)  # loading the same document again is safe
    doc["normalization"]["profiles"]["checkmk.os"]["fields"]["product"]["from"] = ["distro"]
    result = normalize({"distro": " Debian\x00 ", "name": "wrong", "version": "12"}, "Os",
                       Declaration(doc), source="checkmk.os")
    assert result.value == {"product": "Debian", "version": "12"}
    assert declaration.normalization["profiles"]["checkmk.os"]["fields"]["product"]["from"] == ["name"]


@pytest.mark.parametrize(("row", "expected"), [
    ({"description": "nic3", "alias": "nic3", "index": 5}, "nic3"),
    ({"name": "bond0.70@bond0", "index": 7}, "bond0.70"),
    ({"description": "Realtek PCIe GbE Family Controller", "index": 1}, "if1"),
    ({"description": "PCI adapter", "alias": "eno1", "index": 2}, "eno1"),
    ({"index": True}, None),
    ({"index": -1}, None),
])
def test_interface_names_use_evidence_before_safe_index_fallback(row, expected):
    assert normalize(row, "Interface", source="checkmk.interface").key == expected


@pytest.mark.parametrize(("name", "platform", "kind"), [
    ("nic0", "linux", "physical"), ("bond0", "linux", "aggregate"),
    ("bond0.70", "linux", "vlan"), ("vbr72", "linux", "bridge"),
    ("tap101i0", "linux", "virtual"), ("lo", "linux", "virtual"),
    ("virbr0-nic", "linux", "virtual"),
    ("em0", "freebsd", "physical"), ("em0", "junos", "physical"),
])
def test_classification_is_platform_aware(name, platform, kind):
    result = normalize({"description": name}, "Interface", source="checkmk.interface", platform=platform)
    assert result.value["kind"] == kind


def test_physical_ports_and_all_interfaces_use_the_same_names_and_types():
    rows = [{"description": name, "index": index, "phys_address": "D8-5E-D3-41-87-E0",
             "speed": 10_000_000_000} for index, name in enumerate(
                 ["nic2", "bond0", "bond0.70", "vbr72", "tap101i0", "lo"], 1)]
    inventory = tree(rows)
    ports = host_ports(inventory, "now", platform="linux")
    interfaces = network(inventory, "networking", platform="linux").value["interfaces"]
    assert set(ports.value) == {"nic2"}
    assert len(interfaces) == 6
    assert ports.value["nic2"]["mac"] == "d8:5e:d3:41:87:e0"
    assert ports.value["nic2"]["speed_mbps"] == 10000
    assert interfaces["nic2"]["snmp_index"] == ports.value["nic2"]["snmp_index"]


def test_ansible_bridge_members_vlan_relationships_and_unavailable_capacity():
    from nerdush.topology2.interface_links import merge_link_inventory

    payload = {"ansible_interfaces": ["p5p1", "p5p1.70", "vbr72", "vnet2", "virbr0-nic"],
               "ansible_p5p1": {"pciid": "0000:41:00.0", "speed": 10000, "mtu": 1500},
               "ansible_p5p1.70": {"speed": 10000, "mtu": 1500},
               "ansible_vbr72": {"type": "bridge", "interfaces": ["vnet2", "p5p1.70"],
                                   "ipv4": {"address": "192.168.75.213", "prefix": "22"}, "mtu": 1500},
               "ansible_vnet2": {}, "ansible_virbr0_nic": {"type": "ether", "speed": 0}}
    merge_link_inventory(payload, [
        {"ifname": "p5p1", "ifindex": 7},
        {"ifname": "p5p1.70", "ifindex": 9, "link_index": 7, "master": "vbr72",
         "linkinfo": {"info_kind": "vlan", "info_data": {"id": 70}}},
        {"ifname": "vbr72", "ifindex": 12, "linkinfo": {"info_kind": "bridge"}},
        {"ifname": "vnet2", "ifindex": 57, "master": "vbr72"},
    ])
    vlan = normalize({"name": "p5p1.70", **payload["ansible_p5p1.70"]}, "Interface",
                     source="ansible.interface", platform="linux").value
    bridge = normalize({"name": "vbr72", **payload["ansible_vbr72"]}, "Interface",
                       source="ansible.interface", platform="linux").value
    assert (vlan["kind"], vlan["parent"], vlan["master"], vlan["vlan_id"]) == (
        "vlan", "p5p1", "vbr72", 70)
    assert bridge["members"] == ["vnet2", "p5p1.70"]
    assert bridge["mtu"] == 1500 and vlan["mtu"] == 1500
    assert "speed_mbps" not in normalize({"name": "virbr0-nic", "speed": 0}, "Interface",
                                         source="ansible.interface", platform="linux").value
    assert normalize({"name": "custom0", "type": "bridge"}, "Interface",
                     source="ansible.interface", platform="linux").value["kind"] == "bridge"


def test_vlan_parent_requires_unique_reported_link_identity():
    from nerdush.topology2.interface_links import merge_link_inventory

    facts = {"ansible_interfaces": ["p5p1", "p5p2", "blue"],
             "ansible_p5p1": {}, "ansible_p5p2": {}, "ansible_blue": {}}
    merge_link_inventory(facts, [
        {"ifname": "p5p1", "ifindex": 7}, {"ifname": "p5p2", "ifindex": 7},
        {"ifname": "blue", "ifindex": 9, "link_index": 7,
         "linkinfo": {"info_kind": "vlan", "info_data": {"id": 55}}},
    ])
    assert "parent" not in facts["ansible_blue"]
    assert facts["ansible_blue"]["vlan_id"] == 55


def test_numeric_conversion_rejects_loss_and_boolean_status():
    result = normalize({"name": "nic0", "speed": 1_500_001, "admin_status": True},
                       "Port", source="checkmk.interface")
    assert "speed_mbps" not in result.value
    assert "admin_status" not in result.value
    assert len(result.issues) == 2
    cpu = normalize({"model": "CPU", "cores_per_cpu": 3, "threads_per_cpu": 7},
                    "Cpu", source="checkmk.cpu")
    assert "threads_per_core" not in cpu.value
    assert cpu.issues


def test_invalid_mac_retains_the_physical_row_without_losing_its_sibling():
    inventory = tree([{"name": "nic0", "phys_address": "00:00:00:00:00:00"},
                      {"name": "nic1", "phys_address": "02:00:00:00:00:01"}])
    fragment = host_ports(inventory, "now")
    assert fragment.state == "partial"
    assert fragment.rejected == 0
    assert set(fragment.value) == {"nic0", "nic1"}
    assert "mac" not in fragment.value["nic0"]
    assert fragment.value["nic0"]["reported_mac"] == "00:00:00:00:00:00"


def test_float_bios_date_is_preserved_and_bad_model_does_not_drop_identity():
    inventory = {"Nodes": {
        "hardware": {"Nodes": {"system": {"Attributes": {"Pairs": {
            "manufacturer": "QEMU", "product": "Linux node1 kernel", "serial": "SERIAL"}}}}},
        "software": {"Nodes": {"bios": {"Attributes": {"Pairs": {
            "version": "1.2", "date": 1652216400.0}}}}},
    }}
    result = server(inventory, "hardware/system")
    assert result.state == "ok"
    assert result.value["serial"] == "SERIAL"
    assert "model" not in result.value
    assert result.value["bios"]["date"] == "2022-05-10"


def test_recursive_normalization_is_pure_and_does_not_coerce_invalid_types():
    value = {"interfaces": {"nic0": {"addresses": {"192.168.1.2": {"prefix": 24, "dns_names": [" node1 "]}},
                                      "mac": "02-AA-BB-CC-DD-EE"}}}
    original = deepcopy(value)
    result = normalize(value, "NetworkSection").value
    assert value == original
    assert result["interfaces"]["nic0"]["mac"] == "02:aa:bb:cc:dd:ee"
    assert result["interfaces"]["nic0"]["addresses"]["192.168.1.2"]["dns_names"] == ["node1"]
    assert normalize({"sockets": "2", "model": "CPU"}, "Cpu").value["sockets"] == "2"


def test_merge_uses_the_normalized_payload_and_keeps_unknown_fields_visible():
    snapshot = Snapshot()
    asset = "asset:sha256:" + "0" * 64
    merge(snapshot, Fragment(asset=asset, path="", state="ok", function="header", observed_at="now", value={
        "name": " host ", "identity_anchor": "serial", "platform": "linux",
        "machine_type": "physical", "criticality": "prod"}))
    fragment = Fragment(asset=asset, path="hardware.ports", state="ok", function="ports", observed_at="now",
                        value={"nic0": {"mac": "02-AA-BB-CC-DD-EE"}})
    merge(snapshot, fragment)
    assert snapshot.hosts[asset].name == "host"
    assert snapshot.hosts[asset].hardware.ports["nic0"].mac == "02:aa:bb:cc:dd:ee"
    with pytest.raises(MergeRejected):
        merge(snapshot, Fragment(asset=asset, path="hardware.cpu", state="ok", function="cpu", observed_at="now",
                                 value={"model": "CPU", "invented": "value"}))


@pytest.mark.parametrize("failure", ["operation", "field", "pattern", "unit"])
def test_malformed_normalization_rules_fail_at_schema_load(failure):
    doc = document()
    profile = doc["normalization"]["profiles"]["checkmk.interface"]
    if failure == "operation":
        profile["fields"]["mac"]["steps"] = [{"op": "eval", "expression": "anything"}]
    elif failure == "field":
        profile["fields"]["invented"] = {"from": ["name"]}
    elif failure == "pattern":
        doc["normalization"]["classifications"]["network_interface"]["rules"][0]["key_pattern"] = "["
    else:
        profile["fields"]["speed_mbps"]["steps"][0]["to_unit"] = "byte"
    with pytest.raises(SchemaError):
        Declaration(doc)


def test_pass_success_and_fatal_failure_are_logged(caplog, monkeypatch):
    module = importlib.import_module("nerdush.topology2.build")
    with caplog.at_level("INFO"):
        module.build(RawData())
    assert "TOPOLOGY2 build completed" in caplog.text
    def fail(*args, **kwargs):
        raise RuntimeError("collector crashed")
    monkeypatch.setattr(module, "_build", fail)
    with pytest.raises(RuntimeError, match="collector crashed"):
        module.build(RawData())
    assert "TOPOLOGY2 build failed" in caplog.text
    assert caplog.records[-1].exc_info


def test_interface_key_collision_is_detected_without_modifying_input():
    value = {"interfaces": {"bond0.70@bond0": {"addresses": {}}, "bond0.70": {"addresses": {}}}}
    before = deepcopy(value)
    with pytest.raises(ValueError, match="duplicate key"):
        normalize(value, "NetworkSection")
    assert value == before


def test_invalid_ipv4_collection_key_is_rejected_before_graph_population():
    declaration = Declaration(document())
    value = {"interfaces": {"nic0": {"addresses": {"invalid": {"prefix": 24, "dns_names": []}}}}}
    canonical = normalize(value, "NetworkSection", declaration).value
    violations = declaration.check_record("NetworkSection", canonical)
    assert any("key is not an IP address" in item.reason for item in violations)

