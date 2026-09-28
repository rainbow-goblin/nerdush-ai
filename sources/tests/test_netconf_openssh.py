import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from nerdush.discovery.netconf_openssh import (
    NetconfRpcError,
    NetconfTarget,
    _parse_chassis_inventory,
    _parse_interfaces,
    _parse_lldp_neighbors,
    collect_juniper_facts,
    inventory_netconf_targets,
    xml_reply_data,
)


# Regression case: chassis inventory keeps deep components with unambiguous paths.
def test_chassis_inventory_keeps_deep_components_with_unambiguous_paths():
    reply = ET.fromstring(
        "<rpc-reply><chassis-inventory><chassis><name>Chassis</name>"
        "<chassis-module><name>FPC 0</name><chassis-sub-module>"
        "<name>PIC 0</name><chassis-sub-sub-module><name>Port 0</name>"
        "<serial-number>ABC123</serial-number></chassis-sub-sub-module>"
        "</chassis-sub-module></chassis-module><chassis-module><name>FPC 1</name>"
        "<chassis-sub-module><name>PIC 0</name><chassis-sub-sub-module>"
        "<name>Port 0</name><serial-number>XYZ456</serial-number>"
        "</chassis-sub-sub-module></chassis-sub-module></chassis-module>"
        "</chassis></chassis-inventory></rpc-reply>"
    )
    components = _parse_chassis_inventory(reply)
    assert len(components) == 7
    assert {item["path"] for item in components if item["name"] == "Port 0"} == {
        "Chassis / FPC 0 / PIC 0 / Port 0",
        "Chassis / FPC 1 / PIC 0 / Port 0",
    }


# Regression case: chassis inventory does not drop components above legacy limit.
def test_chassis_inventory_does_not_drop_components_above_legacy_limit():
    reply = ET.Element("rpc-reply")
    chassis = ET.SubElement(ET.SubElement(reply, "chassis-inventory"), "chassis")
    ET.SubElement(chassis, "name").text = "Chassis"
    for index in range(600):
        module = ET.SubElement(chassis, "chassis-module")
        ET.SubElement(module, "name").text = f"FPC {index}"
    components = _parse_chassis_inventory(reply)
    assert len(components) == 601
    assert components[-1]["path"] == "Chassis / FPC 599"


# Regression case: discovery keeps all interfaces addresses and neighbors.
def test_discovery_keeps_all_interfaces_addresses_and_neighbors():
    reply = ET.Element("rpc-reply")
    interfaces = ET.SubElement(reply, "interface-information")
    for index in range(1030):
        port = ET.SubElement(interfaces, "physical-interface")
        ET.SubElement(port, "name").text = f"ge-0/0/{index}"
        if index == 1029:
            for address in range(70):
                ET.SubElement(port, "ifa-local").text = f"192.0.2.{address}/24"
    facts = _parse_interfaces(reply)
    assert len(facts["ansible_interfaces"]) == 1030
    assert len(facts["ansible_ge_0/0/1029"]["addresses"]) == 70

    neighbors = ET.Element("rpc-reply")
    for index in range(1030):
        entry = ET.SubElement(neighbors, "lldp-neighbor-information")
        ET.SubElement(entry, "lldp-local-interface").text = f"ge-0/0/{index}"
    assert len(_parse_lldp_neighbors(neighbors)) == 1030


# Reply with the requested value.
def _reply(message_id: str, body: str) -> str:
    return (
        '<rpc-reply xmlns="urn:ietf:params:xml:ns:netconf:base:1.0" '
        f'message-id="{message_id}">{body}</rpc-reply>]]>]]>'
    )


# Regression case: inventory netconf targets reads only juniper group.
def test_inventory_netconf_targets_reads_only_juniper_group(tmp_path: Path):
    inventory = tmp_path / "hosts"
    inventory.write_text(
        "[production]\nnode1 ansible_host=192.0.2.1\n\n"
        "[juniper_netconf]\n"
        "junos-310 ansible_host=192.0.2.249 ansible_user=nerdush-netconf "
        "ansible_port=830 ansible_private_key_file=/keys/id_rsa\n\n"
        "[linux:children]\nproduction\n",
        encoding="utf-8",
    )
    assert inventory_netconf_targets(inventory) == [
        NetconfTarget(
            name="junos-310",
            host="192.0.2.249",
            user="nerdush-netconf",
            port=830,
            private_key_file="/keys/id_rsa",
        )
    ]


