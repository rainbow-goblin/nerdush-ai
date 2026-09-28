import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from nerdush.discovery.inventory import (
    is_linux_host,
    parse_inventory_baseline,
    render_inventory,
    write_validated_inventory,
)
from nerdush.discovery.probes import (
    _probe_checkmk_agent,
    parse_checkmk_agent_output,
    probe_targets_from_graph,
)
from nerdush.discovery.service import _collect_ansible_facts
from nerdush.topology.graph import build_canonical_graph
from nerdush.topology.hardware import (
    build_hardware_documents,
    matched_hardware_collectors,
    select_hardware_section,
)
from nerdush.topology.projection import compact_graph, compact_host_node


# Regression case: compact host projection normalizes platform and replaces heavy facts.
def test_compact_host_projection_normalizes_platform_and_replaces_heavy_facts():
    node = {
        "id": "host:qfx01",
        "type": "host",
        "name": "qfx01",
        "aliases": ["qfx01", "192.0.2.10"],
        "attributes": {
            "address": "192.0.2.10",
            "criticality": "production",
            "unaccounted": False,
            "facts": {
                "system": "junos-qfx",
                "distribution": "Junos",
                "distribution_version": "15.1X53",
                "model": "qfx5110-48s-4c",
                "serial_number": "AB123",
                "interfaces": [{"name": f"xe-0/0/{index}"} for index in range(48)],
                "chassis_inventory": [{"name": "Chassis"}],
                "lldp_neighbors": [{"remote_system": "qfx02"}],
                "collector_warnings": [],
            },
            "probes": {
                "snmp": {"available": True, "port": 161},
                "netconf": {"available": True, "port": 830},
            },
        },
        "sources": ["checkmk_livestatus", "openssh_netconf"],
        "evidence": [
            {"source": "openssh_netconf", "observed_at": "2026-08-27T00:00:00Z"}
        ],
    }

    summary = compact_host_node(node)

    assert summary["schema"] == "host-summary/v3"
    assert summary["platform"]["family"] == "junos"
    assert summary["identity"]["model"] == "qfx5110-48s-4c"
    assert summary["inventory_counts"] == {
        "interfaces": 48,
        "chassis_components": 1,
        "lldp_neighbors": 1,
        "storage_devices": 0,
    }
    assert "facts" not in summary
    assert "interfaces" not in summary
    access = summary["data_access"]
    assert access["inspection"]["tool"] == "inspect_infrastructure"
    assert access["inspection"]["sections"]["interfaces"]["data_paths"] == [
        "network.interfaces", "network.snmp_interfaces",
    ]
    assert "get_junos_interfaces" not in json.dumps(access)
    assert len(node["attributes"]["facts"]["interfaces"]) == 48


# Regression case: compact graph keeps edges and exposes only model visible interfaces.
def test_compact_graph_keeps_edges_and_exposes_only_model_visible_interfaces():
    graph = {
        "generation": "test",
        "nodes": [
            {
                "id": "host:win1",
                "type": "host",
                "name": "win1",
                "aliases": ["win1"],
                "attributes": {
                    "checkmk_labels": {"cmk/os_type": "windows"},
                    "probes": {"checkmk_agent": {"available": True, "port": 6556}},
                },
                "sources": ["checkmk_livestatus", "service_probes"],
                "evidence": [],
            },
            {"id": "service:cpu", "type": "service", "name": "CPU"},
        ],
        "edges": [
            {
                "id": "edge:cpu",
                "relation": "runs_on",
                "from": "service:cpu",
                "to": "host:win1",
            }
        ],
    }

    projected = compact_graph(graph)

    assert projected["view"] == "compact"
    assert projected["edges"] == graph["edges"]
    host = projected["nodes"][0]
    assert host["platform"]["family"] == "windows"
    access = host["data_access"]
    assert access["inspection"]["tool"] == "inspect_infrastructure"
    assert set(access["inspection"]["sections"]) >= {
        "status",
        "problems",
        "changes",
        "downtime",
    }
    assert access["topology"]["tool"] == "explore_topology"
    assert access["network_probe"]["tool"] == "run_network_diagnostics"
    assert "get_host_details" not in json.dumps(access)
    assert graph["nodes"][0]["attributes"]["checkmk_labels"] == {
        "cmk/os_type": "windows"
    }


# Regression case: compact linux host points to public facades and passport paths.
def test_compact_linux_host_points_to_public_facades_and_passport_paths():
    summary = compact_host_node(
        {
            "id": "host:node1",
            "type": "host",
            "name": "node1",
            "attributes": {
                "checkmk_labels": {"cmk/os_type": "linux"},
                "probes": {"checkmk_agent": {"available": True, "port": 6556}},
            },
            "sources": ["checkmk_livestatus", "service_probes"],
            "evidence": [],
        }
    )

    access = summary["data_access"]
    inspection = access["inspection"]
    assert inspection["tool"] == "inspect_infrastructure"
    assert inspection["sections"]["os"]["data_paths"] == ["system.summary"]
    assert inspection["sections"]["hardware"]["data_paths"] == ["hardware.live"]
    assert inspection["sections"]["interfaces"]["data_paths"] == ["network.interfaces"]
    assert inspection["sections"]["storage"]["data_paths"] == ["storage.summary"]
    assert inspection["sections"]["logs"]["data_paths"] == [
        "logs.system.anomalies",
        "logs.system.lines",
    ]
    assert set(inspection["sections"]["diagnostics"]["selectors"]) >= {
        "cpu",
        "memory",
        "pressure",
        "cgroups",
        "network_stack",
        "sockets",
        "firewall",
        "services",
    }
    assert access["network_probe"]["tool"] == "run_network_diagnostics"
    assert "get_linux_" not in json.dumps(access)


