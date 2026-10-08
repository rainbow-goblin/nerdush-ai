"""Typed records, merge rules, Livestatus templates and collectors."""

from __future__ import annotations

import asyncio
from dataclasses import fields
from pathlib import Path

import pytest
import yaml
from nerdush.topology2 import records
from nerdush.topology2.build import build, classify
from nerdush.topology2.collectors import asset_of, host_lldp, host_ports
from nerdush.topology2.dump import as_tree, compare
from nerdush.topology2.livestatus import LivestatusReader, Query, build_reader
from nerdush.topology2.merge import MergeRejected, merge, read_path
from nerdush.topology2.model import Fragment, Snapshot
from nerdush.topology2.records import Host, Port, RecordError, from_mapping, to_mapping
from nerdush.topology2.schema import load_declaration
from nerdush.topology2.sources import RawData, parse_inventory

CONFIG = Path(__file__).resolve().parents[1] / "YAML"
ASSET = "asset:sha256:" + "0" * 64


@pytest.fixture(scope="module")
def declaration():
    return load_declaration(CONFIG / "schema.yml")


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


def _header(**extra):
    header = {
        "name": "node1", "identity_anchor": "product_uuid", "platform": "linux",
        "machine_type": "physical", "criticality": "production",
    }
    header.update(extra)
    return header


def _registered() -> Snapshot:
    snapshot = Snapshot()
    merge(snapshot, Fragment(asset=ASSET, path="", state="ok",
                             function="host_registration", observed_at="t0", value=_header()))
    return snapshot


# ------------------------------------------------------------------- records


def test_a_host_is_an_object_with_nested_objects():
    snapshot = _registered()
    merge(snapshot, Fragment(
        asset=ASSET, path="hardware.ports", state="ok", function="host_ports", observed_at="t1",
        value={"eno1": {"mac": "d8:5e:d3:44:ae:8c",
                        "lldp_neighbor": {"system": "qfx5110-02", "port": "xe-0/0/12"}}},
    ))
    host = snapshot.hosts[ASSET]
    assert isinstance(host, Host)
    assert isinstance(host.hardware.ports["eno1"], Port)
    assert host.hardware.ports["eno1"].lldp_neighbor.port == "xe-0/0/12"


def test_a_record_refuses_a_field_it_does_not_declare():
    with pytest.raises(RecordError):
        from_mapping(Port, {"mac": "aa:bb:cc:dd:ee:ff", "bogus": 1})


# Regression case: one name must not stand for two incompatible shapes.
def test_an_lldp_neighbour_needs_a_remote_observation():
    assert from_mapping(records.LldpNeighbor, {"chassis_id": "aa:bb:cc:dd:ee:ff"})
    with pytest.raises(RecordError):
        from_mapping(records.LldpNeighbor, {})


def test_a_mount_needs_the_source_as_reported_or_as_resolved():
    assert from_mapping(records.Mount, {"kind": "nfs", "source_path": "/x", "source_host": "node1"})
    with pytest.raises(RecordError):
        from_mapping(records.Mount, {"kind": "nfs", "source_path": "/x"})


def test_serialization_leaves_out_what_was_never_filled():
    tree = to_mapping(from_mapping(Port, {"mac": "aa:bb:cc:dd:ee:ff"}))
    assert tree == {"mac": "aa:bb:cc:dd:ee:ff"}


# Regression case: the declaration and the classes must describe the same records.
def test_every_record_class_matches_the_declaration(declaration):
    aliases = {"cls": "class"}
    for kind, spec in declaration.kinds.items():
        cls = getattr(records, kind, None)
        if cls is None:
            continue
        declared = set(spec["fields"]) | set(spec.get("runtime_fields", {}))
        implemented = {aliases.get(item.name, item.name) for item in fields(cls)}
        assert implemented == declared, kind


# --------------------------------------------------------------------- merge


# Regression case: an adapter model must never become the key of a port.
def test_merge_rejects_a_port_key_that_is_not_an_interface_name(declaration):
    key = "Realtek PCIe GbE Family Controller"
    assert declaration.check_field("Hardware", "ports", {key: {"mac": "94:de:80:b8:48:ef"}})


def test_partial_keeps_what_the_owner_could_not_collect():
    snapshot = _registered()
    merge(snapshot, Fragment(
        asset=ASSET, path="hardware.ports", state="ok", function="host_ports", observed_at="t1",
        value={"eno1": {"mac": "d8:5e:d3:44:ae:8c", "mtu": 1500,
                        "lldp_neighbor": {"system": "qfx5110-02", "port": "xe-0/0/12"}}},
    ))
    merge(snapshot, Fragment(
        asset=ASSET, path="hardware.ports", state="partial", function="host_ports",
        observed_at="t2", incomplete=("hardware.ports.*.lldp_neighbor",),
        value={"eno1": {"mac": "d8:5e:d3:44:ae:8c", "mtu": 9000}},
    ))
    port = read_path(snapshot, ASSET, "hardware.ports.eno1")
    assert port.mtu == 9000 and port.lldp_neighbor.port == "xe-0/0/12"


