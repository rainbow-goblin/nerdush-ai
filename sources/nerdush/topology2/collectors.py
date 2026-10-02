"""Owner functions: each one fills exactly one branch and nothing else.

A function receives the raw material of its host and returns a fragment. It
never reaches for a source itself, so the inventory of one host is fetched once
per run. ``incomplete`` names what it tried and could not get, which is how a
partial result keeps the previous values instead of erasing them.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from typing import Any
from uuid import UUID

from .diagnostics import trace
from .identity import select_identity_port
from .model import Fragment
from .normalization import clean, normalize
from .schema import Declaration

PLACEHOLDER = {
    "1234567890", "01234567890123456789AB", "0123456789", "To be filled by O.E.M.",
    "Default string", "None", "NA", "", "Unknown", "System Serial Number", "Not specified",
}
_MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
def usable(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() not in {
        item.lower() for item in PLACEHOLDER
    }


def inode(tree: Any, path: str) -> Any:
    node = tree
    for part in path.split("/"):
        node = (node or {}).get("Nodes", {}).get(part)
        if node is None:
            return None
    return node


def ipairs(tree: Any, path: str) -> dict[str, Any]:
    node = inode(tree, path)
    return ((node or {}).get("Attributes") or {}).get("Pairs") or {}


def irows(tree: Any, path: str) -> list[dict[str, Any]]:
    node = inode(tree, path)
    return ((node or {}).get("Table") or {}).get("Rows") or []


# Produce the stable key of a host from hardware identity evidence only.
def asset_of(inventory: Any, ports: dict[str, Any], *, platform: str = "",
             declaration: Declaration | None = None) -> tuple[str, str] | None:
    """Return (anchor, asset) or None when nothing identifies the machine.

    A name is never an anchor: it changes without the machine changing, and a
    key derived from it would move the moment the host is renamed. UUID and
    serial keep priority; the MAC fallback uses the first physical observation,
    with a platform-specific preference for Junos management interfaces.
    """

    system = ipairs(inventory, "hardware/system")
    uuid = system.get("uuid")
    if usable(uuid):
        try:
            parsed = UUID(uuid.strip())
            if parsed.int not in {0, (1 << 128) - 1}:
                return "product_uuid", _digest(f"uuid={parsed}")
        except ValueError:
            pass
    for serial in (system.get("serial"), ipairs(inventory, "hardware/chassis").get("serial")):
        if usable(serial):
            return "serial", _digest(f"serial={serial.strip()}")
    selected = select_identity_port(ports, platform=platform, declaration=declaration)
    if selected is not None:
        return "base_mac", _digest(f"base_mac={selected.mac}")
    return None


def _digest(material: str) -> str:
    return "asset:sha256:" + hashlib.sha256(material.encode()).hexdigest()


# Produce the physical ports of a host from the Check_MK inventory.
def host_ports(
    inventory: Any, observed_at: str, asset: str = "", *,
    declaration: Declaration | None = None, platform: str = "",
) -> Fragment:
    """Select physical observations after the shared schema normalization."""

    ports: dict[str, dict[str, Any]] = {}
    rejected = 0
    diagnostics: list[str] = []
    for index, row in enumerate(irows(inventory, "networking/interfaces")):
        result = normalize(row, "Port", declaration, source="checkmk.interface", platform=platform)
        port, name = result.value, result.key
        if port.get("kind") != "physical":
            rejected += int(not port and bool(result.issues))
            trace("collectors", "networking/interfaces", index, name, "nonphysical_interface",
                  "; ".join(result.issues) or f"kind={port.get('kind')}; outside physical port collection",
                  row, outcome="rejected" if not port and result.issues else "excluded")
            continue
        diagnostics.extend(result.issues)
        if not name or name in ports or not port.get("mac"):
            rejected += 1
            conditions = []
            if not name:
                conditions.append("interface key is absent or invalid")
            if name in ports:
                conditions.append(f"duplicate interface key {name}")
            if not port.get("mac"):
                conditions.append("required physical-port MAC is absent or invalid")
            reason = f"Port[{name or f'row={index}'}]: {'; '.join(conditions)}"
            diagnostics.append(reason)
            trace("collectors", "networking/interfaces", index, name, "port_rejected",
                  "; ".join([reason, *result.issues]), row)
            continue
        rejected += bool(result.issues)
        ports[name] = port
        trace("collectors", "networking/interfaces", index, name, "port_fields",
              "; ".join(result.issues) or "physical port retained", row,
              outcome="partial" if result.issues else "accepted")
    state = ("partial" if rejected else "ok") if ports else ("failed" if rejected else "absent")
    return Fragment(
        asset=asset, path="hardware.ports", state=state, function="host_ports",
        observed_at=observed_at, value=ports, rejected=rejected,
        reason=(f"{rejected} invalid interface rows or fields; {'; '.join(dict.fromkeys(diagnostics))}" if rejected
                else "" if ports else "no usable interface rows in the Check_MK inventory"),
    )


# Produce the LLDP neighbours a host reports, mapped onto its port names.
def host_lldp(inventory: Any, ports: dict[str, Any], observed_at: str, asset: str = "",
              *, declaration: Declaration | None = None, platform: str = "") -> Fragment:
    if inode(inventory, "networking/lldp_cache/neighbors") is None:
        return Fragment(asset=asset, path="hardware.ports.*.lldp_neighbor", state="absent",
                        function="host_lldp", observed_at=observed_at,
                        reason="LLDP inventory subtree is absent")
    by_index = {str(port["snmp_index"]): name for name, port in ports.items() if "snmp_index" in port}
    for row in irows(inventory, "networking/interfaces"):
        result = normalize(row, "Interface", declaration, source="checkmk.interface", platform=platform)
        name, index = result.key, row.get("index")
        if name and index is not None and name.split(".")[0] in ports:
            by_index.setdefault(str(index), name.split(".")[0])
    neighbours: dict[str, dict[str, Any]] = {}
    rejected = 0
    ambiguous: set[str] = set()
    diagnostics: list[str] = []
    for index, row in enumerate(irows(inventory, "networking/lldp_cache/neighbors")):
        local = clean(row.get("local_port"))
        key = local if local in ports else by_index.get(local)
        if not key:
            rejected += 1
            reason = f"LLDP[row={index}]: local_port {local or 'absent'} cannot be mapped to a retained physical port"
            diagnostics.append(reason)
            trace("collectors", "networking/lldp_cache/neighbors", index, local,
                  "lldp_local_port_unresolved", reason, row)
            continue
        system = clean(row.get("neighbor_name"))
        neighbour: dict[str, Any] = {}
        if system and not _MAC.match(system.lower()):
            neighbour["system"] = system.split(".")[0]
        remote = clean(row.get("neighbor_port"))
        if remote and not _MAC.match(remote.lower()):
            neighbour["port"] = remote
        chassis = clean(row.get("neighbor_id")).lower()
        if _MAC.match(chassis):
            neighbour["chassis_id"] = chassis
        address = []
        for item in clean(row.get("neighbor_address")).split(","):
            try:
                address.append(str(ipaddress.IPv4Address(item.strip())))
            except ValueError:
                continue
        if address:
            neighbour["management_address"] = address[0]
        if neighbour.keys() & {"system", "chassis_id"}:
            if key in neighbours or key in ambiguous:
                neighbours.pop(key, None)
                ambiguous.add(key)
                rejected += 1
                reason = f"LLDP[row={index}, port={key}]: multiple neighbor observations exceed the current single-neighbor schema"
                diagnostics.append(reason)
                trace("collectors", "networking/lldp_cache/neighbors", index, key,
                      "lldp_multiple_neighbors", reason, row)
            else:
                neighbours[key] = neighbour
                trace("collectors", "networking/lldp_cache/neighbors", index, key,
                      "lldp_accepted", "neighbor observation retained", row, outcome="accepted")
        else:
            rejected += 1
            reason = f"LLDP[row={index}, port={key}]: neither system nor usable chassis_id was collected"
            diagnostics.append(reason)
            trace("collectors", "networking/lldp_cache/neighbors", index, key,
                  "lldp_identity_absent", reason, row)
    return Fragment(
        asset=asset, path="hardware.ports.*.lldp_neighbor",
        state="partial" if rejected else "ok", function="host_lldp",
        observed_at=observed_at, value=neighbours, rejected=rejected,
        reason=f"{rejected} unresolved or ambiguous LLDP rows; {'; '.join(diagnostics)}" if rejected else "",
    )
