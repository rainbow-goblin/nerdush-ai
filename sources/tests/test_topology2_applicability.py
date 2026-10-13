"""Regressions for schema dispatch, partial hardware and lossless graph export."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from nerdush.topology2.build import build
from nerdush.topology2.dump import as_tree, runs_report
from nerdush.topology2.merge import MergeRejected, default_declaration, merge
from nerdush.topology2.model import Fragment
from nerdush.topology2.records import Chassis, Host, from_mapping, to_mapping
from nerdush.topology2.schema import Declaration, SchemaError
from nerdush.topology2.sources import RawData


def _raw(platform="linux", **system):
    """Supply independently identified equipment, including network observations."""

    return RawData(hosts={"node": {"name": "node", "labels": {"cmk/os_family": platform}}},
                   inventory={"node": {"Nodes": {
                       "hardware": {"Nodes": {"system": {"Attributes": {"Pairs": {
                           "uuid": "00000000-0000-0000-0000-000000000001",
                           "manufacturer": "Vendor", "product": "Hardware", "model_name": "Model",
                           "serial": "SERIAL", **system,
                       }}}}},
                       "networking": {"Nodes": {
                           "interfaces": {"Table": {"Rows": [{"name": "eno1", "index": 1,
                               "phys_address": "02:00:00:00:00:01"},
                               {"name": "eno2", "index": 2, "phys_address": "02:00:00:00:00:02"}]}},
                           "addresses": {"Table": {"Rows": [{"type": "ipv4", "device": "eno1",
                               "address": "192.0.2.1", "prefixlength": 24}]}},
                       }},
                   }}})


@pytest.mark.parametrize("platform,branch", [
    ("linux", "server"), ("freebsd", "server"), ("windows", "server"), ("pfsense", "server"),
    ("junos", "chassis"), ("comware", "chassis"), ("supermicro", "chassis"),
])
def test_platform_selects_hardware_before_collection(platform, branch, caplog, monkeypatch):
    from nerdush.topology2 import inventory
    other = "chassis" if branch == "server" else "server"
    def forbidden(*args, **kwargs):
        """An excluded canonical form must never invoke its extractor."""
        raise AssertionError("inapplicable collector called")
    monkeypatch.setattr(inventory, other, forbidden)
    snapshot = build(_raw(platform))
    asset, host = next(iter(snapshot.hosts.items()))
    assert getattr(host.hardware, branch) is not None
    assert getattr(host.hardware, other) is None
    assert snapshot.runs[(asset, other)].state == "not_applicable"
    assert "fragment rejected" not in caplog.text
    assert not default_declaration().check_record("Host", to_mapping(host))
    excluded = host.sources["check_mk"].coverage["hardware." + other]
    assert excluded.state == "not_applicable" and excluded.complete
    assert not excluded.issues and not excluded.origins
    assert getattr(host.sources["check_mk"].patch.hardware, other) is None


def test_dispatch_uses_modified_schema_instead_of_fixed_platform_lists():
    path = Path(__file__).parents[1] / "YAML" / "schema.yml"
    document = yaml.safe_load(path.read_text())
    document["kinds"]["Server"]["platforms"].append("junos")
    document["kinds"]["Chassis"]["platforms"].remove("junos")
    snapshot = build(_raw("junos"), Declaration(document))
    asset, host = next(iter(snapshot.hosts.items()))
    assert host.hardware.server.model == "Model"
    assert snapshot.runs[(asset, "chassis")].state == "not_applicable"
    assert host.sources["check_mk"].coverage["hardware.chassis"].state == "not_applicable"


def test_chassis_without_serial_retains_hardware_evidence_and_reports_partial():
    snapshot = build(_raw("junos", serial=""))
    asset, host = next(iter(snapshot.hosts.items()))
    assert host.hardware.chassis.model == "Model"
    assert host.hardware.chassis.serial is None
    assert snapshot.runs[(asset, "chassis")].state == "partial"
    assert "serial" in snapshot.runs[(asset, "chassis")].reason
    assert host.sources["check_mk"].coverage["hardware.chassis"].state == "partial"
    with pytest.raises(ValueError, match="required"):
        from_mapping(Chassis, {})


def test_missing_inventory_is_absence_and_inapplicable_paths_are_not_unfilled():
    snapshot = build(_raw())
    asset = next(iter(snapshot.hosts))
    for function in ("os", "cpu", "memory", "disks"):
        assert snapshot.runs[(asset, function)].state == "absent"
    assert snapshot.runs[(asset, "network")].state == "ok"
    report = runs_report(snapshot)
    assert not report["failures"]
    assert report["absent"] and report["not_applicable"]
    assert "hardware.chassis" not in report["unfilled_branches"]["node"]


def test_bad_source_field_keeps_valid_hardware_fields_and_reports_exact_path():
    snapshot = build(_raw(manufacturer=123))
    asset, host = next(iter(snapshot.hosts.items()))
    assert host.hardware.server.vendor is None
    assert host.hardware.server.model == "Model"
    run = snapshot.runs[(asset, "server")]
    assert run.state == "partial" and "Server.vendor: not a str" in run.reason


def test_absence_retains_previous_observation_and_not_applicable_clears_obsolete_branch():
    snapshot = build(_raw())
    asset, host = next(iter(snapshot.hosts.items()))
    previous = snapshot.runs[(asset, "server")].observed_at
    merge(snapshot, Fragment(asset=asset, path="hardware.server", function="server",
                             state="absent", observed_at="later", reason="no inventory"))
    assert host.hardware.server.model == "Model"
    assert snapshot.runs[(asset, "server")].observed_at == previous
    with pytest.raises(MergeRejected, match="applies to linux"):
        merge(snapshot, Fragment(asset=asset, path="hardware.server", function="server",
                                 state="not_applicable", observed_at="later"))
    host.platform = "junos"
    merge(snapshot, Fragment(asset=asset, path="hardware.server", function="server",
                             state="not_applicable", observed_at="later"))
    assert host.hardware.server is None
    assert "SERIAL" not in snapshot.by_serial
    assert snapshot.runs[(asset, "server")].observed_at == ""


def test_export_preserves_required_empty_fields_and_round_trips_the_host():
    snapshot = build(_raw())
    host = next(iter(as_tree(snapshot)["root"]["hosts"].values()))
    assert host["network"]["interfaces"]["eno2"]["addresses"] == {}
    assert host["network"]["interfaces"]["eno1"]["addresses"]["192.0.2.1"]["dns_names"] == []
    assert not default_declaration().check_record("Host", host)
    assert to_mapping(from_mapping(Host, host)) == host


def test_required_empty_collections_follow_the_supplied_declaration():
    declaration = default_declaration()
    host = next(iter(build(_raw()).hosts.values()))
    document = {"kinds": deepcopy(declaration.kinds), "scalars": list(declaration.scalars)}
    document["kinds"]["Host"]["fields"]["aliases"]["required"] = True
    changed = Declaration(document)
    assert to_mapping(replace(host, aliases=()), changed)["aliases"] == []
    assert "aliases" not in to_mapping(host)


def test_pfsense_system_description_is_not_fabricated_as_hardware_model():
    snapshot = build(_raw("pfsense", manufacturer="", model_name="", serial="",
                          uuid="", product="pfSense pf01 2.7.2-RELEASE FreeBSD amd64"))
    asset, host = next(iter(snapshot.hosts.items()))
    assert host.hardware.server is None
    run = snapshot.runs[(asset, "server")]
    assert run.state == "absent"
    assert host.os.description == "pfSense pf01 2.7.2-RELEASE FreeBSD amd64"


def test_partial_os_and_bios_preserve_available_fields():
    raw = _raw()
    raw.inventory["node"]["Nodes"]["software"] = {"Nodes": {
        "os": {"Attributes": {"Pairs": {"name": "Debian"}}},
        "bios": {"Attributes": {"Pairs": {"vendor": "BIOS vendor"}}},
    }}
    snapshot = build(raw)
    asset, host = next(iter(snapshot.hosts.items()))
    assert host.os.product == "Debian" and host.os.version is None
    assert host.hardware.server.bios.vendor == "BIOS vendor"
    assert host.hardware.server.bios.version is None
    assert snapshot.runs[(asset, "os")].state == "partial"
    assert snapshot.runs[(asset, "server")].state == "partial"
    assert not default_declaration().check_record("Host", to_mapping(host))


def test_invalid_source_with_no_valid_observations_is_failed_not_absent():
    raw = _raw()
    raw.inventory["node"]["Nodes"]["hardware"]["Nodes"]["cpu"] = {
        "Attributes": {"Pairs": {"model": 123}},
    }
    snapshot = build(raw)
    asset, host = next(iter(snapshot.hosts.items()))
    assert host.hardware.cpu is None
    assert snapshot.runs[(asset, "cpu")].state == "failed"
    assert "Cpu.model: not a str" in snapshot.runs[(asset, "cpu")].reason


def test_corrupt_completeness_declaration_is_rejected_at_load():
    declaration = default_declaration()
    document = {"kinds": deepcopy(declaration.kinds), "scalars": list(declaration.scalars)}
    document["kinds"]["Chassis"]["complete_fields"] = ["invented"]
    with pytest.raises(SchemaError, match="complete_fields"):
        Declaration(document)


@pytest.mark.parametrize("raw_status,expected", [
    (1, "up"), (2, "down"), (3, "testing"), (4, "unknown"), (5, "dormant"),
    (6, "not_present"), (7, "lower_layer_down"),
])
def test_standard_if_mib_operational_states_are_preserved(raw_status, expected):
    raw = _raw()
    row = raw.inventory["node"]["Nodes"]["networking"]["Nodes"]["interfaces"]["Table"]["Rows"][0]
    row.update(oper_status=raw_status, admin_status=3)
    snapshot = build(raw)
    asset, host = next(iter(snapshot.hosts.items()))
    assert host.hardware.ports["eno1"].oper_status == expected
    assert host.network.interfaces["eno1"].oper_status == expected
    assert host.hardware.ports["eno1"].admin_status == "testing"
    assert snapshot.runs[(asset, "host_ports")].rejected == 0


def test_unknown_interface_status_reports_field_without_losing_the_port():
    raw = _raw()
    row = raw.inventory["node"]["Nodes"]["networking"]["Nodes"]["interfaces"]["Table"]["Rows"][0]
    row["oper_status"] = 99
    snapshot = build(raw)
    asset, host = next(iter(snapshot.hosts.items()))
    assert host.hardware.ports["eno1"].mac == "02:00:00:00:00:01"
    assert host.hardware.ports["eno1"].oper_status is None
    assert "Port.eno1.oper_status" in snapshot.runs[(asset, "host_ports")].reason
    assert "Interface.eno1.oper_status" in snapshot.runs[(asset, "network")].reason