def test_failed_leaves_the_branch_and_does_not_move_the_observation_time():
    snapshot = _registered()
    merge(snapshot, Fragment(asset=ASSET, path="hardware.ports", state="ok",
                             function="host_ports", observed_at="t1",
                             value={"eno1": {"mac": "d8:5e:d3:44:ae:8c"}}))
    merge(snapshot, Fragment(asset=ASSET, path="hardware.ports", state="failed",
                             function="host_ports", observed_at="t9", reason="netconf timeout"))
    run = snapshot.runs[(ASSET, "host_ports")]
    assert read_path(snapshot, ASSET, "hardware.ports.eno1").mac == "d8:5e:d3:44:ae:8c"
    assert run.observed_at == "t1" and run.attempted_at == "t9"


def test_a_branch_merge_before_registration_is_refused():
    snapshot = Snapshot()
    with pytest.raises(MergeRejected):
        merge(snapshot, Fragment(asset=ASSET, path="hardware.ports", state="ok",
                                 function="host_ports", observed_at="t1",
                                 value={"eno1": {"mac": "d8:5e:d3:44:ae:8c"}}))


def test_re_registration_keeps_the_branches_it_does_not_carry():
    snapshot = _registered()
    merge(snapshot, Fragment(asset=ASSET, path="hardware.ports", state="ok",
                             function="host_ports", observed_at="t1",
                             value={"eno1": {"mac": "d8:5e:d3:44:ae:8c"}}))
    merge(snapshot, Fragment(asset=ASSET, path="", state="ok",
                             function="host_registration", observed_at="t2",
                             value=_header(checkmk_group="Storages")))
    host = snapshot.hosts[ASSET]
    assert host.checkmk_group == "Storages" and "eno1" in host.hardware.ports


# ---------------------------------------------------------------- livestatus


def test_query_catalogue_rejects_what_the_socket_must_not_see():
    with pytest.raises(ValueError):
        build_reader("/tmp/live", {"bad": {"table": "drop", "columns": ["name"]}})
    with pytest.raises(ValueError):
        build_reader("/tmp/live", {"bad": {"table": "hosts", "columns": ["name; GET"]}})


# Regression case: a value with spaces and slashes must not break the request.
def test_arguments_are_substituted_and_a_line_break_is_refused():
    reader = LivestatusReader(
        socket_path="/tmp/live",
        queries={"detail": Query(table="services", columns=("description",),
                                 filters=("description = $service",))},
    )
    assert reader._substitute(
        "description = $service", {"service": "HTTPS cpb/auth/login"}
    ) == "description = HTTPS cpb/auth/login"
    with pytest.raises(ValueError):
        asyncio.run(reader.run("detail", service="bad\nGET hosts"))


def test_the_pass_cache_answers_the_second_identical_request():
    calls: list[int] = []

    class Recording(LivestatusReader):
        async def _request(self, lines):
            calls.append(1)
            return [["node1"]]

    reader = Recording(socket_path="/tmp/live",
                       queries={"rows": Query(table="hosts", columns=("name",))})
    assert asyncio.run(reader.run("rows")) == [{"name": "node1"}]
    asyncio.run(reader.run("rows"))
    assert len(calls) == 1
    reader.forget()
    asyncio.run(reader.run("rows"))
    assert len(calls) == 2


def test_the_shipped_query_catalogue_loads():
    catalogue = yaml.safe_load((CONFIG / "queries.yml").read_text(encoding="utf-8"))
    reader = build_reader("/tmp/live", catalogue["queries"])
    assert "all_inventory" in reader.queries
    assert set(catalogue["paths"]) >= {"", "hardware.ports"}


# ---------------------------------------------------------------- collectors


def test_ports_skip_pseudo_interfaces_and_keep_the_snmp_identifier():
    rows = [
        {"index": 1, "name": "", "description": "Realtek PCIe GbE Family Controller",
         "phys_address": "94:DE:80:B8:48:EF", "speed": 1000000000, "oper_status": 1},
        {"index": 2, "name": "ppp_0", "description": "WAN Miniport", "phys_address": ""},
        {"index": 3, "name": "ae0", "phys_address": "aa:bb:cc:dd:ee:01"},
        {"index": 5, "name": "eth9", "phys_address": "00:00:00:00:00:00"},
        {"index": 4, "name": "eno1", "phys_address": "d8:5e:d3:44:ae:8c", "admin_status": 1},
    ]
    fragment = host_ports(_inventory(rows), "t0")
    assert set(fragment.value) == {"if1", "eno1", "eth9"}
    assert fragment.value["if1"]["speed_mbps"] == 1000
    assert fragment.rejected == 0
    assert "mac" not in fragment.value["eth9"]


