"""Replay real EX/QFX RPC shapes through acquisition, graph merge and Cypher."""
from __future__ import annotations

import subprocess
import gzip
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET

import pytest

from nerdush.config import GraphEnrichmentSettings, Topology2QuerySettings
from nerdush.discovery import netconf_inventory as inventory
from nerdush.discovery import netconf_openssh as wire
from nerdush.topology2.build import build
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.dump import as_tree
from nerdush.topology2.enrichment import EnrichmentPass
from nerdush.topology2.enrichment_collectors import collect_netconf, load_standard, parse_netconf_replies
from nerdush.topology2.enrichment_projection import project
from nerdush.topology2.livestatus import build_reader
from nerdush.topology2.query import GraphQueryService
from nerdush.topology2.repository import ResidentGraph, Topology2Repository
from nerdush.topology2.sources import RawData

FIXTURES = Path(__file__).parent / "fixtures/netconf_inventory"
CAPTURED = "2026-10-08T20:17:03+00:00"


@pytest.fixture(scope="module")
def standard():
    return load_standard(str(Path(__file__).parents[1] / "YAML/enrichment.yml"), default_catalogue().declaration)


def replies(name):
    with gzip.open(FIXTURES / (name + ".xml.gz"), "rb") as stream:
        return {item.attrib["message-id"]: item for item in ET.parse(stream).getroot()}


def policy(priority=("netconf", "check_mk")):
    return GraphEnrichmentSettings(standard_file="YAML/enrichment.yml", source_priority=list(priority),
        include_inventory_hosts=True, concurrency=1, host_timeout_seconds=120, inventory_timeout_seconds=30)


def payload(name, standard):
    data = replies(name)
    facts = parse_netconf_replies(data, standard["sources"]["netconf"])
    for message, reply in data.items():
        if message.startswith("nerdush-optics-") and wire._rpc_error(reply) is None:
            facts.setdefault("netconf_optics", []).extend(inventory.parse_optics(reply)["netconf_optics"])
    return inventory.assemble(facts)


def graph(facts, standard, *, previous=None, inventory_tree=None, priority=("netconf", "check_mk"), captured_at=CAPTURED):
    enrichment = EnrichmentPass(standard, policy(priority), previous=previous)
    enrichment.add("fixture", "netconf", facts, default_catalogue().declaration, captured_at,
                   complete=facts.get("_complete", True))
    raw = RawData(hosts={"fixture": {"name": "fixture", "address": "198.18.22.247",
        "labels": {"cmk/os_family": "junos", "cmk/device_type": "switch"}}},
        inventory={"fixture": inventory_tree} if inventory_tree else {})
    return build(raw, enrichment=enrichment), enrichment


@pytest.mark.parametrize("name,ports,interfaces,vlans,aggregates,macs,optics", [
    ("ex4550-a", 29, 87, 5, 1, 107, 14),
    ("ex4550-b", 17, 64, 8, 2, 119, 15),
    ("ex4550-c", 32, 98, 7, 4, 134, 29),
    ("ex4550-unnamed", 7, 42, 6, 1, 54, 4),
    ("qfx5110", 44, 130, 7, 2, 100, 37),
])
def test_real_device_examples_survive_the_complete_graph_pipeline(standard, name, ports, interfaces, vlans, aggregates, macs, optics):
    """Check hand-counted populations, not only individual parser dictionaries."""
    snapshot, enrichment = graph(payload(name, standard), standard)
    assert len(snapshot.hosts) == 1
    host = next(iter(snapshot.hosts.values()))
    assert host.identity_anchor == "serial"
    assert len(host.hardware.ports) == ports
    assert len(host.network.interfaces) == interfaces
    assert len(host.network.vlans) == vlans
    assert len(host.network.aggregates) == aggregates
    assert len(host.network.mac_table) == macs
    assert sum(port.optics is not None for port in host.hardware.ports.values()) == optics
    assert len(host.hardware.routing_engines) == 1
    assert host.hardware.routing_engines["0"].model
    assert host.storage.filesystem_inventory
    assert host.hardware.environment
    assert host.hardware.virtual_chassis_members
    assert all(not observation.issues for observation in enrichment.observations.values()
               if observation.source == "netconf"), enrichment.observations
    tree = as_tree(snapshot)["root"]["hosts"][host.asset]
    assert tree["sources"]["netconf"]["raw"]["objects"]["netconf_replies"]["fields"]
    assert len(tree["sources"]["netconf"]["patch"]["network"]["vlans"]) == vlans
    assert len(tree["sources"]["netconf"]["patch"]["network"]["aggregates"]) == aggregates
    assert len(tree["sources"]["netconf"]["patch"]["network"]["mac_table"]) == macs
    assert tree["hardware"]["routing_engines"]["0"]["usable_memory_bytes"] > 0


