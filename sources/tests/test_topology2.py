"""Declaration, merge rules and collectors of the second-generation graph."""

from __future__ import annotations

from pathlib import Path

import pytest

from nerdush.topology2.build import build, classify
from nerdush.topology2.collectors import asset_of, host_lldp, host_ports
from nerdush.topology2.dump import compare
from nerdush.topology2.merge import MergeRejected, merge, read_path
from nerdush.topology2.model import Fragment, Snapshot
from nerdush.topology2.schema import load_declaration
from nerdush.topology2.sources import RawData

SCHEMA = Path(__file__).resolve().parents[1] / "topology2" / "schema.yml"


@pytest.fixture(scope="module")
def declaration():
    return load_declaration(SCHEMA)


def _inventory(rows, lldp=(), system=None):
    return {
        "Nodes": {
            "networking": {
                "Nodes": {
                    "interfaces": {"Table": {"Rows": list(rows)}},
                    "lldp_cache": {"Nodes": {"neighbors": {"Table": {"Rows": list(lldp)}}}},
                }
            },
            "hardware": {"Nodes": {"system": {"Attributes": {"Pairs": system or {}}}}},
        }
    }


def _host(asset="asset:sha256:" + "0" * 64, **extra):
    header = {
        "name": "node1", "identity_anchor": "product_uuid", "platform": "linux",
        "machine_type": "physical", "criticality": "production",
    }
    header.update(extra)
    return asset, header


def test_declaration_loads_and_knows_platforms(declaration):
    assert "Port" in declaration.kinds
    assert declaration.applies("ZfsPool", "linux")
    assert not declaration.applies("ZfsPool", "junos")


def test_record_checks_catch_the_known_defects(declaration):
    assert declaration.check_record("Port", {"mac": "aa:bb:cc:dd:ee:ff"}) == []
    assert declaration.check_record("Port", {"mac": "not a mac"})
    assert declaration.check_record("Address", {"dns_names": []})
    assert declaration.check_record("Board", {"serial": "1234567890"})
    assert declaration.check_record("LldpNeighbor", {"port": "xe-0/0/1"})
    assert declaration.check_record("LldpNeighbor", {"chassis_id": "aa:bb:cc:dd:ee:ff"}) == []


# Regression case: an adapter model must never become the key of a port.
def test_merge_rejects_a_port_key_that_is_not_an_interface_name(declaration):
    snapshot = Snapshot()
    asset, header = _host()
    merge(snapshot, Fragment(asset=asset, path="", state="ok", function="host_registration",
                             observed_at="t0", value=header), declaration)
    with pytest.raises(MergeRejected):
        merge(snapshot, Fragment(
            asset=asset, path="hardware.ports", state="ok", function="host_ports",
            observed_at="t1", value={"Realtek PCIe GbE Family Controller": {"mac": "94:de:80:b8:48:ef"}},
        ), declaration, declared_as=("Hardware", "ports"))
    assert snapshot.runs[(asset, "host_ports")].state == "failed"


def test_partial_keeps_what_the_owner_could_not_collect(declaration):
    snapshot = Snapshot()
    asset, header = _host()
    merge(snapshot, Fragment(asset=asset, path="", state="ok", function="host_registration",
                             observed_at="t0", value=header), declaration)
    merge(snapshot, Fragment(
        asset=asset, path="hardware.ports", state="ok", function="host_ports", observed_at="t1",
        value={"eno1": {"mac": "d8:5e:d3:44:ae:8c", "mtu": 1500,
                        "lldp_neighbor": {"system": "qfx5110-02", "port": "xe-0/0/12"}}},
    ), declaration, declared_as=("Hardware", "ports"))
    merge(snapshot, Fragment(
        asset=asset, path="hardware.ports", state="partial", function="host_ports",
        observed_at="t2", incomplete=("hardware.ports.*.lldp_neighbor",),
        value={"eno1": {"mac": "d8:5e:d3:44:ae:8c", "mtu": 9000}},
    ), declaration, declared_as=("Hardware", "ports"))
    port = read_path(snapshot, asset, "hardware.ports.eno1")
    assert port["mtu"] == 9000
    assert port["lldp_neighbor"]["port"] == "xe-0/0/12"


