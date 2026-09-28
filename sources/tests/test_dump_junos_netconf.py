"""Exercise the operator dump without contacting a network device."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from nerdush.discovery import netconf_openssh


# Regression case: dump uses inventory transport and keeps rpc errors.
def test_dump_uses_inventory_transport_and_keeps_rpc_errors(
    monkeypatch, tmp_path: Path
) -> None:
    script = Path(__file__).resolve().parents[1] / "scripts" / "dump_junos_netconf.py"
    spec = importlib.util.spec_from_file_location("dump_junos_netconf", script)
    assert spec is not None and spec.loader is not None
    dump = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dump)

    settings = SimpleNamespace(
        runtime_inventory_path="/test/inventory",
        juniper_netconf_ssh_binary="ssh-test",
        juniper_netconf_ssh_common_args="-o BatchMode=yes",
        juniper_netconf_timeout_seconds=9,
    )
    target = SimpleNamespace(name="junos-314")
    monkeypatch.setattr(dump, "_topology", lambda path: settings)
    monkeypatch.setattr(netconf_openssh, "target_from_inventory", lambda path, host: target)
    monkeypatch.setattr(
        dump, "_requests", lambda include_config, extra_information_rpcs=None: {
            "system": netconf_openssh.NetconfRequest("one", "<get-system-information/>"),
            "lldp": netconf_openssh.NetconfRequest("two", "<get-lldp-neighbors-information/>"),
        },
    )
    calls = []

    # Execute the requested value.
    def execute(selected, requests, **kwargs):
        calls.append((selected, requests[0], kwargs))
        response = (
            "<rpc-reply><system-information/></rpc-reply>"
            if requests[0].message_id == "one"
            else "<rpc-reply><rpc-error><error-message>unsupported</error-message>"
                 "</rpc-error></rpc-reply>"
        )
        return {requests[0].message_id: ET.fromstring(response)}

    monkeypatch.setattr(netconf_openssh, "execute_netconf_requests", execute)
    assert dump.main(["junos-314", "--output", str(tmp_path)]) == 0
    assert len(calls) == 2
    assert all(call[0] is target for call in calls)
    assert all(call[2]["ssh_binary"] == "ssh-test" for call in calls)
    assert (tmp_path / "system.xml").exists()
    assert (tmp_path / "lldp.error.xml").exists()
    assert not (tmp_path / "lldp.xml").exists()
