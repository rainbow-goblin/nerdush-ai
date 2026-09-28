"""Deterministic joins for evidence whose keys must not be inferred by an LLM."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any


# Produce records for the agent's evidence workflow.
def _records(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if not isinstance(value, dict):
        return []
    if value.get("format") != "table-v1":
        return [value]
    columns = value.get("columns")
    rows = value.get("rows")
    if not isinstance(columns, list) or not isinstance(rows, list):
        return []
    return [
        dict(zip(columns, row))
        for row in rows
        if isinstance(row, list) and len(row) == len(columns)
    ]


# Produce physical interface for the agent's evidence workflow.
def _physical_interface(value: Any) -> str:
    name = str(value or "").strip().rstrip("*")
    return re.sub(r"\.\d+$", "", name)


# Sort key.
def _sort_key(name: str) -> tuple[Any, ...]:
    return tuple(
        int(part) if part.isdigit() else part
        for part in re.split(r"(\d+)", name)
    )


# Produce bundle name for the agent's evidence workflow.
def _bundle_name(value: Any) -> str:
    for record in _records(value):
        for address_family in _records(record.get("address-family")):
            bundle = address_family.get("ae-bundle-name")
            if bundle:
                return _physical_interface(bundle)
    return ""


# Produce latest payload for the agent's evidence workflow.
def _latest_payload(
    entries: Iterable[Any],
    *,
    name: str,
    host: str,
    predicate: Any = None,
) -> tuple[dict[str, Any], str] | None:
    for entry in reversed(tuple(entries)):
        if getattr(entry, "name", "") != name or getattr(entry, "status", "") != "ok":
            continue
        arguments = getattr(entry, "arguments", {})
        if not isinstance(arguments, Mapping):
            continue
        target = next(
            (
                str(arguments.get(key) or "")
                for key in ("host", "asset", "target", "device")
                if arguments.get(key)
            ),
            "",
        )
        if target and target != host:
            continue
        if predicate is not None and not predicate(arguments):
            continue
        try:
            payload = json.loads(getattr(entry, "payload", ""))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            return payload, str(getattr(entry, "evidence_id", ""))
    return None


def correlate_switch_ports(entries: Iterable[Any], *, host: str) -> dict[str, Any]:
    """Join Junos interface/VLAN evidence with SNMP LLDP evidence by exact keys."""

    available = tuple(entries)
    interfaces_source = _latest_payload(
        available, name="get_junos_interfaces", host=host
    )
    vlan_source = _latest_payload(
        available,
        name="get_junos_diagnostics",
        host=host,
        predicate=lambda arguments: str(arguments.get("selector") or "")
        == "get-vlan-information",
    )
    snmp_interfaces_source = _latest_payload(
        available, name="get_snmp_interfaces", host=host
    )
    neighbors_source = _latest_payload(
        available,
        name="get_snmp_standard",
        host=host,
        predicate=lambda arguments: str(arguments.get("operation") or "")
        == "neighbors",
    )
    if not all(
        (
            interfaces_source,
            vlan_source,
            snmp_interfaces_source,
            neighbors_source,
        )
    ):
        return {}

    interfaces_payload, interfaces_evidence = interfaces_source
    vlan_payload, vlan_evidence = vlan_source
    snmp_interfaces_payload, snmp_interfaces_evidence = snmp_interfaces_source
    neighbors_payload, neighbors_evidence = neighbors_source

    physical_status: dict[str, str] = {}
    bundle_by_port: dict[str, str] = {}
    physical = (
        interfaces_payload.get("data", {})
        .get("interface-information", {})
        .get("physical-interface")
    )
    for interface in _records(physical):
        port = _physical_interface(interface.get("name"))
        if not port:
            continue
        physical_status[port] = str(interface.get("oper-status") or "").casefold()
        bundle = _bundle_name(interface.get("logical-interface"))
        if bundle:
            bundle_by_port[port] = bundle

    vlans_by_port: dict[str, list[dict[str, str]]] = {}
    vlan_records = (
        vlan_payload.get("data", {}).get("vlan-information", {}).get("vlan")
    )
    for vlan in _records(vlan_records):
        tag = str(vlan.get("vlan-tag-string") or vlan.get("vlan-tag") or "")
        if not tag:
            continue
        descriptor = {"id": tag, "name": str(vlan.get("vlan-name") or "")}
        members = (
            vlan.get("vlan-detail", {})
            .get("vlan-member-list", {})
            .get("vlan-member")
        )
        for member in _records(members):
            port = _physical_interface(member.get("vlan-member-interface"))
            if port and descriptor not in vlans_by_port.setdefault(port, []):
                vlans_by_port[port].append(descriptor)

    ifindex_to_port: dict[str, str] = {}
    for interface in _records(snmp_interfaces_payload.get("interfaces")):
        index = interface.get("index")
        port = _physical_interface(interface.get("name"))
        if index is not None and port:
            ifindex_to_port[str(index)] = port

    neighbors_by_port: dict[str, list[dict[str, str]]] = {}
    for neighbor in _records(neighbors_payload.get("data")):
        local_index = str(neighbor.get("local_port_number") or "")
        port = ifindex_to_port.get(local_index, "")
        if not port:
            continue
        item = {
            "system": str(neighbor.get("remote_system") or ""),
            "chassis": str(neighbor.get("remote_chassis") or ""),
            "remote_port": str(neighbor.get("remote_port") or ""),
        }
        if item not in neighbors_by_port.setdefault(port, []):
            neighbors_by_port[port].append(item)

    rows: list[dict[str, Any]] = []
    for port in sorted(neighbors_by_port, key=_sort_key):
        if physical_status.get(port) != "up":
            continue
        vlan_port = bundle_by_port.get(port, port)
        vlans = sorted(
            vlans_by_port.get(vlan_port, []),
            key=lambda item: int(item["id"]) if item["id"].isdigit() else item["id"],
        )
        neighbors = neighbors_by_port[port]
        rows.append(
            {
                "port": port,
                "oper_status": "up",
                "vlans": vlans,
                "vlan_via_bundle": bundle_by_port.get(port, ""),
                "connected_hosts": list(
                    dict.fromkeys(
                        item["system"] for item in neighbors if item["system"]
                    )
                ),
                "unidentified_neighbor_count": sum(
                    1 for item in neighbors if not item["system"]
                ),
                "neighbors": neighbors,
            }
        )

    return {
        "schema": "switch-port-correlation/v1",
        "host": host,
        "scope": "operationally-up physical ports with at least one LLDP neighbor",
        "join": "LLDP local_port_number -> SNMP ifIndex -> interface name; exact Junos VLAN membership",
        "source_evidence_ids": {
            "interfaces": interfaces_evidence,
            "vlans": vlan_evidence,
            "snmp_interfaces": snmp_interfaces_evidence,
            "lldp_neighbors": neighbors_evidence,
        },
        "row_count": len(rows),
        "rows": rows,
    }