def test_lldp_maps_a_junos_unit_index_onto_the_physical_port():
    rows = [{"index": 592, "name": "xe-0/0/1.0", "phys_address": "aa:bb:cc:dd:ee:02"},
            {"index": 10, "name": "xe-0/0/1", "phys_address": "aa:bb:cc:dd:ee:02"}]
    lldp = [{"local_port": "592", "neighbor_name": "kvmk8s-1.evogene.secure",
             "neighbor_port": "ens2f0", "neighbor_id": "D4:F5:EF:72:84:0C",
             "neighbor_address": "192.168.75.168"}]
    ports = host_ports(_inventory(rows, lldp), "t0").value
    neighbours = host_lldp(_inventory(rows, lldp), ports, "t0", platform="junos").value
    neighbor = neighbours["interfaces"]["xe-0/0/1"]["lldp_neighbors"][0]
    assert neighbor["system"] == "kvmk8s-1" and neighbor["port"] == "ens2f0"
    assert neighbor["chassis_id"] == "d4:f5:ef:72:84:0c"
    assert neighbor["management_addresses"] == [{"family": "ipv4", "value": "192.168.75.168"}]



# Regression case: a name must never become an identity anchor.
def test_asset_prefers_hardware_evidence_and_refuses_a_bare_name():
    assert asset_of(_inventory([], system={"uuid": "db938000-fd74-11e7-8000-d85ed344ae8c"}), {})[0] == "product_uuid"
    assert asset_of(None, {"if1": {"mac": "00:30:48:e0:a1:f8"}})[0] == "base_mac"
    assert asset_of(_inventory([], system={"uuid": "To be filled by O.E.M."}), {}) is None


def test_classify_reads_the_product_string_when_check_mk_has_no_label():
    platform, device, machine = classify(
        _inventory([], system={"product": "Juniper Networks, Inc. qfx5110-48s-4c"}), {})
    assert (platform, device, machine) == ("junos", "switch", "physical")


@pytest.mark.parametrize("role", [None, "storage", "firewall", "vm"])
def test_rack_server_evidence_fills_only_an_unknown_physical_role(role):
    tree = _inventory([], system={"manufacturer": "GIGABYTE", "family": "Server"})
    tree["Nodes"]["hardware"]["Nodes"]["chassis"] = {
        "Attributes": {"Pairs": {"type": "Rack Mount Chassis"}}}
    labels = {"cmk/os_family": "linux"}
    if role:
        labels["cmk/device_type"] = role
    assert classify(tree, labels) == ("linux", role or "server", "virtual" if role == "vm" else "physical")


def test_linux_alone_is_not_evidence_of_a_physical_server():
    assert classify(_inventory([]), {"cmk/os_family": "linux"}) == ("linux", None, "unknown")


def test_inventory_rows_without_a_tree_are_skipped():
    trees = parse_inventory([
        {"name": "node1", "mk_inventory": '{"Nodes": {}}'},
        {"name": "never-inventoried", "mk_inventory": ""},
        {"name": "broken", "mk_inventory": "not json"},
    ])
    assert list(trees) == ["node1"]


# --------------------------------------------------------------------- build


def test_build_skips_a_host_without_identity_evidence():
    raw = RawData(
        hosts={"ghost": {"name": "ghost", "labels": {"cmk/os_family": "linux"}},
               "node1": {"name": "node1", "address": "192.168.22.165",
                         "groups": ["Storages"], "labels": {"cmk/os_family": "linux"}}},
        inventory={"node1": _inventory([
            {"index": 4, "name": "eno1", "phys_address": "d8:5e:d3:44:ae:8c"}])},
    )
    snapshot = build(raw)
    assert [host.name for host in snapshot.hosts.values()] == ["node1"]
    assert snapshot.by_mac["d8:5e:d3:44:ae:8c"]
    assert compare(snapshot, None)["anchors"] == {"base_mac": 1}
    tree = as_tree(snapshot)["root"]["hosts"]
    assert next(iter(tree.values()))["hardware"]["ports"]["eno1"]["mac"] == "d8:5e:d3:44:ae:8c"


def test_topology2_does_not_import_the_first_generation_packages():
    package = Path(__file__).resolve().parents[1] / "nerdush" / "topology2"
    for module in package.glob("*.py"):
        text = module.read_text()
        assert "from nerdush.topology " not in text
        assert "from nerdush.topology." not in text
        assert "from nerdush.checkmk" not in text


# Regression case: a defined command that is never registered does nothing.
def test_graph2_dump_command_is_registered_like_resident_dump():
    source = (Path(__file__).resolve().parents[1] / "nerdush" / "telegram" / "app.py").read_text()
    assert 'CommandHandler("graph2_dump", graph2_dump_command, filters=authorized)' in source

