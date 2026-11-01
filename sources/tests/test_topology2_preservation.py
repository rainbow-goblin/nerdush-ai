"""Verify lossless projections for the observed 1.0.33 rejection conditions."""

import io
import json
from copy import deepcopy
from zipfile import ZipFile

import pytest
from nerdush.topology2.build import build
from nerdush.topology2.collectors import asset_of, host_lldp, host_ports
from nerdush.topology2.dump import compare, runs_report, write_graph2_dump
from nerdush.topology2.inventory import network
from nerdush.topology2.merge import default_declaration
from nerdush.topology2.records import (
    Host,
    ManagementAddress,
    RecordError,
    from_mapping,
    to_mapping,
)
from nerdush.topology2.sources import RawData


def tree(interfaces=(), dimms=(), lldp=(), routes=(), addresses=(), product="Model"):
    """Supply genuine Checkmk subtree shapes without contacting infrastructure."""

    def table(rows):
        return {"Table": {"Rows": list(rows)}}

    return {"Nodes": {
        "hardware": {"Nodes": {
            "system": {"Attributes": {"Pairs": {
                "uuid": "00000000-0000-0000-0000-000000000001", "manufacturer": "Vendor", "product": product,
            }}},
            "memory": {"Nodes": {"arrays": {"Nodes": {"devices": table(dimms)}}}},
        }},
        "software": {"Nodes": {
            "os": {"Attributes": {"Pairs": {"name": "Debian", "version": "13"}}},
            "bios": {"Attributes": {"Pairs": {"version": "1"}}},
        }},
        "networking": {"Nodes": {
            "interfaces": table(interfaces), "addresses": table(addresses), "routes": table(routes),
            "lldp_cache": {"Nodes": {"neighbors": table(lldp)}},
        }},
    }}


def snapshot(inventory, platform="linux", paths=None):
    """Exercise registration, collection, schema merge, indexing and export."""

    raw = RawData(hosts={"node": {"labels": {"cmk/os_family": platform}}}, inventory={"node": inventory})
    result = build(raw, **({"paths": paths} if paths is not None else {}))
    assert len(result.hosts) == 1
    assert all(run.state != "failed" for run in result.runs.values())
    host = next(iter(result.hosts.values()))
    data = to_mapping(host)
    assert not default_declaration().check_record("Host", data)
    assert to_mapping(from_mapping(Host, data)) == data
    return result, host


@pytest.mark.parametrize("ram_gib", [128, 144])
def test_flash_device_without_locator_is_retained_outside_installed_ram(ram_gib):
    inventory = tree(dimms=[
        {"locator": "RAM_A", "size": ram_gib * 2**30, "type": "DDR3", "form_factor": "DIMM", "index": 1},
        {"index": 25, "form_factor": "Other", "locator": "", "bank_locator": "", "type": "Flash",
         "manufacturer": "Micron/Numonyx", "serial": "", "part_number": "25Q Series", "speed": None,
         "size": 16777216},
    ])
    result, host = snapshot(inventory)
    assert host.hardware.memory.installed_bytes == ram_gib * 2**30
    flash = host.hardware.memory.flash_devices["index25"]
    assert flash.type == "Flash" and flash.size_bytes == 16777216
    assert flash.part_number == "25Q Series" and flash.source_index == 25
    assert result.runs[(host.asset, "memory")].state == "ok"
    assert result.runs[(host.asset, "memory")].rejected == 0


def test_partial_dimm_and_missing_locator_preserve_every_known_field():
    inventory = tree(dimms=[{"index": 2, "size": 1024, "type": "DDR4", "manufacturer": "Vendor"}])
    result, host = snapshot(inventory)
    module = host.hardware.memory.modules["index2"]
    assert module.manufacturer == "Vendor" and module.form_factor is None
    assert host.hardware.memory.installed_bytes == 1024
    assert module.issues == ("fields absent: form_factor",)
    assert result.runs[(host.asset, "memory")].rejected == 0


def test_missing_ram_size_keeps_the_module_but_does_not_invent_a_total():
    inventory = tree(dimms=[{"locator": "A1", "type": "DDR4", "part_number": "P1"}])
    _, host = snapshot(inventory)
    assert host.hardware.memory.modules["A1"].part_number == "P1"
    assert host.hardware.memory.installed_bytes is None