@pytest.mark.parametrize("name", ["ex4550-september", "qfx5110-september"])
def test_older_xml_namespaces_and_missing_optional_rpcs_remain_usable(standard, name):
    facts = payload(name, standard)
    assert facts["_complete"] is False  # The older dump did not ask the newer RPCs.
    snapshot, _ = graph(facts, standard)
    host = next(iter(snapshot.hosts.values()))
    assert host.hardware.chassis.model
    assert host.hardware.routing_engines
    assert host.network.aggregates
    assert host.network.vlans
    assert all(port.mtu is None or type(port.mtu) is int for port in host.hardware.ports.values())


def test_qfx_addresses_lag_and_transceivers_are_bound_to_exact_objects(standard):
    snapshot, _ = graph(payload("qfx5110", standard), standard)
    host = next(iter(snapshot.hosts.values()))
    assert host.network.aggregates["ae0"].members == ("xe-0/0/0", "xe-0/0/1")
    assert host.network.aggregates["ae2"].members == ("xe-0/0/21", "xe-0/0/23")
    assert host.hardware.ports["xe-0/0/0"].master == "ae0"
    assert host.network.interfaces["xe-0/0/23"].master == "ae2"
    assert host.network.aggregates["ae0"].speed_mbps == 20000
    assert host.network.interfaces["irb.1"].addresses["198.18.22.247"].prefix == 22
    assert not host.network.interfaces["irb"].addresses
    assert not host.network.interfaces["xe-0/0/0"].addresses
    assert host.hardware.ports["xe-0/0/0"].mtu == 9216
    assert host.network.interfaces["irb.1"].mtu == 9202
    assert host.hardware.ports["xe-0/0/0"].transceiver.serial.startswith("FIXTURE-")
    assert host.hardware.ports["et-0/0/51"].optics.channels[0].lane == 0
    assert len(host.hardware.ports["et-0/0/51"].optics.channels) == 4
    assert host.hardware.routing_engines["0"].installed_memory_bytes == 4096 * 1024**2
    assert host.hardware.routing_engines["0"].usable_memory_bytes == 3871 * 1024**2
    assert host.hardware.memory.scope == "routing_engine"
    assert host.hardware.memory.installed_bytes == 4096 * 1024**2
    assert host.hardware.cpu is None  # An RE product model is not a CPU model.
    assert host.os.uptime.uptime_seconds > 0
    assert sum(len(port.lldp_neighbors or ()) for port in host.hardware.ports.values()) > 0
    assert host.network.interfaces[".local..0"].unprefixed_addresses == ("198.18.22.247",)


async def test_public_cypher_can_select_switch_details_from_the_new_graph(standard):
    snapshot, _ = graph(payload("qfx5110", standard), standard)
    repository = Topology2Repository(build_reader("/unused", default_catalogue()), live_enabled=False)
    repository._resident = ResidentGraph(snapshot, "fixture", CAPTURED)
    service = GraphQueryService(repository, Topology2QuerySettings())
    service.begin_scope("netconf")
    result = await service.query({"query": "MATCH (h:Host)-[:HAS_PORT]->(p:Port) "
        "WHERE h.name='fixture' AND p.name='xe-0/0/0' "
        "RETURN p.name AS port,p.speed_mbps AS speed,p.mtu AS mtu,p.master AS aggregate"}, scope="netconf")
    assert result["rows"] == [{"port": "xe-0/0/0", "speed": 10000, "mtu": 9216, "aggregate": "ae0"}], result
    assert result["query_complete"] is True, result
    result = await service.query({"query": "MATCH (r:RoutingEngine) "
        "RETURN r.model AS model,r.installed_memory_bytes AS ram"}, scope="netconf")
    assert result["rows"] == [{"model": "RE-QFX5110-48S-4C", "ram": 4294967296}], result


