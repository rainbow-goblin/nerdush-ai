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

from .model import Fragment

PLACEHOLDER = {
    "1234567890", "01234567890123456789AB", "0123456789", "To be filled by O.E.M.",
    "Default string", "None", "NA", "", "Unknown", "System Serial Number", "Not specified",
}
_MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
_IFNAME = re.compile(r"^[A-Za-z][\w./+-]*$")
_VIRTUAL = re.compile(
    r"^(lo\d*$|enc0|pflog0|pfsync0|ovpns\d|docker|veth|cali|lxc|br-|virbr|vnet|tap|tun"
    r"|fwbr|fwpr|fwln|cilium|vxlan|tunl|nflog|nfqueue|usbus|pfe_|dsc$|gre$|ipip$|lsi$"
    r"|mtun$|pimd$|pime$|pip\d*$|vtep|jsrv|bme|irb$|vme$|vlan$|me\d$|em\d$"
    r"|loopback_|tunnel_|ppp_|ethernet_|isatap|teredo)"
)
_STATUS = {1: "up", 2: "down", 5: "unknown"}


def clean(value: Any) -> str:
    return re.sub(r"[\x00-\x1f]+", "", value).strip() if isinstance(value, str) else ""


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
def asset_of(inventory: Any, ports: dict[str, Any]) -> tuple[str, str] | None:
    """Return (anchor, asset) or None when nothing identifies the machine.

    A name is never an anchor: it changes without the machine changing, and a
    key derived from it would move the moment the host is renamed.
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
    macs = sorted(port["mac"] for port in ports.values() if port.get("mac"))
    if macs:
        return "base_mac", _digest(f"base_mac={macs[0]}")
    return None


def _digest(material: str) -> str:
    return "asset:sha256:" + hashlib.sha256(material.encode()).hexdigest()


# Produce the physical ports of a host from the Check_MK inventory.
def host_ports(inventory: Any, observed_at: str, asset: str = "") -> Fragment:
    ports: dict[str, dict[str, Any]] = {}
    rejected = 0
    for row in irows(inventory, "networking/interfaces"):
        name = clean(row.get("name"))
        synthetic = False
        if not name:
            if not row.get("index"):
                rejected += 1
                continue
            name, synthetic = f"if{row['index']}", True
        if _VIRTUAL.match(name) or "." in name or re.fullmatch(r"ae\d+", name):
            continue
        if not _IFNAME.match(name):
            rejected += 1
            continue
        mac = clean(row.get("phys_address")).lower()
        if not _MAC.match(mac) or mac == "00:00:00:00:00:00":
            rejected += 1
            continue
        port: dict[str, Any] = {"mac": mac}
        description = clean(row.get("description"))
        if synthetic and description:
            port["snmp_description"] = description
        elif description and description != name and " " in description:
            port["model"] = description
        if isinstance(row.get("index"), int):
            port["snmp_index"] = row["index"]
        if isinstance(row.get("speed"), (int, float)) and not isinstance(row["speed"], bool):
            port["speed_mbps"] = int(row["speed"] // 1_000_000)
        for column, key in (("admin_status", "admin_status"), ("oper_status", "oper_status")):
            if row.get(column) in _STATUS:
                port[key] = _STATUS[row[column]]
        ports[name] = port
    state = ("partial" if rejected else "ok") if ports else "failed"
    return Fragment(
        asset=asset, path="hardware.ports", state=state, function="host_ports",
        observed_at=observed_at, value=ports, rejected=rejected,
        reason=(f"{rejected} invalid interface rows" if rejected else "") if ports
        else "no usable interface rows in the Check_MK inventory",
    )


# Produce the LLDP neighbours a host reports, mapped onto its port names.
def host_lldp(inventory: Any, ports: dict[str, Any], observed_at: str, asset: str = "") -> Fragment:
    if inode(inventory, "networking/lldp_cache/neighbors") is None:
        return Fragment(asset=asset, path="hardware.ports.*.lldp_neighbor", state="failed",
                        function="host_lldp", observed_at=observed_at,
                        reason="LLDP inventory subtree is absent")
    by_index = {str(port["snmp_index"]): name for name, port in ports.items() if "snmp_index" in port}
    for row in irows(inventory, "networking/interfaces"):
        name, index = clean(row.get("name")), row.get("index")
        if name and index is not None and name.split(".")[0] in ports:
            by_index.setdefault(str(index), name.split(".")[0])
    neighbours: dict[str, dict[str, Any]] = {}
    rejected = 0
    ambiguous: set[str] = set()
    for row in irows(inventory, "networking/lldp_cache/neighbors"):
        local = clean(row.get("local_port"))
        key = local if local in ports else by_index.get(local)
        if not key:
            rejected += 1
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
            else:
                neighbours[key] = neighbour
        else:
            rejected += 1
    return Fragment(
        asset=asset, path="hardware.ports.*.lldp_neighbor",
        state="partial" if rejected else "ok", function="host_lldp",
        observed_at=observed_at, value=neighbours, rejected=rejected,
        reason=f"{rejected} unresolved or ambiguous LLDP rows" if rejected else "",
    )