@pytest.mark.parametrize("reported", ["38:4F:49:60:4B", "38:4F:49:60:4B:5C:22", "00:00:00:00:00:00", ""])
def test_port_with_bad_or_missing_mac_survives_without_becoming_identity(reported):
    inventory = tree(interfaces=[{"name": "xe-0/0/7", "index": 513, "port_type": 6,
                                  "phys_address": reported, "speed": 10_000_000_000}])
    result, host = snapshot(inventory, "junos")
    port = host.hardware.ports["xe-0/0/7"]
    assert port.mac is None and port.speed_mbps == 10000
    assert port.reported_mac == (reported or None)
    assert not result.by_mac
    # Remove the independent UUID: malformed MAC must never become an anchor.
    inventory["Nodes"]["hardware"]["Nodes"]["system"]["Attributes"]["Pairs"] = {}
    assert asset_of(inventory, host_ports(inventory, "", platform="junos").value) is None
    assert result.runs[(host.asset, "host_ports")].rejected == 0


@pytest.mark.parametrize("name,platform", [("NULL0", "comware"), ("esi", "junos"),
                                          ("gr-0/0/0", "junos"), ("pfh-0/0/0", "junos"),
                                          ("pfe-0/0/0", "junos")])
def test_internal_interfaces_are_preserved_in_network_instead_of_physical_ports(name, platform):
    _, host = snapshot(tree(interfaces=[{"name": name, "index": 502, "phys_address": ""}]), platform)
    assert not host.hardware.ports
    assert host.network.interfaces[name].kind == "virtual"


def test_same_name_and_mac_with_distinct_indexes_survive_and_keys_do_not_depend_on_order():
    rows = [{"description": "enxba04a8758c35", "index": i, "phys_address": "BA:04:A8:75:8C:35"}
            for i in (6, 7)]
    first, second = tree(interfaces=rows), tree(interfaces=rows[::-1])
    ports1 = host_ports(first, "").value
    ports2 = host_ports(second, "").value
    assert ports1 == ports2
    assert set(ports1) == {"enxba04a8758c35/if6", "enxba04a8758c35/if7"}
    _, host = snapshot(first)
    assert {port.snmp_index for port in host.hardware.ports.values()} == {6, 7}
    assert len(host.network.interfaces) == 2


def test_repeated_or_colliding_source_indexes_do_not_overwrite_an_observation():
    rows = [{"name": "eno1", "index": 1}, {"name": "eno1", "index": 1}, {"name": "eno1/if1", "index": 3}]
    _, host = snapshot(tree(interfaces=rows))
    assert len(host.hardware.ports) == len(host.network.interfaces) == 3
    assert sum(port.name == "eno1" for port in host.hardware.ports.values()) == 2


@pytest.mark.parametrize("target", ["unreachable", "blackhole", "prohibit", "throw"])
def test_special_route_observation_does_not_fabricate_a_destination(target):
    result, host = snapshot(tree(routes=[{"target": target, "gateway": None, "type": "local", "device": "lo"}]))
    route = host.network.routes[0]
    assert route.type == target and route.reported_target == target
    assert route.destination is None and route.reported_type == "local"
    assert result.runs[(host.asset, "network")].rejected == 0


def test_bad_gateway_keeps_the_valid_route_and_reports_the_source_value():
    result = network(tree(routes=[{"target": "192.0.2.0/24", "device": "eno1", "gateway": "bad"}]), "networking")
    assert result.rejected == 0 and result.state == "partial"
    assert result.value["routes"][0]["destination"] == "192.0.2.0/24"
    assert result.value["routes"][0]["reported_gateway"] == "bad"
    assert "gateway" not in result.value["routes"][0]


def test_ipv6_addresses_routes_and_indexes_survive_export_with_family_specific_prefix_validation():
    result, host = snapshot(tree(interfaces=[{"name": "eno1", "index": 1}],
                                addresses=[{"type": "ipv6", "device": "eno1", "address": "2001:db8::1", "prefixlength": 64}],
                                routes=[{"target": "::/0", "gateway": "2001:db8::2", "device": "eno1", "type": "gateway"}]))
    assert host.network.routes[0].destination == "::/0"
    assert host.network.interfaces["eno1"].addresses["2001:db8::1"].prefix == 64
    assert result.by_ip["2001:db8::1"] == {host.asset}
    assert "2001:db8::/64" not in result.subnets
    assert result.runs[(host.asset, "network")].state == "ok"
    invalid = {"addresses": {"192.0.2.1": {"prefix": 64, "dns_names": []}}}
    assert default_declaration().check_record("Interface", invalid)