# Regression case: full hardware facts are retained and secret fields are redacted.
def test_full_hardware_facts_are_retained_and_secret_fields_are_redacted():
    graph = {
        "generation": "gen-1",
        "nodes": [
            {
                "id": "host:node1",
                "type": "host",
                "name": "node1",
                "aliases": ["node1.example.test", "192.0.2.10"],
                "attributes": {"address": "192.0.2.10"},
            }
        ],
    }
    facts = {
        "node1": {
            "ansible_product_name": "PowerEdge R740",
            "ansible_product_serial": "SERIAL-1",
            "ansible_processor_vcpus": 64,
            "ansible_memtotal_mb": 262144,
            "ansible_devices": {
                "sda": {"model": "SSD", "serial": "DISK-1", "size": "1 TB"}
            },
            "ansible_device_links": {"ids": {"sda": ["wwn-DISK-1"]}},
            "ansible_env": {
                "PATH": "/usr/bin",
                "API_TOKEN": "must-not-survive",
            },
        }
    }

    documents = build_hardware_documents(
        graph, facts, observed_at="2026-08-28T00:00:00+00:00"
    )
    document = documents["host:node1"]

    assert document["facts"]["ansible_devices"] == facts["node1"]["ansible_devices"]
    assert (
        document["facts"]["ansible_device_links"]
        == facts["node1"]["ansible_device_links"]
    )
    assert document["facts"]["ansible_env"]["PATH"] == "/usr/bin"
    assert document["facts"]["ansible_env"]["API_TOKEN"] == "<redacted>"
    assert document["summary"]["storage_devices"] == 1
    assert document["summary"]["product_name"] == "PowerEdge R740"
    storage = select_hardware_section(document, "storage")
    assert storage["facts"]["ansible_devices"]["sda"]["serial"] == "DISK-1"


# Regression case: duplicate hardware collectors are not reported as unmapped.
def test_duplicate_hardware_collectors_are_not_reported_as_unmapped():
    graph = {
        "generation": "gen-duplicate",
        "nodes": [
            {
                "id": "host:intkvm1",
                "type": "host",
                "name": "intkvm1",
                "aliases": [
                    "intkvm1.evogene.secure",
                    "192.168.75.213",
                ],
                "attributes": {
                    "address": "192.168.55.243",
                    "ansible_inventory_name": "intkvm1.evogene.secure",
                },
            }
        ],
    }
    facts = {
        "intkvm1.evogene.secure": {
            "ansible_product_name": "FQDN collector",
        },
        "192.168.75.213": {
            "ansible_product_name": "IP collector",
        },
        "intkvm1": {
            "ansible_product_name": "Canonical collector",
        },
        "unrelated": {
            "ansible_default_ipv4": {"address": "198.51.100.99"},
        },
    }

    documents = build_hardware_documents(
        graph,
        facts,
        observed_at="2026-09-05T00:00:00+00:00",
    )
    document = documents["host:intkvm1"]
    matched = matched_hardware_collectors(documents)

    assert document["collector_host"] == "intkvm1"
    assert document["collector_hosts"] == [
        "192.168.75.213",
        "intkvm1",
        "intkvm1.evogene.secure",
    ]
    assert document["summary"]["product_name"] == "Canonical collector"
    assert matched == {
        "192.168.75.213",
        "intkvm1",
        "intkvm1.evogene.secure",
    }
    assert set(facts) - matched == {"unrelated"}


# Set up the test scenario for checkmk.
def _checkmk():
    return {
        "hosts": [
            {
                "name": "node3",
                "display_name": "ceph-node3",
                "address": "192.0.2.3",
                "parents": ["switch1"],
                "groups": ["linux"],
                "labels": {"criticality": "production"},
                "state": 0,
                "hard_state": 0,
            }
        ],
        "services": [
            {
                "host_name": "node3",
                "description": "Filesystem /",
                "state": 0,
                "hard_state": 0,
                "groups": [],
                "labels": {},
                "check_command": "check_mk",
            }
        ],
    }


# Regression case: checkmk is authoritative and unknown nmap host stays an observation.
def test_checkmk_is_authoritative_and_unknown_nmap_host_stays_an_observation():
    graph = build_canonical_graph(
        checkmk=_checkmk(),
        nmap={
            "networks": [
                {
                    "network_id": "test",
                    "hosts": [
                        {"ip": "192.0.2.3", "hostname": "wrong-name", "ports": []},
                        {"ip": "192.0.2.44", "hostname": "new-host", "ports": []},
                    ],
                }
            ]
        },
    )
    by_id = {node["id"]: node for node in graph["nodes"]}
    assert by_id["host:node3"]["name"] == "node3"
    assert by_id["host:node3"]["attributes"]["criticality"] == "production"
    assert "host:unaccounted:192.0.2.44" not in by_id
    # Check_MK alone does not authenticate the IP used by a raw scan.
    assert graph["normalization"]["unresolved_observations"]["nmap"] == 2


# Regression case: reachability parent is not causal.
def test_reachability_parent_is_not_causal():
    graph = build_canonical_graph(checkmk=_checkmk())
    parent = next(
        edge for edge in graph["edges"] if edge["relation"] == "reachability_parent"
    )
    assert parent["causal"] is False
    assert parent["attributes"]["causal_evidence"] is False


# Regression case: checkmk service catalog is not duplicated in structural graph.
def test_checkmk_service_catalog_is_not_duplicated_in_structural_graph():
    graph = build_canonical_graph(checkmk=_checkmk())

    assert not any(node["type"] == "service" for node in graph["nodes"])
    assert not any(edge["relation"] == "runs_on" for edge in graph["edges"])
    assert graph["summary"]["services"] == 0