# Regression case: collect juniper facts uses openssh and parses bounded facts.
def test_collect_juniper_facts_uses_openssh_and_parses_bounded_facts():
    hello = """<!-- banner --><hello xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"><capabilities><capability>urn:ietf:params:netconf:base:1.0</capability></capabilities><session-id>1</session-id></hello>]]>]]>"""
    reply = _reply(
        "nerdush-system-information",
        "<system-information><host-name>junos-310</host-name>"
        "<hardware-model>ex4550-32f</hardware-model><os-name>junos</os-name>"
        "<os-version>15.1R7-S13.5</os-version><serial-number>ABC123</serial-number>"
        "</system-information>",
    )
    chassis = _reply(
        "nerdush-chassis-inventory",
        "<chassis-inventory><chassis><name>Chassis</name>"
        "<serial-number>ABC123</serial-number><description>EX4550</description>"
        "</chassis></chassis-inventory>",
    )
    interfaces = _reply(
        "nerdush-interface-information",
        "<interface-information><physical-interface><name>xe-0/0/0</name>"
        "<admin-status>up</admin-status><oper-status>up</oper-status>"
        "<mtu>1514</mtu><speed>10Gbps</speed>"
        "<current-physical-address>00:11:22:33:44:55</current-physical-address>"
        "<logical-interface><name>xe-0/0/0.0</name>"
        "<address-family><ifa-local>192.0.2.249/24</ifa-local>"
        "<ifa-local>2001:db8::249/64</ifa-local></address-family>"
        "</logical-interface>"
        "</physical-interface></interface-information>",
    )
    lldp = _reply(
        "nerdush-lldp-neighbors",
        "<lldp-neighbors-information><lldp-neighbor-information>"
        "<lldp-local-interface>xe-0/0/0</lldp-local-interface>"
        "<lldp-remote-system-name>qfx02</lldp-remote-system-name>"
        "</lldp-neighbor-information></lldp-neighbors-information>",
    )
    uptime = _reply(
        "nerdush-system-uptime",
        "<system-uptime-information><system-booted-time>2026-08-01"
        "</system-booted-time><up-time>26 days</up-time>"
        "</system-uptime-information>",
    )
    closed = """<rpc-reply xmlns="urn:ietf:params:xml:ns:netconf:base:1.0" message-id="nerdush-close"><ok/></rpc-reply>]]>]]>"""
    completed = SimpleNamespace(
        returncode=0,
        stdout=hello + reply + chassis + interfaces + lldp + uptime + closed,
        stderr="",
    )
    target = NetconfTarget(
        "junos-310", "192.0.2.249", "nerdush-netconf", 830, "/keys/id_rsa"
    )

    with patch(
        "nerdush.discovery.netconf_openssh.subprocess.run", return_value=completed
    ) as run:
        facts = collect_juniper_facts(
            target, ssh_common_args="-o PubkeyAcceptedAlgorithms=+ssh-rsa"
        )

    command = run.call_args.args[0]
    assert command[0] == "ssh"
    assert "-T" in command and "-s" in command
    assert "BatchMode=yes" in command
    assert "PubkeyAcceptedAlgorithms=+ssh-rsa" in command
    assert command[-1] == "netconf"
    assert "<get-system-information/>" in run.call_args.kwargs["input"]
    assert facts["ansible_net_hostname"] == "junos-310"
    assert facts["ansible_net_model"] == "ex4550-32f"
    assert facts["ansible_net_serialnum"] == "ABC123"
    assert facts["ansible_net_version"] == "15.1R7-S13.5"
    assert facts["ansible_interfaces"] == ["xe-0/0/0", "xe-0/0/0.0"]
    assert facts["ansible_xe_0/0/0"]["active"] is True
    logical = facts["ansible_xe_0/0/0.0"]
    assert logical["ipv4"] == {"address": "192.0.2.249", "prefix_length": 24}
    assert logical["ipv6"] == {"address": "2001:db8::249", "prefix_length": 64}
    assert facts["ansible_net_chassis_inventory"][0]["serial_number"] == "ABC123"
    assert facts["ansible_net_neighbors"][0]["remote_system"] == "qfx02"
    assert facts["ansible_net_uptime"]["uptime"] == "26 days"
    assert "ansible_net_discovery_warnings" not in facts


# Regression case: xml reply data preserves rpc error diagnostics.
def test_xml_reply_data_preserves_rpc_error_diagnostics():
    reply = ET.fromstring(
        '<rpc-reply xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">'
        "<rpc-error><error-type>protocol</error-type>"
        "<error-tag>unknown-element</error-tag>"
        "<error-severity>error</error-severity>"
        "<error-path>/rpc/get-system-storage</error-path>"
        "<error-message>syntax error</error-message>"
        "<error-info><bad-element>get-system-storage</bad-element></error-info>"
        "</rpc-error></rpc-reply>"
    )

    with pytest.raises(NetconfRpcError) as raised:
        xml_reply_data(reply)

    assert raised.value.details == {
        "type": "protocol",
        "tag": "unknown-element",
        "severity": "error",
        "path": "/rpc/get-system-storage",
        "message": "syntax error",
        "info": {"bad-element": "get-system-storage"},
    }