def test_multiple_and_virtual_lldp_neighbors_are_retained_and_counted_once():
    inventory = tree(interfaces=[{"name": "eno1", "index": 1}, {"name": "vnet0", "index": 2}], lldp=[
        {"local_port": "1", "neighbor_name": "server"}, {"local_port": "1", "neighbor_name": "bmc"},
        {"local_port": "vnet0", "neighbor_name": "vm"},
    ])
    _, host = snapshot(inventory)
    assert [n.system for n in host.hardware.ports["eno1"].lldp_neighbors] == ["server", "bmc"]
    assert host.hardware.ports["eno1"].lldp_neighbor is None
    assert host.network.interfaces["vnet0"].lldp_neighbors[0].system == "vm"
    result, _ = snapshot(inventory)
    assert compare(result, None)["lldp_links"] == 3
    assert result.runs[(host.asset, "host_lldp")].state == "ok"


def test_lldp_mac_reference_prefers_the_unique_physical_port_over_its_vlan():
    rows = [{"name": "Ten-GigabitEthernet1/0/16", "index": 16, "phys_address": "DC:68:0C:B2:97:A2"},
            {"name": "Vlan-interface55", "index": 55, "phys_address": "DC:68:0C:B2:97:A2"}]
    inventory = tree(interfaces=rows, lldp=[{"local_port": "DC:68:0C:B2:97:A2", "neighbor_name": "junos-314"}])
    result, host = snapshot(inventory, "comware")
    assert host.hardware.ports["Ten-GigabitEthernet1/0/16"].lldp_neighbors[0].system == "junos-314"
    assert result.runs[(host.asset, "host_lldp")].rejected == 0


def test_ambiguous_and_missing_lldp_local_ports_are_preserved_without_false_binding():
    rows = [{"name": f"eno{i}", "index": i, "phys_address": "02:00:00:00:00:01"} for i in (1, 2)]
    inventory = tree(interfaces=rows, lldp=[
        {"local_port": "02:00:00:00:00:01", "neighbor_name": "ambiguous"},
        {"local_port": "missing", "neighbor_name": "unresolved"},
    ])
    result, host = snapshot(inventory)
    assert len(host.network.lldp_unresolved) == 2
    assert host.network.lldp_unresolved[0].matches == ("eno1", "eno2")
    assert not any(interface.lldp_neighbors for interface in host.network.interfaces.values())
    assert result.runs[(host.asset, "host_lldp")].rejected == 0
    assert result.runs[(host.asset, "host_lldp")].state == "partial"


def test_lldp_preserves_non_mac_chassis_ids_remote_port_macs_and_all_management_addresses():
    inventory = tree(interfaces=[{"name": "eno1", "index": 1}], lldp=[
        {"local_port": "1", "neighbor_id": "vendor-chassis-01", "neighbor_port": "02:00:00:00:00:02",
         "neighbor_address": "192.0.2.1,2001:db8::1"},
    ])
    _, host = snapshot(inventory)
    neighbor = host.network.interfaces["eno1"].lldp_neighbors[0]
    assert neighbor.chassis_id is None and neighbor.reported_chassis_id == "vendor-chassis-01"
    assert neighbor.port == "02:00:00:00:00:02"
    assert [(a.family, a.value) for a in neighbor.management_addresses] == [("ipv4", "192.0.2.1"), ("ipv6", "2001:db8::1")]


@pytest.mark.parametrize("description", ["Linux node 5.10 x86_64", "FreeBSD node 14", "Windows Server 2022", "pfSense node 2.7", "TrueNAS-13.0"])
def test_os_description_moves_to_os_while_other_hardware_fields_remain(description):
    _, host = snapshot(tree(product=description))
    assert host.os.description == description
    assert host.hardware.server.model is None and host.hardware.server.vendor == "Vendor"