# Regression case: netconf facts publish interfaces hardware and lldp edges.
def test_netconf_facts_publish_interfaces_hardware_and_lldp_edges():
    checkmk = {
        "hosts": [
            {
                "name": "qfx01",
                "address": "192.0.2.10",
                "groups": [],
                "labels": {},
            },
            {
                "name": "qfx02",
                "address": "192.0.2.11",
                "groups": [],
                "labels": {},
            },
        ],
        "services": [],
    }
    graph = build_canonical_graph(
        checkmk=checkmk,
        ansible_facts={
            "qfx01": {
                "ansible_net_system": "Junos",
                "ansible_net_hostname": "qfx01",
                "ansible_net_model": "qfx5110-48s-4c",
                "ansible_net_chassis_inventory": [
                    {"name": "Chassis", "serial_number": "AB123"}
                ],
                "ansible_interfaces": ["xe-0/0/0"],
                "ansible_xe_0/0/0": {
                    "active": True,
                    "oper_status": "up",
                    "addresses": [
                        {
                            "family": "ipv4",
                            "address": "198.51.100.1",
                            "prefix_length": 31,
                        }
                    ],
                },
                "ansible_net_neighbors": [
                    {
                        "local_interface": "xe-0/0/0",
                        "remote_system": "qfx02",
                        "remote_port_id": "xe-0/0/1",
                    }
                ],
            }
        },
    )
    nodes = {node["id"]: node for node in graph["nodes"]}
    qfx = nodes["host:qfx01"]
    assert qfx["attributes"]["facts"]["model"] == "qfx5110-48s-4c"
    assert (
        qfx["attributes"]["facts"]["chassis_inventory"][0]["serial_number"] == "AB123"
    )
    assert "interfaces" not in qfx["attributes"]["facts"]
    assert "lldp_neighbors" not in qfx["attributes"]["facts"]
    assert qfx["attributes"]["inventory_counts"] == {
        "interfaces": 1,
        "lldp_neighbors": 1,
        "chassis_components": 1,
        "storage_devices": 0,
    }
    summary = compact_host_node(qfx)
    assert summary["inventory_counts"] == {
        "interfaces": 1,
        "lldp_neighbors": 1,
        "chassis_components": 1,
        "storage_devices": 0,
    }
    interface = next(node for node in graph["nodes"] if node["type"] == "interface")
    assert interface["sources"] == ["openssh_netconf"]
    assert interface["attributes"]["addresses"][0]["prefix_length"] == 31
    link = next(
        edge
        for edge in graph["edges"]
        if edge["relation"] == "connected_to" and edge["to"] == "host:qfx02"
    )
    assert link["from"] == interface["id"]
    assert link["sources"] == ["openssh_netconf"]


# Regression case: inventory preserves safe baseline vars and groups.
def test_inventory_preserves_safe_baseline_vars_and_groups(tmp_path: Path):
    baseline_path = tmp_path / "hosts"
    baseline_path.write_text(
        "[all]\n"
        "node3 ansible_host=192.0.2.3 ansible_python_interpreter=/opt/python3\n"
        "#old-switch ansible_host=192.0.2.9 ansible_connection=disabled\n",
        encoding="utf-8",
    )
    baseline, disabled = parse_inventory_baseline(baseline_path)
    graph = build_canonical_graph(checkmk=_checkmk(), inventory_hosts=baseline)
    content = render_inventory(graph, baseline, disabled)
    assert "[managed]" in content
    assert "node3 ansible_host=192.0.2.3" in content
    assert "ansible_python_interpreter=/opt/python3" in content
    assert "old-switch" not in content
    # Criticality is now published as a host variable instead of a group.
    assert "[production]" in content


# Regression case: inventory preserves explicit pfsense group.
def test_inventory_preserves_explicit_pfsense_group(tmp_path: Path):
    baseline_path = tmp_path / "hosts"
    baseline_path.write_text(
        "[pfsense]\n"
        "pf01 ansible_host=192.0.2.10 ansible_user=root "
        "ansible_private_key_file=/keys/pf01\n",
        encoding="utf-8",
    )
    baseline, disabled = parse_inventory_baseline(baseline_path)
    graph = build_canonical_graph(
        checkmk={"hosts": [], "services": []}, inventory_hosts=baseline
    )
    content = render_inventory(graph, baseline, disabled)

    assert baseline["pf01"]["nerdush_platform"] == "pfsense"
    host = next(node for node in graph["nodes"] if node["name"] == "pf01")
    assert host["attributes"]["ansible_inventory_name"] == "pf01"
    assert "[pfsense]\npf01 ansible_host=192.0.2.10" in content
    assert "ansible_private_key_file=/keys/pf01" in content
    assert "[all:children]\nmanaged\njuniper_netconf\npfsense" in content


# Regression case: inventory excludes logical hosts without connectable addresses.
def test_inventory_excludes_logical_hosts_without_connectable_addresses():
    graph = {
        "generation": "test",
        "nodes": [
            {
                "type": "host",
                "name": "operations-backup",
                "sources": ["checkmk_livestatus"],
                "attributes": {
                    "address": "0.0.0.0",
                    "criticality": "production",
                },
            },
            {
                "type": "host",
                "name": "node3",
                "sources": ["checkmk_livestatus"],
                "attributes": {
                    "address": "192.0.2.3",
                    "criticality": "production",
                    "checkmk_groups": ["linux"],
                },
            },
        ],
    }
    content = render_inventory(
        graph,
        {
            "operations-backup": {"ansible_host": "0.0.0.0"},
            "node3": {"ansible_host": "192.0.2.3"},
        },
        set(),
    )
    assert "operations-backup" not in content
    assert "node3 ansible_host=192.0.2.3" in content


# Regression case: inventory includes host explicitly permitted by the baseline.
def test_inventory_includes_host_explicitly_permitted_by_the_baseline():
    graph = {
        "generation": "test",
        "nodes": [
            {
                "type": "host",
                "name": "winitu",
                "sources": ["ansible_inventory"],
                "attributes": {
                    "address": "192.0.2.166",
                    "criticality": "unmonitored",
                },
            },
            {
                "type": "host",
                "name": "node3",
                "sources": ["checkmk_livestatus"],
                "attributes": {
                    "address": "192.0.2.3",
                    "criticality": "production",
                    "checkmk_groups": ["linux"],
                },
            },
        ],
    }
    content = render_inventory(
        graph,
        {
            "winitu": {
                "ansible_host": "192.0.2.166",
                "ansible_python_interpreter": "/opt/python3.9/bin/python3.9",
            },
            "node3": {"ansible_host": "192.0.2.3"},
        },
        set(),
    )
    assert "winitu ansible_host=192.0.2.166" in content
    assert "node3 ansible_host=192.0.2.3" in content


# Regression case: inventory contains only explicit linux hosts.
def test_inventory_contains_only_explicit_linux_hosts():
    graph = {
        "generation": "test",
        "nodes": [
            {
                "type": "host",
                "name": "linux-node",
                "sources": ["checkmk_livestatus"],
                "attributes": {
                    "address": "192.0.2.10",
                    "checkmk_labels": {"cmk/os_type": "linux"},
                },
            },
            {
                "type": "host",
                "name": "windows-node",
                "sources": ["checkmk_livestatus"],
                "attributes": {
                    "address": "192.0.2.11",
                    "checkmk_labels": {"cmk/os_type": "windows"},
                },
            },
            {
                "type": "host",
                "name": "junos-node",
                "sources": ["checkmk_livestatus", "nmap"],
                "attributes": {
                    "address": "192.0.2.12",
                    "checkmk_labels": {"cmk/device_type": "switch"},
                    "nmap": {"os": {"name": "Juniper JUNOS"}},
                },
            },
            {
                "type": "host",
                "name": "freebsd-node",
                "sources": ["nmap"],
                "attributes": {
                    "address": "192.0.2.13",
                    "nmap": {"os": {"classes": [{"osfamily": "FreeBSD"}]}},
                },
            },
        ],
    }
    content = render_inventory(graph, {}, set())
    assert "linux-node ansible_host=192.0.2.10" in content
    # Every permitted machine is listed; the access method decides the group,
    # so an unsupported platform is visible instead of silently missing.
    for group in ("[linux]", "[windows]", "[junos]"):
        assert group in content
    # Seen only by the scanner: observation is not permission.
    assert "freebsd-node" not in content


