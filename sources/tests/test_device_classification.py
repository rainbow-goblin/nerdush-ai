"""Equipment role decisions require platform and source evidence, not labels alone."""
from copy import deepcopy

import pytest
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.classification import reconcile_host
from nerdush.topology2.model import Snapshot
from nerdush.topology2.normalization import classify_record, normalize
from nerdush.topology2.records import (
    Disk,
    Hardware,
    Host,
    Interface,
    NetworkSection,
    Port,
)
from nerdush.topology2.schema import Declaration, SchemaError

DECLARATION = default_catalogue().declaration


@pytest.mark.parametrize("profile", ["checkmk.interface", "ansible.interface", "snmp.interface", "netconf.interface"])
@pytest.mark.parametrize("name,kind", [("lo0", "virtual"), ("lo0.16384", "virtual"),
                                      ("irb.10", "virtual"), ("ge-0/0/0.0", "unknown")])
def test_junos_units_are_not_inferred_vlans(profile, name, kind):
    result = normalize({"name": name, "interface_type": 6, "physical_evidence": True},
                       "Interface", DECLARATION, source=profile, platform="junos")
    assert result.value["kind"] == kind


@pytest.mark.parametrize("iftype,kind", [(24, "virtual"), (131, "virtual"), (135, "vlan"),
                                        (161, "aggregate"), (209, "bridge")])
def test_source_role_precedes_name(iftype, kind):
    result = normalize({"name": "fxp0", "interface_type": iftype}, "Interface", DECLARATION,
                       source="snmp.interface", platform="junos")
    assert result.value["kind"] == kind


def test_dotted_name_is_platform_dependent():
    spec = DECLARATION.normalization["classifications"]["network_interface"]
    assert classify_record({}, "eno1.22", spec, "linux") == "vlan"
    assert classify_record({}, "eno1.22", spec, "junos") == "unknown"
    assert classify_record({}, "adapter.name", spec, "windows") == "unknown"
    assert classify_record({"physical_evidence": 1}, "adapter", spec, "linux") == "unknown"


@pytest.mark.parametrize("model", ["LOGICAL VOLUME", "HPE LOGICAL VOLUME", "PERC H730 Mini",
                                   "DELL PERC H740P", "MR9361-8i", "MR 9560-8i", "MegaRAID SAS"])
@pytest.mark.parametrize("profile,field", [("checkmk.disk", "product"), ("ansible.disk", "model")])
def test_controller_products_are_logical(profile, field, model):
    row = {"name": "sda", "fsnode": "/dev/sda", field: model}
    original = deepcopy(row)
    result = normalize(row, "Disk", DECLARATION, source=profile, platform="linux")
    assert result.value["kind"] == "raid"
    assert result.value["model"] == model
    assert row == original


@pytest.mark.parametrize("row,kind", [({}, "unknown"), ({"type": "hdd"}, "unknown"),
    ({"bus": "scsi"}, "unknown"), ({"vendor": "HP"}, "unknown"),
    ({"vendor": "VMware"}, "virtual"), ({"bus": "virtio"}, "virtual"),
    ({"type": "virtual"}, "virtual"), ({"physical_evidence": True}, "physical")])
def test_disk_roles_preserve_uncertainty(row, kind):
    spec = DECLARATION.normalization["classifications"]["disk_device"]
    assert classify_record(row, "sda", spec, "linux") == kind


def make_host(**kwargs):
    return Host(asset="asset", name="host", identity_anchor="serial", platform="linux",
                machine_type="physical", criticality="production", **kwargs)


def test_post_merge_disk_evidence_and_capacity_survive():
    host = make_host(hardware=Hardware(disks={
        "sda": Disk(kind="physical", model="LOGICAL VOLUME", vendor="HPE", size_bytes=123,
                    type="hdd", serial="controller-volume", partitions={"sda1": 100}),
        "sdb": Disk(kind="physical", vendor="VMware", size_bytes=456),
        "sdc": Disk(size_bytes=789),
    }))
    snapshot = Snapshot(hosts={host.asset: host})
    origins = {}
    reconcile_host(snapshot, host.asset, DECLARATION, origins=origins)
    assert {key: disk.kind for key, disk in host.hardware.disks.items()} == {
        "sda": "raid", "sdb": "virtual", "sdc": "unknown"}
    disk = host.hardware.disks["sda"]
    assert (disk.model, disk.vendor, disk.size_bytes, disk.serial, disk.partitions) == (
        "LOGICAL VOLUME", "HPE", 123, "controller-volume", {"sda1": 100})
    assert sum(disk.size_bytes for disk in host.hardware.disks.values()) == 1368
    assert origins[(host.name, "hardware.disks")]["sdc.kind"]["state"] == "partial"


def test_wrong_loopback_kind_is_corrected_in_both_views():
    host = make_host(hardware=Hardware(ports={"lo0.16384": Port(kind="physical")}),
                     network=NetworkSection(interfaces={"lo0.16384": Interface(kind="vlan", addresses={})}))
    host.platform = "junos"
    snapshot = Snapshot(hosts={host.asset: host})
    reconcile_host(snapshot, host.asset, DECLARATION)
    assert host.network.interfaces["lo0.16384"].kind == "virtual"
    assert "lo0.16384" not in host.hardware.ports


def test_invalid_classification_source_regex_fails_at_load():
    from pathlib import Path

    import yaml
    document = yaml.safe_load((Path(__file__).parents[1] / "topology_spec/schema.yml").read_text())
    document["normalization"]["classifications"]["disk_device"]["rules"][2]["source_pattern"] = "["
    with pytest.raises(SchemaError):
        Declaration(document)


def test_retained_iftype_controls_post_merge_decision():
    host = make_host(hardware=Hardware(ports={"nic0.10": Port(kind="physical", snmp_type=24)}),
                     network=NetworkSection(interfaces={"nic0.10": Interface(kind="virtual", snmp_type=24, addresses={})}))
    snapshot = Snapshot(hosts={host.asset: host})
    reconcile_host(snapshot, host.asset, DECLARATION)
    assert host.network.interfaces["nic0.10"].kind == "virtual"
    assert host.network.interfaces["nic0.10"].snmp_type == 24
    assert not host.hardware.ports


def test_explicit_physical_disk_evidence_is_not_discarded():
    host = make_host(hardware=Hardware(disks={"sda": Disk(kind="physical", size_bytes=100)}))
    snapshot = Snapshot(hosts={host.asset: host})
    reconcile_host(snapshot, host.asset, DECLARATION)
    assert host.hardware.disks["sda"].kind == "physical"