def test_lldp_collection_is_independent_of_branch_order_and_dump_uses_current_format():
    inventory = tree(interfaces=[{"name": "eno1", "index": 1}], lldp=[{"local_port": "1", "neighbor_name": "switch"}])
    paths = {"network.interfaces.*.lldp_neighbors": {"query": "all_inventory", "extract": "lldp"},
             "hardware.ports": {"query": "all_inventory", "extract": "ports"},
             "network": {"query": "all_inventory", "extract": "network", "subtree": "networking"}}
    result, host = snapshot(inventory, paths=paths)
    assert host.network.interfaces["eno1"].lldp_neighbors[0].system == "switch"
    output = io.BytesIO()
    write_graph2_dump(result, None, output)
    with ZipFile(output) as archive:
        assert json.loads(archive.read("manifest.json"))["format_version"] == 10
        exported = json.loads(archive.read("graph2.json"))["root"]["hosts"][host.asset]
    restored = from_mapping(Host, exported)
    assert to_mapping(restored, compact=True) == exported


def test_collectors_do_not_mutate_source_observations():
    inventory = tree(interfaces=[{"name": "eno1", "index": 1}], lldp=[{"local_port": "1", "neighbor_name": "switch"}])
    original = deepcopy(inventory)
    snapshot(inventory)
    assert inventory == original


def test_refresh_replaces_neighbors_without_mutating_previous_interface_lists():
    inventory = tree(interfaces=[{"name": "eno1", "index": 1}],
                     lldp=[{"local_port": "1", "neighbor_name": "current"}])
    interfaces = {"eno1": {"name": "eno1", "snmp_index": 1, "addresses": {},
                            "lldp_neighbors": [{"system": "previous"}]}}
    original = deepcopy(interfaces)
    fragment = host_lldp(inventory, {}, "", interfaces=interfaces)
    neighbors = fragment.value["interfaces"]["eno1"]["lldp_neighbors"]
    assert [neighbor["system"] for neighbor in neighbors] == ["current"]
    assert interfaces == original


@pytest.mark.parametrize("address,expected", [
    ("DC:68:0C:B2:97:9D", [("mac", "dc:68:0c:b2:97:9d")]),
    ("2001:0db8::1,192.0.2.1,DC:68:0C:B2:97:9D",
     [("ipv6", "2001:db8::1"), ("ipv4", "192.0.2.1"), ("mac", "dc:68:0c:b2:97:9d")]),
    ("", []),
])
def test_lldp_typed_addresses_preserve_source_and_do_not_require_neighbor_ip(address, expected):
    result, host = snapshot(tree(interfaces=[{"name": "eno1", "index": 1}], lldp=[
        {"local_port": "1", "neighbor_name": "switch", "neighbor_port": "Gi0/1",
         "neighbor_address": address},
    ]))
    neighbor = host.network.interfaces["eno1"].lldp_neighbors[0]
    assert [(a.family, a.value) for a in neighbor.management_addresses] == expected
    assert neighbor.reported_management_address == (address or None)
    assert neighbor.management_address == ("192.0.2.1" if "192.0.2.1" in address else None)
    assert not neighbor.issues
    assert result.runs[(host.asset, "host_lldp")].state == "ok"
    assert "subtype" not in to_mapping(neighbor)


@pytest.mark.parametrize("family,value", [("ipv4", "2001:db8::1"), ("ipv6", "192.0.2.1"),
                                          ("mac", "dc:68:0c:b2:97"), ("unknown", "192.0.2.1")])
def test_management_address_rejects_value_that_disagrees_with_family(family, value):
    with pytest.raises(RecordError):
        ManagementAddress(family=family, value=value)
    assert default_declaration().check_record("ManagementAddress", {"family": family, "value": value})


def test_lldp_bad_address_preserves_valid_siblings_and_reports_exact_value():
    result, host = snapshot(tree(interfaces=[{"name": "eno1", "index": 1}], lldp=[
        {"local_port": "1", "neighbor_name": "switch", "neighbor_address": "192.0.2.1,bad,dc:68:0c:b2:97:9d"},
    ]))
    neighbor = host.network.interfaces["eno1"].lldp_neighbors[0]
    assert [(a.family, a.value) for a in neighbor.management_addresses] == [
        ("ipv4", "192.0.2.1"), ("mac", "dc:68:0c:b2:97:9d")]
    assert "'bad'" in neighbor.issues[0]
    assert result.runs[(host.asset, "host_lldp")].rejected == 0