# Regression case: checkmk agent linux evidence allows ansible inventory.
def test_checkmk_agent_linux_evidence_allows_ansible_inventory():
    node = {
        "type": "host",
        "name": "agent-linux",
        "sources": ["checkmk_livestatus", "service_probes"],
        "attributes": {
            "address": "192.0.2.20",
            "probes": {"checkmk_agent": {"available": True, "agent_os": "linux"}},
        },
    }
    assert is_linux_host(node) is True
    content = render_inventory({"generation": "test", "nodes": [node]}, {}, set())
    assert "agent-linux ansible_host=192.0.2.20" in content


# Regression case: juniper with open netconf uses read only key account.
def test_juniper_with_open_netconf_uses_read_only_key_account():
    graph = {
        "generation": "test",
        "nodes": [
            {
                "id": "host:junos-310",
                "type": "host",
                "name": "junos-310",
                "sources": ["checkmk_livestatus", "nmap"],
                "attributes": {
                    "address": "192.0.2.243",
                    "nmap": {"os": {"name": "Juniper JUNOS"}},
                },
            },
            {
                "id": "endpoint:netconf",
                "type": "service",
                "name": "netconf-ssh",
                "attributes": {
                    "service_kind": "network_endpoint",
                    "protocol": "tcp",
                    "port": 830,
                },
            },
        ],
        "edges": [
            {
                "relation": "runs_on",
                "from": "endpoint:netconf",
                "to": "host:junos-310",
            }
        ],
    }
    content = render_inventory(
        graph,
        {},
        set(),
        juniper_netconf_enabled=True,
        juniper_netconf_user="nerdush-netconf",
        juniper_netconf_port=830,
        juniper_netconf_private_key_file="/opt/nerdush/keys/id_rsa",
    )
    assert "[juniper_netconf]" in content
    assert "junos-310 ansible_host=192.0.2.243" in content
    assert "ansible_host=192.0.2.243" in content
    assert "ansible_connection" not in content
    assert "ansible_network_os" not in content
    assert "ansible_port=830" in content
    assert "ansible_private_key_file=/opt/nerdush/keys/id_rsa" in content
    assert "ansible_user=nerdush-netconf" in content


# Regression case: openshift production worker uses core with sudo.
def test_openshift_production_worker_uses_core_with_sudo():
    node = {
        "id": "host:worker3-prod",
        "type": "host",
        "name": "worker3-prod",
        "sources": ["checkmk_livestatus"],
        "attributes": {
            "address": "192.0.2.3",
            "probes": {"checkmk_agent": {"available": True, "agent_os": "linux"}},
        },
    }
    content = render_inventory({"generation": "test", "nodes": [node]}, {}, set())
    assert "worker3-prod" in content
    assert "ansible_user=core" in content
    assert "ansible_become=true" in content
    assert "ansible_become_method=sudo" in content
    assert "ansible_become_user=root" in content


# Regression case: probe targets exclude unverified scans and include permitted baseline.
def test_probe_targets_exclude_unverified_scans_and_include_permitted_baseline():
    graph = {
        "nodes": [
            {
                "type": "host",
                "name": "windows-node",
                "sources": ["checkmk_livestatus"],
                "attributes": {"address": "192.0.2.30"},
            },
            {
                "type": "host",
                "name": "switch",
                "sources": ["nmap"],
                "attributes": {"address": "192.0.2.31"},
            },
            {
                "type": "host",
                "name": "logical",
                "sources": ["checkmk_livestatus"],
                "attributes": {"address": "0.0.0.0"},
            },
            {
                "type": "host",
                "name": "baseline-only",
                "sources": ["ansible_inventory"],
                "attributes": {"address": "192.0.2.32"},
            },
        ]
    }
    assert probe_targets_from_graph(graph) == {
        "windows-node": "192.0.2.30",
        "baseline-only": "192.0.2.32",
    }


# Regression case: checkmk agent parser keeps metadata not raw output.
def test_checkmk_agent_parser_keeps_metadata_not_raw_output():
    parsed = parse_checkmk_agent_output(
        b"<<<check_mk>>>\nVersion: 2.3.0\nAgentOS: linux\n<<<df>>>\n/dev/sda1\n",
        65_536,
    )
    assert parsed["available"] is True
    assert parsed["agent_os"] == "linux"
    assert parsed["sections"] == ["check_mk", "df"]
    assert "output" not in parsed


# Regression case: checkmk agent probe uses native asyncio tcp.
def test_checkmk_agent_probe_uses_native_asyncio_tcp():
    # Set up the test scenario for scenario.
    async def scenario():
        import asyncio

        # Set up the test scenario for handler.
        async def handler(_reader, writer):
            writer.write(b"<<<check_mk>>>\nAgentOS: linux\n<<<df>>>\n")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            return await _probe_checkmk_agent(
                "127.0.0.1",
                port=port,
                timeout_seconds=1,
                max_bytes=65_536,
            )
        finally:
            server.close()
            await server.wait_closed()

    import asyncio

    result = asyncio.run(scenario())
    assert result["available"] is True
    assert result["agent_os"] == "linux"
    assert result["tcp_response"] is True


# Regression case: graph attaches snmp and checkmk probe results.
def test_graph_attaches_snmp_and_checkmk_probe_results():
    graph = build_canonical_graph(
        checkmk=_checkmk(),
        service_probes={
            "node3": {
                "address": "192.0.2.3",
                "snmp": {"available": True, "sys_description": "Linux node3"},
                "checkmk_agent": {
                    "available": True,
                    "agent_os": "linux",
                    "sections": ["check_mk"],
                },
            }
        },
    )
    node = next(item for item in graph["nodes"] if item["id"] == "host:node3")
    assert node["attributes"]["probes"]["snmp"]["available"] is True
    assert node["attributes"]["probes"]["checkmk_agent"]["agent_os"] == "linux"
    assert "service_probes" in node["sources"]


