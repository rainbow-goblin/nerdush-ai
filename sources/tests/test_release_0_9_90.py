from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

from nerdush.discovery import service as discovery_service
from nerdush.discovery.inventory import render_inventory
from nerdush.discovery.probes import probe_targets_from_graph


# Regression case: reachable status does not hide derived linux access method.
def test_reachable_status_does_not_hide_derived_linux_access_method() -> None:
    graph = {
        "generation": "generation-hotfix",
        "nodes": [
            {
                "id": "host:node2",
                "type": "host",
                "name": "node2",
                "sources": ["ansible_inventory", "service_probes"],
                "attributes": {
                    "ansible_host": "192.168.22.162",
                    "criticality": "unmonitored",
                    "access": {"status": "reachable"},
                    "probes": {
                        "checkmk_agent": {
                            "available": True,
                            "agent_os": "Linux",
                        },
                        # A vendor OID is weaker than an explicit operating
                        # system and must not classify this server as SNMP-only.
                        "snmp": {"sys_object_id": "1.3.6.1.4.1.11.2.3"},
                    },
                },
            }
        ],
        "edges": [],
    }

    output = render_inventory(
        graph,
        {"node2": {"ansible_host": "192.168.22.162"}},
        set(),
    )

    assert "[managed]\nnode2 ansible_host=192.168.22.162" in output
    assert "[linux]\nnode2 ansible_host=192.168.22.162" in output


# Regression case: successful runner with missing target facts is partial.
def test_successful_runner_with_missing_target_facts_is_partial(
    tmp_path: Path,
    monkeypatch,
) -> None:
    inventory = tmp_path / "ansible-hosts"
    inventory.write_text(
        "[managed]\nnode2 ansible_host=192.168.22.162\n\n"
        "[linux]\nnode2 ansible_host=192.168.22.162\n\n"
        "[all:children]\nmanaged\n",
        encoding="utf-8",
    )

    monkeypatch.setitem(
        sys.modules,
        "ansible_runner",
        SimpleNamespace(
            run=lambda **_kwargs: SimpleNamespace(status="successful", rc=0)
        ),
    )
    monkeypatch.setattr(
        discovery_service,
        "collect_inventory_juniper_facts",
        lambda *_args, **_kwargs: ({}, []),
    )

    facts, status = discovery_service._collect_ansible_facts(
        str(inventory),
        30,
        1,
    )

    assert facts == {}
    assert status["state"] == "partial"
    assert status["runner_status"] == "successful"
    assert status["runner_rc"] == 0
    assert status["linux_hosts_targeted"] == 1
    assert status["linux_hosts_ok"] == 0
    assert status["linux_hosts_missing"] == ["node2"]
    assert status["failures"][-1]["event"] == "facts_missing"


# Regression case: active baseline host is a probe target without checkmk.
def test_active_baseline_host_is_a_probe_target_without_checkmk() -> None:
    graph = {
        "nodes": [
            {
                "id": "host:node2",
                "type": "host",
                "name": "node2",
                "sources": ["ansible_inventory"],
                "attributes": {"ansible_host": "192.168.22.162"},
            },
            {
                "id": "observation:192.168.75.244",
                "type": "host",
                "name": "192.168.75.244",
                "sources": ["nmap"],
                "attributes": {"address": "192.168.75.244"},
            },
        ]
    }

    assert probe_targets_from_graph(graph) == {"node2": "192.168.22.162"}