def test_failed_leaves_the_branch_and_does_not_move_the_observation_time(declaration):
    snapshot = Snapshot()
    asset, header = _host()
    merge(snapshot, Fragment(asset=asset, path="", state="ok", function="host_registration",
                             observed_at="t0", value=header), declaration)
    merge(snapshot, Fragment(
        asset=asset, path="hardware.ports", state="ok", function="host_ports", observed_at="t1",
        value={"eno1": {"mac": "d8:5e:d3:44:ae:8c"}},
    ), declaration, declared_as=("Hardware", "ports"))
    merge(snapshot, Fragment(asset=asset, path="hardware.ports", state="failed",
                             function="host_ports", observed_at="t9", reason="netconf timeout"),
          declaration)
    run = snapshot.runs[(asset, "host_ports")]
    assert read_path(snapshot, asset, "hardware.ports.eno1.mac") == "d8:5e:d3:44:ae:8c"
    assert run.observed_at == "t1" and run.attempted_at == "t9"


def test_ports_skip_pseudo_interfaces_and_keep_the_snmp_identifier():
    rows = [
        {"index": 1, "name": "", "description": "Realtek PCIe GbE Family Controller",
         "phys_address": "94:DE:80:B8:48:EF", "speed": 1000000000, "oper_status": 1},
        {"index": 2, "name": "ppp_0", "description": "WAN Miniport", "phys_address": ""},
        {"index": 5, "name": "eth9", "phys_address": "00:00:00:00:00:00"},
        {"index": 3, "name": "ae0", "phys_address": "aa:bb:cc:dd:ee:01"},
        {"index": 4, "name": "eno1", "phys_address": "d8:5e:d3:44:ae:8c", "admin_status": 1},
    ]
    fragment = host_ports(_inventory(rows), None, "t0")
    assert set(fragment.value) == {"if1", "eno1"}
    assert fragment.value["if1"]["snmp_description"].startswith("Realtek")
    assert fragment.value["if1"]["speed_mbps"] == 1000
    assert fragment.rejected == 1


def test_lldp_maps_a_junos_unit_index_onto_the_physical_port():
    rows = [{"index": 592, "name": "xe-0/0/1.0", "phys_address": "aa:bb:cc:dd:ee:02"},
            {"index": 10, "name": "xe-0/0/1", "phys_address": "aa:bb:cc:dd:ee:02"}]
    lldp = [{"local_port": "592", "neighbor_name": "kvmk8s-1.evogene.secure",
             "neighbor_port": "ens2f0", "neighbor_id": "D4:F5:EF:72:84:0C",
             "neighbor_address": "192.168.75.168"}]
    ports = host_ports(_inventory(rows, lldp), None, "t0").value
    neighbours = host_lldp(_inventory(rows, lldp), ports, "t0").value
    assert neighbours["xe-0/0/1"] == {
        "system": "kvmk8s-1", "port": "ens2f0",
        "chassis_id": "d4:f5:ef:72:84:0c", "management_address": "192.168.75.168",
    }


# Regression case: a name must never become an identity anchor.
def test_asset_prefers_hardware_evidence_and_refuses_a_bare_name():
    uuid_anchor = asset_of(None, {"ansible_product_uuid": "db938000-fd74-11e7"}, {})
    mac_anchor = asset_of(None, None, {"if1": {"mac": "00:30:48:e0:a1:f8"}})
    assert uuid_anchor[0] == "product_uuid"
    assert mac_anchor[0] == "base_mac"
    assert asset_of(None, {"ansible_product_uuid": "To be filled by O.E.M."}, {}) is None


def test_classify_reads_the_product_string_when_check_mk_has_no_label():
    platform, device, machine = classify(
        _inventory([], system={"product": "Juniper Networks, Inc. qfx5110-48s-4c"}), None, {})
    assert (platform, device, machine) == ("junos", "switch", "physical")


def test_build_skips_a_host_without_identity_evidence(declaration):
    raw = RawData(
        hosts={"ghost": {"name": "ghost", "labels": {"cmk/os_family": "linux"}},
               "node1": {"name": "node1", "address": "192.168.22.165",
                         "groups": ["Storages"], "labels": {"cmk/os_family": "linux"}}},
        inventory={"node1": _inventory([
            {"index": 4, "name": "eno1", "phys_address": "d8:5e:d3:44:ae:8c"}])},
    )
    snapshot = build(raw, declaration)
    assert [host["name"] for host in snapshot.hosts.values()] == ["node1"]
    assert snapshot.by_mac["d8:5e:d3:44:ae:8c"]
    report = compare(snapshot, {"graph": None})
    assert report["hosts"]["new"] == 1 and report["anchors"] == {"base_mac": 1}


# Regression case: a defined command that is never registered does nothing.
def test_graph2_dump_command_is_registered_like_resident_dump():
    from pathlib import Path as _Path

    source = (_Path(__file__).resolve().parents[1] / "nerdush" / "telegram" / "app.py").read_text()
    assert "graph2_dump_command" in source
    assert 'CommandHandler("graph2_dump", graph2_dump_command, filters=authorized)' in source