# Regression case: netconf tcp probe creates inventory endpoint.
def test_netconf_tcp_probe_creates_inventory_endpoint():
    checkmk = {
        "hosts": [
            {
                "name": "junos-310",
                "address": "192.0.2.249",
                "groups": ["Network_Devices"],
                "labels": {"cmk/device_type": "switch"},
            }
        ],
        "services": [],
    }
    graph = build_canonical_graph(
        checkmk=checkmk,
        service_probes={
            "junos-310": {
                "address": "192.0.2.249",
                "snmp": {
                    "available": True,
                    "sys_description": "Juniper Networks JUNOS",
                    "sys_object_id": "1.3.6.1.4.1.2636.1",
                },
                "netconf": {"available": True, "port": 830},
            }
        },
    )
    content = render_inventory(
        graph,
        {},
        set(),
        juniper_netconf_enabled=True,
        juniper_netconf_user="nerdush-netconf",
        juniper_netconf_port=830,
        juniper_netconf_private_key_file="/opt/nerdush/keys/id_rsa",
    )
    assert "junos-310" in content
    assert "ansible_host=192.0.2.249" in content
    assert "ansible_connection" not in content
    assert "ansible_network_os" not in content


# Regression case: inventory write validates then atomically replaces.
def test_inventory_write_validates_then_atomically_replaces(tmp_path: Path):
    target = tmp_path / "opt" / "nerdush" / "ansible-hosts"
    temporary = target.with_name(".ansible-hosts.new")
    completed = type("Completed", (), {"returncode": 0, "stderr": ""})()
    with (
        patch("nerdush.discovery.inventory.RUNTIME_INVENTORY_PATH", target),
        patch("nerdush.discovery.inventory.subprocess.run", return_value=completed),
    ):
        written = write_validated_inventory(
            "[production]\nnode3 ansible_host=192.0.2.3\n",
            output_path=target,
            lock_path=tmp_path / "lock",
        )
    assert written == target
    assert target.read_text(encoding="utf-8").startswith("[production]")
    assert target.stat().st_mode & 0o777 == 0o600
    assert temporary.exists() is False


# Regression case: ansible facts default gather subset is broad.
def test_ansible_facts_default_gather_subset_is_broad(tmp_path: Path) -> None:
    inventory = tmp_path / "ansible-hosts"
    inventory.write_text("[linux]\nnode3 ansible_host=192.0.2.3\n", encoding="utf-8")
    captured = {}

    # Provide a test double for run.
    def fake_run(**kwargs):
        captured["playbook_content"] = json.loads(
            (Path(kwargs["project_dir"]) / kwargs["playbook"]).read_text(
                encoding="utf-8"
            )
        )
        kwargs["event_handler"]({"event": "runner_on_ok", "event_data": {}})
        return SimpleNamespace(status="successful", rc=0)

    fake_module = SimpleNamespace(run=fake_run)
    with (
        patch.dict(sys.modules, {"ansible_runner": fake_module}),
        patch(
            "nerdush.discovery.service.collect_inventory_juniper_facts",
            return_value=({}, []),
        ),
    ):
        # No ansible_gather_subset argument at all -- the function must fall
        # back to the broad default rather than requiring every caller to
        # know the literal.
        _collect_ansible_facts(str(inventory), 60, 10)

    task = captured["playbook_content"][0]["tasks"][0]
    assert task["ansible.builtin.setup"]["gather_subset"] == [
        "all",
        "!facter",
        "!ohai",
    ]


# Regression case: ansible facts gather subset comes from the caller not a literal.
def test_ansible_facts_gather_subset_comes_from_the_caller_not_a_literal(
    tmp_path: Path,
) -> None:
    inventory = tmp_path / "ansible-hosts"
    inventory.write_text("[linux]\nnode3 ansible_host=192.0.2.3\n", encoding="utf-8")
    captured = {}

    # Provide a test double for run.
    def fake_run(**kwargs):
        captured["playbook_content"] = json.loads(
            (Path(kwargs["project_dir"]) / kwargs["playbook"]).read_text(
                encoding="utf-8"
            )
        )
        kwargs["event_handler"]({"event": "runner_on_ok", "event_data": {}})
        return SimpleNamespace(status="successful", rc=0)

    fake_module = SimpleNamespace(run=fake_run)
    with (
        patch.dict(sys.modules, {"ansible_runner": fake_module}),
        patch(
            "nerdush.discovery.service.collect_inventory_juniper_facts",
            return_value=({}, []),
        ),
    ):
        _collect_ansible_facts(
            str(inventory),
            60,
            10,
            ansible_gather_subset=["min", "network"],
        )

    task = captured["playbook_content"][0]["tasks"][0]
    assert task["ansible.builtin.setup"]["gather_subset"] == ["min", "network"]


