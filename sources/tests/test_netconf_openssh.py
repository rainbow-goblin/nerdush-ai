from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from nerdush.discovery.netconf_openssh import (
    NetconfTarget,
    collect_juniper_facts,
    inventory_netconf_targets,
)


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


def test_collect_juniper_facts_uses_openssh_and_parses_bounded_facts():
    hello = """<!-- banner --><hello xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"><capabilities><capability>urn:ietf:params:netconf:base:1.0</capability></capabilities><session-id>1</session-id></hello>]]>]]>"""
    reply = """<rpc-reply xmlns="urn:ietf:params:xml:ns:netconf:base:1.0" message-id="nerdush-system-information"><system-information><host-name>junos-310</host-name><hardware-model>ex4550-32f</hardware-model><os-name>junos</os-name><os-version>15.1R7-S13.5</os-version><serial-number>ABC123</serial-number></system-information></rpc-reply>]]>]]>"""
    closed = """<rpc-reply xmlns="urn:ietf:params:xml:ns:netconf:base:1.0" message-id="nerdush-close"><ok/></rpc-reply>]]>]]>"""
    completed = SimpleNamespace(returncode=0, stdout=hello + reply + closed, stderr="")
    target = NetconfTarget("junos-310", "192.0.2.249", "nerdush-netconf", 830, "/keys/id_rsa")

    with patch("nerdush.discovery.netconf_openssh.subprocess.run", return_value=completed) as run:
        facts = collect_juniper_facts(target, ssh_common_args="-o PubkeyAcceptedAlgorithms=+ssh-rsa")

    command = run.call_args.args[0]
    assert command[0] == "ssh"
    assert "-T" in command and "-s" in command
    assert "BatchMode=yes" in command
    assert "PubkeyAcceptedAlgorithms=+ssh-rsa" in command
    assert command[-1] == "netconf"
    assert "<get-system-information/>" in run.call_args.kwargs["input"]
    assert facts == {
        "ansible_net_hostname": "junos-310",
        "ansible_net_model": "ex4550-32f",
        "ansible_net_serialnum": "ABC123",
        "ansible_net_system": "junos",
        "ansible_net_version": "15.1R7-S13.5",
    }