@pytest.mark.parametrize("description,platform,expected", [
    ("pfSense pf01.hpc.ocp4.internal 2.7.2-RELEASE FreeBSD 14.0-CURRENT amd64", "pfsense",
     {"product": "pfSense", "version": "2.7.2-RELEASE", "base": "FreeBSD", "base_version": "14.0-CURRENT"}),
    ("TrueNAS-13.0-U6.8 (5021f909d2). Hardware: amd64 Xeon. Software: FreeBSD 13.1-RELEASE-p9 (revision 199506)",
     "freebsd", {"product": "TrueNAS", "version": "13.0-U6.8", "base": "FreeBSD", "base_version": "13.1-RELEASE-p9"}),
    ("FreeBSD vmstore 14.1-RELEASE-p3 FreeBSD 14.1-RELEASE-p3 GENERIC amd64", "freebsd",
     {"product": "FreeBSD", "version": "14.1-RELEASE-p3", "base": "FreeBSD"}),
])
def test_known_os_descriptions_fill_product_without_mixing_base_system_version(description, platform, expected):
    inventory = tree(product=description)
    inventory["Nodes"]["software"]["Nodes"]["os"]["Attributes"]["Pairs"] = {}
    result, host = snapshot(inventory, platform)
    assert to_mapping(host.os) == {"description": description, **expected}
    run = result.runs[(host.asset, "os")]
    assert run.state == "ok" and not run.missing_fields


def test_linux_description_fills_kernel_without_inventing_debian_release():
    description = "Linux hamutale-vm 6.1.0-43-amd64 #1 SMP PREEMPT_DYNAMIC Debian 6.1.162-1 x86_64"
    inventory = tree(product=description)
    inventory["Nodes"]["software"]["Nodes"]["os"]["Attributes"]["Pairs"] = {}
    result, host = snapshot(inventory)
    assert host.os.kernel == "6.1.0-43-amd64"
    assert host.os.product is None and host.os.version is None
    report = runs_report(result)
    assert {"host": "node", "path": "os", "fields": ["product", "version"]} in report["quality"]["missing_fields"]


def test_juniper_vendor_comes_from_declared_format_and_original_description_survives():
    description = "Juniper Networks, Inc. ex4550-32f Ethernet Switch, kernel JUNOS 15.1R7.9, Build date: 2018-09-11"
    inventory = tree(product=description)
    pairs = inventory["Nodes"]["hardware"]["Nodes"]["system"]["Attributes"]["Pairs"]
    pairs.pop("manufacturer")
    pairs.update(model_name="Juniper EX4550-32F Ethernet Switch", serial="LX0214482530")
    result, host = snapshot(inventory, "junos")
    assert host.hardware.chassis.vendor == "Juniper Networks, Inc."
    assert host.hardware.chassis.description == description
    assert result.runs[(host.asset, "chassis")].state == "ok"


def test_structured_os_fields_take_priority_and_unknown_text_does_not_guess_metadata():
    _, host = snapshot(tree(product="pfSense pf01 2.7.2-RELEASE FreeBSD 14.0-CURRENT amd64"))
    assert host.os.product == "Debian" and host.os.version == "13"
    inventory = tree(product="TrueNAS future unknown format")
    inventory["Nodes"]["software"]["Nodes"]["os"]["Attributes"]["Pairs"] = {}
    _, host = snapshot(inventory)
    assert host.os.description == "TrueNAS future unknown format"
    assert host.os.product is None and host.os.version is None


def test_malformed_mac_is_reported_separately_from_missing_metadata():
    result, host = snapshot(tree(interfaces=[{"name": "eno1", "index": 1, "phys_address": "38:4F:49:60:4B"}]))
    quality = runs_report(result)["quality"]
    issue = next(i for i in quality["observation_issues"] if i["path"] == "hardware.ports.eno1")
    assert issue["host"] == "node" and "incomplete or malformed format" in issue["issues"][0]
    assert host.hardware.ports["eno1"].reported_mac == "38:4F:49:60:4B"
    assert all(not row["path"].startswith(("sources.", "resolution."))
               for row in quality["observation_issues"])
    source = [row for row in quality["source_issues"]
              if row["source"] == "check_mk" and row["path"] == "hardware.ports"]
    assert len(source) == 1 and "incomplete or malformed format" in source[0]["issues"][0]