# Regression case: ansible facts use config and vault password fallback.
def test_ansible_facts_use_config_and_vault_password_fallback(tmp_path: Path):
    inventory = tmp_path / "ansible-hosts"
    inventory.write_text("[linux]\nnode3 ansible_host=192.0.2.3\n", encoding="utf-8")
    ansible_config = tmp_path / "ansible.cfg"
    vault_vars = tmp_path / "secrets.yml"
    vault_password = tmp_path / "vault_pass.txt"
    ansible_config.write_text("[defaults]\nremote_user=root\n", encoding="utf-8")
    vault_vars.write_text("encrypted-placeholder\n", encoding="utf-8")
    vault_password.write_text("password-placeholder\n", encoding="utf-8")
    captured = {}

    # Provide a test double for run.
    def fake_run(**kwargs):
        captured.update(kwargs)
        captured["playbook_content"] = json.loads(
            (Path(kwargs["project_dir"]) / kwargs["playbook"]).read_text(
                encoding="utf-8"
            )
        )
        kwargs["event_handler"](
            {
                "event": "runner_on_ok",
                "event_data": {
                    "host": "node3",
                    "res": {"ansible_facts": {"ansible_hostname": "node3"}},
                },
            }
        )
        return SimpleNamespace(status="successful", rc=0)

    fake_module = SimpleNamespace(run=fake_run)
    with (
        patch.dict(sys.modules, {"ansible_runner": fake_module}),
        patch(
            "nerdush.discovery.service.collect_inventory_juniper_facts",
            return_value=(
                {"junos-310": {"ansible_net_hostname": "junos-310"}},
                [],
            ),
        ) as junos_collect,
    ):
        facts, status = _collect_ansible_facts(
            str(inventory),
            60,
            10,
            str(ansible_config),
            str(vault_vars),
            str(vault_password),
            "ssh_askpass",
            "-o PubkeyAcceptedAlgorithms=+ssh-rsa",
            "ssh",
            "-o PubkeyAcceptedAlgorithms=+ssh-rsa",
            30,
        )

    assert captured["envvars"]["ANSIBLE_CONFIG"] == str(ansible_config)
    assert captured["envvars"]["ANSIBLE_VAULT_PASSWORD_FILE"] == str(vault_password)
    assert captured["envvars"]["ANSIBLE_SSH_PASSWORD_MECHANISM"] == "ssh_askpass"
    assert "--ssh-common-args" in captured["cmdline"]
    assert "PubkeyAcceptedAlgorithms=+ssh-rsa" in captured["cmdline"]
    assert captured["playbook_content"][0]["vars_files"] == [str(vault_vars)]
    assert captured["playbook_content"][0]["hosts"] == "linux:freebsd:&managed:!pfsense"
    assert len(captured["playbook_content"]) == 1
    assert "module" not in captured
    assert captured["playbook"] == "nerdush_facts.yml"
    assert facts["node3"]["ansible_hostname"] == "node3"
    assert facts["junos-310"]["ansible_net_hostname"] == "junos-310"
    assert status["vault_password_fallback"] is True
    assert status["ssh_password_mechanism"] == "ssh_askpass"
    assert status["ssh_common_args"] == "-o PubkeyAcceptedAlgorithms=+ssh-rsa"
    assert status["fixed_modules"] == ["ansible.builtin.setup"]
    assert "openssh-netconf:get-system-information" in status["fixed_collectors"]
    assert status["backend"] == "hybrid"
    assert status["linux_backend"] == "ansible-runner"
    assert status["junos_backend"] == "openssh-netconf"
    assert status["junos_hosts_targeted"] == 1
    assert status["junos_hosts_ok"] == 1
    junos_collect.assert_called_once_with(
        str(inventory),
        ssh_binary="ssh",
        ssh_common_args="-o PubkeyAcceptedAlgorithms=+ssh-rsa",
        timeout_seconds=30,
        forks=4,
    )


class _MemoryRedis:
    # Initialize _MemoryRedis from the supplied settings and collaborators.
    def __init__(self):
        self.values: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.expirations: dict[str, int | None] = {}

    # Set the requested value.
    async def set(self, key, value, **kwargs):
        self.values[str(key)] = str(value)
        self.expirations[str(key)] = kwargs.get("ex")
        return True

    # Retrieve the requested value.
    async def get(self, key):
        return self.values.get(str(key))

    # Delete the requested value.
    async def delete(self, *keys):
        removed = 0
        for key in keys:
            selected = str(key)
            if selected in self.values:
                removed += 1
                self.values.pop(selected)
            self.lists.pop(selected, None)
            self.expirations.pop(selected, None)
        return removed

    # Set up the test scenario for lrange.
    async def lrange(self, key, start, end):
        values = self.lists.get(str(key), [])
        return values[start:] if end == -1 else values[start : end + 1]

    # Set up the test scenario for ttl.
    async def ttl(self, key):
        selected = str(key)
        if selected not in self.values:
            return -2
        return self.expirations.get(selected) or -1

    # Set up the test scenario for expire.
    async def expire(self, key, seconds):
        selected = str(key)
        if selected not in self.values:
            return False
        self.expirations[selected] = int(seconds)
        return True

    # Scan iter.
    async def scan_iter(self, match):
        import fnmatch

        for key in tuple(self.values):
            if fnmatch.fnmatch(key, match):
                yield key


# Regression case: repository resolves patterns to one authoritative target set.
def test_repository_resolves_patterns_to_one_authoritative_target_set():
    from nerdush.config import TopologySettings
    from nerdush.topology.repository import TopologyRepository

    # Set up the test scenario for scenario.
    async def scenario():
        redis = _MemoryRedis()
        repository = TopologyRepository(redis, TopologySettings())
        generation = "target-set-1"
        redis.values[repository._key("current")] = generation
        graph = {
            "nodes": [
                {
                    "id": "host:anatma-vm",
                    "type": "host",
                    "name": "anatma-vm",
                    "sources": ["checkmk_livestatus", "ansible_inventory"],
                    "aliases": ["anatma"],
                    "attributes": {
                        "address": "192.0.2.10",
                        "ansible_inventory_name": "anatma-vm",
                        "identity": {"status": "verified"},
                        "facts": {"system": "Linux"},
                        "checkmk_groups": ["development"],
                    },
                },
                {
                    "id": "host:gpu-dm2",
                    "type": "host",
                    "name": "gpu-dm2",
                    "sources": ["checkmk_livestatus", "ansible_inventory"],
                    "attributes": {
                        "address": "192.0.2.20",
                        "ansible_inventory_name": "gpu-dm2",
                        "identity": {"status": "declared"},
                        "facts": {"system": "Linux"},
                        "checkmk_groups": ["development"],
                    },
                },
                {
                    "id": "host:node3",
                    "type": "host",
                    "name": "node3",
                    "sources": ["checkmk_livestatus"],
                    "attributes": {
                        "identity": {"status": "verified"},
                        "facts": {"system": "Linux"},
                        "checkmk_groups": ["production"],
                    },
                },
                {
                    "id": "host:ghost-vm",
                    "type": "host",
                    "name": "ghost-vm",
                    "sources": ["nmap"],
                    "attributes": {"unaccounted": True},
                },
            ],
            "edges": [],
        }
        redis.values[repository._key("generation", generation, "graph")] = json.dumps(
            graph
        )
        return await repository.resolve_target_set(
            name_patterns="*-vm*,*-dm*",
            selector="group:development;platform:linux",
        )

    import asyncio

    result = asyncio.run(scenario())
    assert result["status"] == "verified"
    assert result["target_count"] == 2
    assert [item["canonical_name"] for item in result["targets"]] == [
        "anatma-vm",
        "gpu-dm2",
    ]
    assert result["targets"][0]["locators"] == {
        "checkmk_host": "anatma-vm",
        "inventory_host": "anatma-vm",
        "address": "192.0.2.10",
    }


