from __future__ import annotations

from collections.abc import Mapping
from typing import Any

HOST_SUMMARY_SCHEMA_VERSION = 2


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _items(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def _present(value: Any) -> Any:
    return None if value in (None, "", [], {}) else value


def _platform(node: Mapping[str, Any]) -> dict[str, Any]:
    attributes = _mapping(node.get("attributes"))
    facts = _mapping(attributes.get("facts"))
    labels = _mapping(attributes.get("checkmk_labels"))
    probes = _mapping(attributes.get("probes"))
    agent = _mapping(probes.get("checkmk_agent"))
    snmp = _mapping(probes.get("snmp"))

    system = str(facts.get("system") or "").strip()
    distribution = str(facts.get("distribution") or "").strip()
    label_family = str(
        labels.get("cmk/os_type")
        or labels.get("cmk/os_family")
        or labels.get("cmk/os_platform")
        or ""
    ).strip()
    agent_os = str(agent.get("agent_os") or "").strip()
    description = str(snmp.get("sys_description") or "").strip()
    evidence = " ".join(
        (system, distribution, label_family, agent_os, description)
    ).lower()
    if "pfsense" in evidence:
        family, kind = "pfsense", "network_security_device"
    elif "junos" in evidence or system.lower().startswith("junos-"):
        family, kind = "junos", "network_device"
    elif "windows" in evidence:
        family, kind = "windows", "windows_host"
    elif "freebsd" in evidence:
        family, kind = "freebsd", "unix_host"
    elif "linux" in evidence or distribution:
        family, kind = "linux", "unix_host"
    else:
        family, kind = "unknown", "host"

    os_name = (
        labels.get("cmk/os_name")
        or distribution
        or ("Junos" if family == "junos" else None)
    )
    os_version = labels.get("cmk/os_version") or facts.get("distribution_version")
    return {
        "family": family,
        "kind": kind,
        "system": _present(system),
        "os_name": _present(os_name),
        "os_version": _present(os_version),
        "architecture": _present(facts.get("architecture")),
        "kernel": _present(facts.get("kernel")),
    }


def _capabilities(node: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    probes = _mapping(_mapping(node.get("attributes")).get("probes"))
    result: dict[str, dict[str, Any]] = {}
    for name in ("snmp", "checkmk_agent", "netconf"):
        probe = _mapping(probes.get(name))
        result[name] = {
            "available": bool(probe.get("available")),
            "port": _present(probe.get("port")),
        }
    return result


def _detail_tools(node: Mapping[str, Any], family: str) -> dict[str, Any]:
    host = str(node.get("name") or node.get("id") or "")
    facts = _mapping(_mapping(node.get("attributes")).get("facts"))
    common: dict[str, Any] = {
        "topology": {
            "status": "available",
            "tool": "get_topology_subgraph",
            "arguments": {"asset": host, "depth": 1},
        }
    }
    if facts.get("hardware_inventory_available"):
        common["discovery_hardware"] = {
            "status": "available",
            "tool": "get_hardware_inventory",
            "arguments": {"host": host, "section": "summary"},
            "sections": [
                "summary",
                "identity",
                "cpu",
                "memory",
                "storage",
                "network",
                "os",
                "virtualization",
                "all",
            ],
        }
    if "checkmk_livestatus" in _items(node.get("sources")):
        common["monitoring"] = {
            "status": "available",
            "tool": "get_host_context",
            "arguments": {"host": host},
        }
    if family == "pfsense":
        common.update(
            {
                "configuration": {
                    "status": "available",
                    "tool": "get_pfsense_config",
                    "arguments": {"host": host, "section": "summary"},
                    "sections": [
                        "system",
                        "interfaces",
                        "gateways",
                        "static_routes",
                        "virtual_ips",
                        "high_availability",
                        "dns",
                        "ntp",
                        "haproxy",
                        "firewall",
                        "nat",
                        "aliases",
                        "packages",
                        "certificates",
                        "dependencies",
                    ],
                }
            }
        )
    elif family == "junos":
        common.update(
            {
                "system": {
                    "status": "available",
                    "tool": "get_junos_system",
                    "arguments": {"host": host},
                },
                "hardware": {
                    "status": "available",
                    "tool": "get_junos_chassis",
                    "arguments": {"host": host},
                },
                "interfaces": {
                    "status": "available",
                    "tool": "get_junos_interfaces",
                    "arguments": {"host": host},
                },
                "diagnostics": {
                    "status": "available",
                    "tool": "get_junos_diagnostics",
                    "arguments": {"host": host, "diagnostic": "environment"},
                },
            }
        )
    elif family == "linux":
        common.update(
            {
                "system": {
                    "status": "available",
                    "tool": "get_linux_system",
                    "arguments": {"host": host},
                },
                "hardware": {
                    "status": "available",
                    "tool": "get_linux_hardware",
                    "arguments": {"host": host},
                },
                "interfaces": {
                    "status": "available",
                    "tool": "get_linux_interfaces",
                    "arguments": {"host": host},
                },
                "storage": {
                    "status": "available",
                    "tool": "get_linux_storage",
                    "arguments": {"host": host},
                },
                "logs": {
                    "status": "available",
                    "tool": "search_linux_log_anomalies",
                    "arguments": {"host": host, "since_minutes": 360},
                },
                "diagnostics": {
                    "status": "available",
                    "tool": "get_linux_diagnostics",
                    "arguments": {"host": host, "diagnostic": "pressure"},
                    "diagnostics": [
                        "cpu",
                        "memory",
                        "pressure",
                        "cgroups",
                        "network_stack",
                        "sockets",
                        "firewall",
                        "conntrack",
                        "services",
                        "timers",
                        "virtualization",
                        "lldp",
                        "checkmk_agent",
                    ],
                },
                "path_probe": {
                    "status": "available",
                    "tool": "run_network_probe",
                    "arguments": {
                        "source": "monitoring",
                        "target": host,
                        "probe": "ping",
                    },
                },
            }
        )
    else:
        common["platform_details"] = {
            "status": "planned",
            "tool": "get_host_details",
            "arguments": {"host": host, "section": "<section>"},
            "sections": [
                "system",
                "hardware",
                "interfaces",
                "storage",
                "services",
                "processes",
                "events",
            ],
        }
    return common


def compact_host_node(node: Mapping[str, Any]) -> dict[str, Any]:
    """Return a stable LLM-facing host summary without mutating canonical data."""

    attributes = _mapping(node.get("attributes"))
    facts = _mapping(attributes.get("facts"))
    inventory_counts = _mapping(attributes.get("inventory_counts"))
    platform = _platform(node)
    warnings = _items(facts.get("collector_warnings"))
    conflicts = _mapping(facts.get("_conflicts"))
    evidence = _items(node.get("evidence"))
    observed = [
        str(item.get("observed_at"))
        for item in evidence
        if isinstance(item, Mapping) and item.get("observed_at")
    ]

    return {
        "schema": f"host-summary/v{HOST_SUMMARY_SCHEMA_VERSION}",
        "id": node.get("id"),
        "type": "host",
        "name": node.get("name"),
        "aliases": _items(node.get("aliases")),
        "identity": {
            "address": _present(
                attributes.get("address") or attributes.get("ansible_host")
            ),
            "fqdn": _present(facts.get("fqdn")),
            "model": _present(facts.get("model")),
            "serial_number": _present(facts.get("serial_number")),
        },
        "platform": platform,
        "management": {
            "criticality": attributes.get("criticality") or "unknown",
            "monitored": "checkmk_livestatus" in _items(node.get("sources")),
            "unaccounted": bool(attributes.get("unaccounted")),
            "groups": _items(attributes.get("checkmk_groups")),
        },
        "capacity": {
            "processor_vcpus": _present(facts.get("processor_vcpus")),
            "memory_mb": _present(facts.get("memory_mb")),
            "virtualization_role": _present(facts.get("virtualization_role")),
            "virtualization_type": _present(facts.get("virtualization_type")),
        },
        "hardware": _mapping(facts.get("hardware")),
        "inventory_counts": {
            "interfaces": int(
                inventory_counts.get("interfaces")
                or len(_items(facts.get("interfaces")))
            ),
            "chassis_components": int(
                inventory_counts.get("chassis_components")
                or len(_items(facts.get("chassis_inventory")))
            ),
            "lldp_neighbors": int(
                inventory_counts.get("lldp_neighbors")
                or len(_items(facts.get("lldp_neighbors")))
            ),
            "storage_devices": int(inventory_counts.get("storage_devices") or 0),
        },
        "capabilities": _capabilities(node),
        "collection": {
            "sources": _items(node.get("sources")),
            "facts_available": bool(facts),
            "collector_warnings": len(warnings),
            "conflicting_fields": len(conflicts),
            "observed_at": max(observed) if observed else None,
        },
        "detail_tools": _detail_tools(node, str(platform["family"])),
    }


def compact_node(node: Mapping[str, Any]) -> dict[str, Any]:
    if node.get("type") == "host":
        return compact_host_node(node)
    return dict(node)


def compact_graph(graph: Mapping[str, Any]) -> dict[str, Any]:
    """Project host nodes in a graph/subgraph while preserving edges and metadata."""

    result = dict(graph)
    result["view"] = "compact"
    result["nodes"] = [compact_node(node) for node in _items(graph.get("nodes"))]
    return result


def compact_diff(value: Mapping[str, Any]) -> dict[str, Any]:
    """Project host records in a generation diff without changing edge evidence."""

    result = dict(value)
    result["view"] = "compact"
    for key in ("nodes_added", "nodes_removed"):
        result[key] = [compact_node(node) for node in _items(value.get(key))]
    return result
