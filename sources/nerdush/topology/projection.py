from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .card import build_host_passport, passport_model_interfaces

HOST_SUMMARY_SCHEMA_VERSION = 3


# Produce mapping for versioned topology queries.
def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


# Produce items for versioned topology queries.
def _items(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


# Produce present for versioned topology queries.
def _present(value: Any) -> Any:
    return None if value in (None, "", [], {}) else value


# Produce platform for versioned topology queries.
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
    evidence = (
        f"{system} {distribution} {label_family} {agent_os} {description}".lower()
    )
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


# Produce capabilities for versioned topology queries.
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


def compact_host_node(node: Mapping[str, Any]) -> dict[str, Any]:
    """Return a stable LLM-facing host summary without mutating canonical data."""

    attributes = _mapping(node.get("attributes"))
    facts = _mapping(attributes.get("facts"))
    inventory_counts = _mapping(attributes.get("inventory_counts"))
    platform = _platform(node)
    warnings = _items(facts.get("collector_warnings"))
    conflicts = _mapping(facts.get("_conflicts"))
    evidence = _items(node.get("evidence"))
    passport = build_host_passport(
        node,
        facts=facts if facts.get("hardware_inventory_available") else None,
    )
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
            "asset_id": attributes.get("asset_id") or node.get("id"),
            "status": _mapping(attributes.get("identity")).get("status")
            or "unknown",
            "address": _present(
                attributes.get("address") or attributes.get("ansible_host")
            ),
            "fqdn": _present(facts.get("fqdn")),
            "model": _present(facts.get("model")),
            "serial_number": _present(facts.get("serial_number")),
            "fingerprint": _mapping(attributes.get("identity"))
            .get("fingerprint", {})
            .get("value"),
        },
        "platform": platform,
        "management": {
            "criticality": attributes.get("criticality") or "unknown",
            "monitoring_status": _mapping(attributes.get("monitoring")).get(
                "status"
            )
            or "unknown",
            "monitored": _mapping(attributes.get("monitoring")).get("status")
            == "active",
            "access_status": _mapping(attributes.get("access")).get("status")
            or "unknown",
            "inventory_status": _mapping(attributes.get("inventory")).get("status")
            or "partial",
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
        "data_access": passport_model_interfaces(passport),
    }


# Compact node.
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


def compact_diff(
    value: Mapping[str, Any], *, offset: int = 0, limit: int = 100
) -> dict[str, Any]:
    """Project and paginate a generation diff with explicit category counts."""

    bounded_offset = max(0, int(offset))
    bounded_limit = max(1, min(int(limit), 500))
    result = {
        key: item
        for key, item in value.items()
        if key not in {"nodes_added", "nodes_removed", "edges_added", "edges_removed"}
    }
    result["view"] = "compact"
    counts: dict[str, int] = {}
    for key in ("nodes_added", "nodes_removed"):
        rows = _items(value.get(key))
        counts[key] = len(rows)
        result[key] = [
            compact_node(node)
            for node in rows[bounded_offset : bounded_offset + bounded_limit]
        ]
    for key in ("edges_added", "edges_removed"):
        rows = _items(value.get(key))
        counts[key] = len(rows)
        result[key] = rows[bounded_offset : bounded_offset + bounded_limit]
    total = max(counts.values(), default=0)
    next_offset = (
        bounded_offset + bounded_limit
        if bounded_offset + bounded_limit < total
        else None
    )
    result["counts"] = counts
    result["pagination"] = {
        "offset": bounded_offset,
        "limit": bounded_limit,
        "next_offset": next_offset,
        "complete": next_offset is None,
    }
    return result