# Regression case: cleanup unretained generations deletes complete orphaned namespaces.
def test_cleanup_unretained_generations_deletes_complete_orphaned_namespaces():
    from nerdush.config import TopologySettings
    from nerdush.topology.repository import TopologyRepository

    # Set up the test scenario for scenario.
    async def scenario():
        redis = _MemoryRedis()
        prefix = "nerdush:topology:v1"
        redis.values[f"{prefix}:current"] = "current-gen"
        redis.lists[f"{prefix}:generations"] = ["current-gen", "previous-gen"]
        for generation in ("current-gen", "previous-gen", "stale-gen"):
            redis.values[f"{prefix}:generation:{generation}:graph"] = "{}"
            redis.values[f"{prefix}:generation:{generation}:node:host:test"] = "{}"
            redis.values[f"{prefix}:generation:{generation}:adj:host:test:runs_on"] = (
                "edge:test|service:test|out"
            )
        repository = TopologyRepository(redis, TopologySettings())
        removed = await repository.cleanup_unretained_generations()
        return redis, removed

    import asyncio

    redis, removed = asyncio.run(scenario())
    assert removed == ["stale-gen"]
    assert not any(":generation:stale-gen:" in key for key in redis.values)
    assert any(":generation:current-gen:" in key for key in redis.values)
    assert any(":generation:previous-gen:" in key for key in redis.values)


# Regression case: source observations use short independent ttl.
def test_source_observations_use_short_independent_ttl():
    from nerdush.config import TopologySettings
    from nerdush.topology.repository import TopologyRepository

    # Set up the test scenario for scenario.
    async def scenario():
        redis = _MemoryRedis()
        repository = TopologyRepository(
            redis,
            TopologySettings(
                generation_ttl_seconds=2_592_000,
                observation_ttl_seconds=259_200,
            ),
        )
        await repository.save_observation("run-1", "nmap", {"networks": []})
        return redis

    import asyncio

    redis = asyncio.run(scenario())
    key = "nerdush:topology:v1:observation:run-1:nmap"
    assert redis.expirations[key] == 259_200


# Regression case: repository exposes complete hardware by host and coverage index.
def test_repository_exposes_complete_hardware_by_host_and_coverage_index():
    from nerdush.config import TopologySettings
    from nerdush.topology.repository import TopologyRepository

    # Set up the test scenario for scenario.
    async def scenario():
        redis = _MemoryRedis()
        repository = TopologyRepository(redis, TopologySettings())
        generation = "gen-1"
        graph = {
            "generation": generation,
            "nodes": [
                {
                    "id": "host:node1",
                    "type": "host",
                    "name": "node1",
                    "aliases": ["node1.example.test"],
                },
                {
                    "id": "interface:eth0",
                    "type": "interface",
                    "name": "eth0",
                    "attributes": {"mac": "00:11:22:33:44:55"},
                },
                {
                    "id": "host:switch1",
                    "type": "host",
                    "name": "switch1",
                    "aliases": [],
                },
            ],
            "edges": [
                {
                    "id": "edge:owner",
                    "relation": "part_of",
                    "from": "interface:eth0",
                    "to": "host:node1",
                },
                {
                    "id": "edge:link",
                    "relation": "connected_to",
                    "from": "interface:eth0",
                    "to": "host:switch1",
                    "directed": False,
                    "causal": False,
                },
            ],
        }
        redis.values[repository._key("current")] = generation
        redis.values[repository._key("generation", generation, "graph")] = json.dumps(
            graph
        )
        document = {
            "schema": "hardware-inventory/v1",
            "generation": generation,
            "observed_at": "2026-08-28T00:00:00+00:00",
            "source": "ansible_setup",
            "host": {"id": "host:node1", "name": "node1", "address": "192.0.2.1"},
            "summary": {"fact_count": 2},
            "facts": {
                "ansible_product_name": "PowerEdge R740",
                "ansible_devices": {"sda": {"serial": "DISK-1"}},
                "ansible_interfaces": ["eth0"],
                "ansible_eth0": {"macaddress": "00:11:22:33:44:55"},
            },
        }
        await repository.save_hardware_inventory(generation, {"host:node1": document})
        # The current pointer describes the machine, not one snapshot, so it
        # must outlive the generation: a host silent for weeks keeps its
        # description instead of vanishing from every card.
        assert (
            redis.expirations[repository._key("hardware", "current", "host:node1")]
            == 15_552_000
        )
        assert (
            redis.expirations[
                repository._key("generation", generation, "hardware", "host:node1")
            ]
            == 1_209_600
        )
        assert (
            redis.expirations[repository._key("hardware", "current", "index")]
            == 1_209_600
        )
        all_facts = await repository.get_hardware_inventory(
            "node1.example.test", section="all"
        )
        coverage = await repository.list_hardware_inventory()
        selected = await repository.query_hardware_inventory(
            hosts="node1", paths="ansible_devices.*.serial"
        )
        searched = await repository.search_infrastructure_inventory("0011.2233.4455")
        network = await repository.get_network_inventory(
            hosts="node1", include_dependencies=True, view="details"
        )
        all_network = await repository.get_network_inventory()
        topology_only = await repository.search_infrastructure_inventory(
            "switch1",
            host="switch1",
            include_hardware=False,
        )
        return (
            all_facts,
            coverage,
            selected,
            searched,
            network,
            all_network,
            topology_only,
        )

    import asyncio

    (
        all_facts,
        coverage,
        selected,
        searched,
        network,
        all_network,
        topology_only,
    ) = asyncio.run(scenario())
    assert all_facts["facts"]["ansible_devices"]["sda"]["serial"] == "DISK-1"
    assert coverage["count"] == 1
    assert coverage["hosts"][0]["name"] == "node1"
    assert selected["results"][0]["values"] == {"ansible_devices.sda.serial": "DISK-1"}
    assert any(
        item.get("path") == "ansible_eth0.macaddress" for item in searched["results"]
    )
    assert network["hosts"][0]["facts"]["ansible_eth0"]["macaddress"] == (
        "00:11:22:33:44:55"
    )
    assert network["relationships"][0]["relation"] == "connected_to"
    assert all_network["available_hosts"] == 2
    assert all_network["view"] == "summary"
    assert all_network["coverage"]["complete"] is True
    assert any(item["canonical_host"] == "switch1" for item in all_network["hosts"])
    assert topology_only["selection_errors"] == []
    assert topology_only["results"][0]["asset"]["name"] == "switch1"