def test_failed_vlan_rpc_does_not_invalidate_or_retain_deleted_interfaces(standard):
    first = payload("qfx5110", standard)
    old, _ = graph(first, standard)
    newer = replies("qfx5110")
    newer.pop("nerdush-vlans")
    reply = newer["nerdush-interface-information"]
    for parent in reply.iter():
        for child in list(parent):
            if wire._root_name(child) == "physical-interface" and wire._direct_text(child, "name") == "xe-0/0/47":
                parent.remove(child)
    facts = parse_netconf_replies(newer, standard["sources"]["netconf"])
    assert facts["_branch_complete"]["network.interfaces"] is True
    assert facts["_branch_complete"]["network.vlans"] is False
    refreshed = "2026-10-08T21:17:03+00:00"
    snapshot, _ = graph(facts, standard, previous=old, captured_at=refreshed)
    host = next(iter(snapshot.hosts.values()))
    assert "xe-0/0/47" not in host.network.interfaces
    assert "xe-0/0/47" not in host.hardware.ports
    assert len(host.network.vlans) == 7
    retained = snapshot.inventory_observations[("fixture", "netconf", "network.vlans")]
    current = snapshot.inventory_observations[("fixture", "netconf", "network.interfaces")]
    assert retained.observed_at == CAPTURED and retained.complete is False
    assert current.observed_at == refreshed and current.complete is True


def test_independent_children_respect_checkmk_priority_and_fill_missing_fields(standard):
    facts = payload("qfx5110", standard)
    reported = next(row for row in facts["netconf_interfaces"] if row["name"] == "xe-0/0/0")
    row = {"name": "xe-0/0/0", "port_type": 6, "speed": 1000000000,
           "mtu": 12.5, "phys_address": reported["macaddress"]}
    tree = {"Nodes": {"networking": {"Nodes": {"interfaces": {"Table": {"Rows": [row]}}}}}}
    snapshot, _ = graph(facts, standard, inventory_tree=tree, priority=("check_mk", "netconf"))
    host = next(iter(snapshot.hosts.values()))
    assert host.hardware.ports["xe-0/0/0"].mtu == 9216
    assert host.network.interfaces["xe-0/0/0"].mtu == 9216
    assert host.hardware.ports["xe-0/0/0"].speed_mbps == 1000
    assert host.network.interfaces["xe-0/0/0"].speed_mbps == 1000
    assert host.hardware.ports["xe-0/0/0"].master == "ae0"
    assert len(host.network.interfaces) == 130


def test_system_rpc_failure_keeps_chassis_identity_and_other_branches(standard):
    data = replies("qfx5110")
    data.pop("nerdush-system-information")
    facts = parse_netconf_replies(data, standard["sources"]["netconf"])
    assert facts["ansible_net_serialnum"].startswith("FIXTURE-")
    snapshot, _ = graph(facts, standard)
    assert len(snapshot.hosts) == 1
    assert len(next(iter(snapshot.hosts.values())).hardware.ports) == 44


def test_vlan_ids_in_different_instances_do_not_merge_conflicting_members(standard):
    reply = ET.fromstring("<rpc-reply>" + "".join(
        f"<l2ng-l2ald-vlan-instance-group><l2ng-l2rtb-name>{instance}</l2ng-l2rtb-name>"
        f"<l2ng-l2rtb-vlan-name>{instance}</l2ng-l2rtb-vlan-name>"
        f"<l2ng-l2rtb-vlan-tag>22</l2ng-l2rtb-vlan-tag><l2ng-l2rtb-vlan-member>"
        f"<l2ng-l2rtb-vlan-member-interface>{port}*</l2ng-l2rtb-vlan-member-interface>"
        "</l2ng-l2rtb-vlan-member></l2ng-l2ald-vlan-instance-group>"
        for instance, port in (("tenant-a", "xe-0/0/1.0"), ("tenant-b", "xe-0/0/2.0"))) + "</rpc-reply>")
    facts = inventory.parse_vlans(reply)
    vlan = facts["netconf_vlans"][0]
    assert "members" not in vlan and "name" not in vlan
    assert {row["instance"] for row in vlan["observations"]} == {"tenant-a", "tenant-b"}
    observations = project("netconf", facts, standard, default_catalogue().declaration,
                           platform="junos", observed_at=CAPTURED)
    assert next(o for o in observations if o.path == "network.vlans").value["22"]["observations"]


def test_repeated_interface_names_and_indexes_keep_re_context(standard):
    body = "".join(f"<multi-routing-engine-item><re-name>{context}</re-name>"
        "<interface-information><physical-interface><name>xe-0/0/0</name>"
        "<snmp-index>500</snmp-index><link-level-type>Ethernet</link-level-type>"
        f"<mtu>{mtu}</mtu><logical-interface><name>xe-0/0/0.0</name></logical-interface>"
        "</physical-interface></interface-information></multi-routing-engine-item>"
        for context, mtu in (("re0", 1514), ("re1", 9216)))
    facts = wire._parse_interfaces(ET.fromstring("<rpc-reply>" + body + "</rpc-reply>"))
    observations = project("netconf", facts, standard, default_catalogue().declaration,
                           platform="junos", observed_at=CAPTURED)
    ports = next(o for o in observations if o.path == "hardware.ports").value
    interfaces = next(o for o in observations if o.path == "network.interfaces").value
    assert len(ports) == 2 and len(interfaces) == 4
    assert {value["mtu"] for value in ports.values()} == {1514, 9216}
    assert {value["source_context"] for value in ports.values()} == {"re0", "re1"}
    assert set(ports) <= set(interfaces)