# Regression case: legacy observation ttl is capped on publish cleanup.
def test_legacy_observation_ttl_is_capped_on_publish_cleanup():
    from nerdush.config import TopologySettings
    from nerdush.topology.repository import TopologyRepository

    # Set up the test scenario for scenario.
    async def scenario():
        redis = _MemoryRedis()
        key = "nerdush:topology:v1:observation:old-run:nmap"
        redis.values[key] = "{}"
        redis.expirations[key] = 2_592_000
        repository = TopologyRepository(
            redis, TopologySettings(observation_ttl_seconds=259_200)
        )
        updated = await repository.enforce_observation_ttl()
        return redis, key, updated

    import asyncio

    redis, key, updated = asyncio.run(scenario())
    assert updated == 1
    assert redis.expirations[key] == 259_200


# Regression case: cleanup incomplete runs removes observations only for abandoned runs.
def test_cleanup_incomplete_runs_removes_observations_only_for_abandoned_runs():
    from nerdush.config import TopologySettings
    from nerdush.topology.repository import TopologyRepository

    # Set up the test scenario for scenario.
    async def scenario():
        redis = _MemoryRedis()
        repository = TopologyRepository(redis, TopologySettings())
        await repository.save_run("abandoned", {"state": "running"})
        await repository.save_observation("abandoned", "nmap", {"networks": []})
        await repository.save_run("completed", {"state": "completed"})
        await repository.save_observation("completed", "nmap", {"networks": []})
        removed = await repository.cleanup_incomplete_runs()
        return redis, removed

    import asyncio

    redis, removed = asyncio.run(scenario())
    assert removed == ["abandoned"]
    assert "nerdush:topology:v1:run:abandoned" not in redis.values
    assert "nerdush:topology:v1:observation:abandoned:nmap" not in redis.values
    assert "nerdush:topology:v1:run:completed" in redis.values
    assert "nerdush:topology:v1:observation:completed:nmap" in redis.values


# Regression case: repository host identity catalog groups aliases and all ipv4s.
def test_repository_host_identity_catalog_groups_aliases_and_all_ipv4s():
    from nerdush.config import TopologySettings
    from nerdush.topology.repository import TopologyRepository

    # Set up the test scenario for scenario.
    async def scenario():
        redis = _MemoryRedis()
        repository = TopologyRepository(redis, TopologySettings())
        generation = "gen-host-catalog"
        graph = {
            "generation": generation,
            "nodes": [
                {
                    "id": "host:node1",
                    "type": "host",
                    "name": "node1",
                    "aliases": ["ceph-node1", "node1.evogene.secure"],
                    "attributes": {"address": "192.168.22.165"},
                },
                {
                    "id": "interface:node1:eth0",
                    "type": "interface",
                    "name": "eth0",
                    "attributes": {
                        "ipv4": "192.168.22.165",
                        "addresses": [
                            {"address": "10.10.10.1"},
                            {"address": "127.0.0.1"},
                        ],
                    },
                },
            ],
            "edges": [
                {
                    "id": "edge:node1:eth0",
                    "relation": "part_of",
                    "from": "interface:node1:eth0",
                    "to": "host:node1",
                }
            ],
        }
        redis.values[repository._key("current")] = generation
        redis.values[repository._key("generation", generation, "graph")] = json.dumps(
            graph
        )
        return await repository.host_identity_catalog()

    import asyncio

    catalog = asyncio.run(scenario())

    assert catalog == [
        {
            "name": "node1",
            "aliases": ["ceph-node1", "node1.evogene.secure"],
            "ips": ["10.10.10.1", "192.168.22.165"],
        }
    ]


# Regression case: network selector projects hardware fields and reports missing values.
def test_network_selector_projects_hardware_fields_and_reports_missing_values():
    import asyncio

    from nerdush.config import TopologySettings
    from nerdush.topology.repository import TopologyRepository

    # Set up the test scenario for scenario.
    async def scenario():
        redis = _MemoryRedis()
        repository = TopologyRepository(redis, TopologySettings())
        generation = "selection-1"
        redis.values[repository._key("current")] = generation
        graph = {
            "nodes": [
                {"id": "network:NET52", "type": "network", "name": "NET52",
                 "attributes": {"network_id": "NET52"}},
                {"id": "host:node1", "type": "host", "name": "node1",
                 "attributes": {"facts": {"system": "Linux", "memory_mb": 32768,
                                          "hardware_inventory_available": True,
                                          "hardware": {"product_name": "PowerEdge", "system_vendor": "Dell"}},
                                "checkmk_groups": ["storage"]}},
                {"id": "host:node2", "type": "host", "name": "node2",
                 "attributes": {"facts": {"system": "Linux"}}},
                {"id": "service:haproxy", "type": "service", "name": "HAProxy frontend"},
            ],
            "edges": [
                {"relation": "member_of_network", "from": "host:node1", "to": "network:NET52"},
                {"relation": "runs_on", "from": "service:haproxy", "to": "host:node1"},
            ],
        }
        redis.values[repository._key("generation", generation, "graph")] = json.dumps(graph)
        projected = await repository.get_network_inventory(
            selector="network:NET52;group:storage;platform:linux",
            fields="model,memory_mb",
        )
        missing = await repository.get_network_inventory(
            hosts="node2", fields="model,memory_mb",
        )
        searched = await repository.search_infrastructure_inventory(
            "HAProxy", include_hardware=False,
        )
        return projected, missing, searched

    projected, missing, searched = asyncio.run(scenario())
    assert projected["available_hosts"] == 1
    assert projected["hosts"][0]["model"] == "PowerEdge"
    assert projected["hosts"][0]["memory_mb"] == 32768
    assert projected["coverage"]["requested_fields_complete"] is True
    assert missing["hosts"][0]["field_status"]["memory_mb"] == "unavailable"
    assert missing["coverage"]["requested_fields_complete"] is False
    assert any(
        item["provider_hosts"] == ["node1"]
        for item in searched["results"]
        if item.get("asset", {}).get("type") == "service"
    )