@pytest.mark.parametrize("raw,expected", [("10Gbps", 10000), ("1000mbps", 1000),
    ("2.5Gbps", 2500), ("100Gbps", 100000), ("Unlimited", None), ("Unspecified", None)])
def test_speed_units_are_explicit_and_do_not_become_mtu(raw, expected):
    assert inventory.speed_mbps(raw) == expected


def test_zero_optical_power_and_namespaced_seconds_survive():
    reply = ET.fromstring('<rpc-reply xmlns:j="urn:junos"><physical-interface><name>xe-0/0/0</name>'
        '<optics-diagnostics><module-temperature j:celsius="0">0 degrees C</module-temperature>'
        '<module-voltage>0</module-voltage><laser-rx-optical-power-dbm>0</laser-rx-optical-power-dbm>'
        '</optics-diagnostics></physical-interface><up-time j:seconds="86400">1 day</up-time></rpc-reply>')
    optics = inventory.parse_optics(reply)["netconf_optics"][0]["optics"]
    assert optics["temperature_celsius"] == 0.0
    assert optics["voltage_volts"] == 0.0
    assert optics["channels"][0]["rx_power_dbm"] == 0.0
    assert wire.xml_reply_data(reply)["up-time"]["_attributes"]["{urn:junos}seconds"] == "86400"


def test_partial_wire_timeout_preserves_only_completed_replies():
    output = ('<hello><capabilities/></hello>]]>]]>'
        '<rpc-reply message-id="one"><system-information/></rpc-reply>]]>]]>'
        '<rpc-reply message-id="two"><unfinished>')
    target = wire.NetconfTarget("fixture", "192.0.2.1", "reader", 830, "/key")
    with patch.object(wire.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 3, output=output.encode())):
        result = wire.execute_netconf_requests(target, [wire.NetconfRequest("one", "<get-system-information/>"),
            wire.NetconfRequest("two", "<get-interface-information/>")], timeout_seconds=3)
    assert set(result) == {"one"}


def test_real_acquisition_requests_rich_inventory_and_only_unique_physical_optics(monkeypatch, tmp_path, standard):
    data = replies("qfx5110")
    key = tmp_path / "key"
    key.touch()
    connection = wire.NetconfTarget("fixture", "192.0.2.1", "reader", 830, str(key))
    monkeypatch.setattr(wire, "target_from_inventory", lambda *args: connection)
    optic_replies = {wire._first_text(reply, "name"): reply for message, reply in data.items()
                     if message.startswith("nerdush-optics-") and wire._rpc_error(reply) is None}
    calls = []
    def execute(target, requests, **kwargs):
        calls.append(requests)
        result = {}
        for request in requests:
            if request.message_id.startswith("nerdush-optics-"):
                name = wire._first_text(ET.fromstring(request.body), "interface-name")
                result[request.message_id] = optic_replies.get(name, ET.fromstring(
                    '<rpc-reply><rpc-error><error-message>not supported</error-message></rpc-error></rpc-reply>'))
            elif request.message_id in data:
                result[request.message_id] = data[request.message_id]
        return result
    monkeypatch.setattr(wire, "execute_netconf_requests", execute)
    settings = SimpleNamespace(runtime_inventory_path="unused", juniper_netconf_ssh_binary="ssh",
        juniper_netconf_ssh_common_args="", juniper_netconf_timeout_seconds=30,
        enrichment=SimpleNamespace(host_timeout_seconds=120))
    facts = collect_netconf(SimpleNamespace(inventory_name="fixture"), settings, standard)
    assert len(calls) == 2
    assert any("<detail/>" in request.body for request in calls[0])
    assert all("<get-configuration" not in request.body and "<get-config>" not in request.body for request in calls[0])
    assert all("<interface-name>" in request.body for request in calls[1])
    assert not any("<interface-name>irb" in request.body for request in calls[1])
    assert facts["_branch_complete"]["hardware.ports"] is True
    assert sum("optics" in row for row in facts["netconf_interfaces"]) == 37

