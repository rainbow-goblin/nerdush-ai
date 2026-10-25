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
from .normalization import clean, normalize_mac
from .observations import interface_observations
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
             declaration: Declaration | None = None, system: dict | None = None,
             chassis: dict | None = None) -> tuple[str, str] | None:
    """Return (anchor, asset) or None when nothing identifies the machine.

    A name is never an anchor: it changes without the machine changing, and a
    key derived from it would move the moment the host is renamed. UUID and
    serial keep priority; the MAC fallback uses the first physical observation,
    with a platform-specific preference for Junos management interfaces.
    """

    canonical = system is not None
    system = system if canonical else ipairs(inventory, "hardware/system")
    uuid = system.get("product_uuid" if canonical else "uuid")
    if usable(uuid):
        try:
            parsed = UUID(uuid.strip())
            if parsed.int not in {0, (1 << 128) - 1}:
                return "product_uuid", _digest(f"uuid={parsed}")
        except ValueError:
            pass
    chassis = chassis if chassis is not None else ipairs(inventory, "hardware/chassis")
    for serial in (system.get("serial"), chassis.get("serial")):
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
    for index, row, name, port, issues in interface_observations(
        irows(inventory, "networking/interfaces"), "Port", declaration, platform,
    ):
        if not isinstance(row, dict):
            rejected += 1
            diagnostics.extend(issues)
            trace("collectors", "networking/interfaces", index, name, "row_shape", "; ".join(issues), row)
            continue
        if port.get("kind") != "physical":
            trace("collectors", "networking/interfaces", index, name, "nonphysical_interface",
                  f"kind={port.get('kind')}; retained by network.interfaces", row, outcome="excluded")
            continue
        diagnostics.extend(issues)
        ports[name] = port
        trace("collectors", "networking/interfaces", index, name, "port_fields",
              "; ".join(issues) or "physical port retained", row,
              outcome="partial" if issues else "accepted")
    state = ("partial" if rejected or diagnostics else "ok") if ports else ("failed" if rejected else "absent")
    return Fragment(
        asset=asset, path="hardware.ports", state=state, function="host_ports",
        observed_at=observed_at, value=ports, rejected=rejected,
        reason=((f"{rejected} rejected interface rows; " if rejected else "") + '; '.join(dict.fromkeys(diagnostics)) if rejected or diagnostics
                else "" if ports else "no usable interface rows in the Check_MK inventory"),
    )


# Produce all LLDP neighbours and retain unresolved local-port observations.
def host_lldp(inventory: Any, ports: dict[str, Any], observed_at: str, asset: str = "",
              *, declaration: Declaration | None = None, platform: str = "",
              interfaces: dict[str, Any] | None = None,
              rows: list[dict[str, Any]] | None = None) -> Fragment:
    """Resolve names, indexes and unique MACs without choosing ambiguous matches.

    Logical Junos unit indexes may identify their physical parent. MAC matches
    prefer a unique physical port, because logical units often share that MAC.
    Unresolved observations keep their full neighbor record in the network
    branch; multiple remote neighbors never invalidate a local interface.
    """

    if rows is None and inode(inventory, "networking/lldp_cache/neighbors") is None:
        return Fragment(asset=asset, path="network", state="absent",
                        function="host_lldp", observed_at=observed_at,
                        reason="LLDP inventory subtree is absent")
    interfaces = {name: dict(value) for name, value in (interfaces or {
        key: value for _, row, key, value, _ in interface_observations(
            irows(inventory, "networking/interfaces"), "Interface", declaration, platform,
        ) if isinstance(row, dict)
    }).items()}
    # A refresh replaces this owner's neighbor observations instead of
    # appending to a prior read or mutating the caller's lists.
    for interface in interfaces.values():
        interface.pop("lldp_neighbors", None)
    by_name: dict[str, set[str]] = {}
    by_index: dict[str, set[str]] = {}
    by_mac: dict[str, set[str]] = {}
    for key, interface in interfaces.items():
        by_name.setdefault(interface.get("name", key), set()).add(key)
        index = interface.get("snmp_index")
        if index is not None:
            target = key
            base = interface.get("name", key).split(".")[0]
            if platform == "junos" and base in ports:
                target = base
            by_index.setdefault(str(index), set()).add(target)
        mac = normalize_mac(interface.get("mac"))
        if mac:
            by_mac.setdefault(mac, set()).add(key)
    unresolved = []
    diagnostics: list[str] = []
    rejected = 0
    for index, row in enumerate(rows if rows is not None else irows(inventory, "networking/lldp_cache/neighbors")):
        if not isinstance(row, dict):
            rejected += 1
            diagnostics.append(f"LLDP[row={index}]: expected a record")
            trace("collectors", "networking/lldp_cache/neighbors", index, None,
                  "row_shape", diagnostics[-1], row)
            continue
        local = clean(row.get("local_port"))
        subtype = row.get("local_port_id_subtype")
        local_id = clean(row.get("local_port_id"))
        # A typed LLDP local ID has its own namespace. In particular the
        # LLDP-MIB local-port number is never an IF-MIB ifIndex.
        if subtype is not None:
            local = local_id or local
            matches = (by_name.get(local, set()) or ({local} if local in interfaces else set())) if subtype == 5 else set()
        else:
            matches = by_name.get(local, set()) or ({local} if local in interfaces else by_index.get(local, set()))
        if not matches and subtype in (None, 3) and (mac := normalize_mac(local)):
            matches = by_mac.get(mac, set())
            physical = matches & ports.keys()
            if len(physical) == 1:
                matches = physical
        if row.get("source_context"):
            matches = {key for key in matches if interfaces[key].get("source_context") == row["source_context"]}
        neighbour: dict[str, Any] = {"source_row": index}
        for field in ("source_context", "local_parent", "system_description", "reported_chassis_subtype", "reported_port_subtype"):
            if isinstance(row.get(field), str) and row[field].strip() not in {"", "-"}:
                neighbour[field] = row[field].strip()
        if local_id:
            neighbour["local_port_id"] = local_id
        for field in ("local_port_id_subtype", "local_port_number"):
            raw = row.get(field)
            if type(raw) is int and raw >= 0:
                neighbour[field] = raw
            elif isinstance(raw, str) and raw.isdecimal():
                neighbour[field] = int(raw)
        label = clean(row.get("neighbor_port_label")) or clean(row.get("port_description"))
        if label:
            neighbour["port_label"] = label
        system = clean(row.get("neighbor_name"))
        if system:
            neighbour["reported_system"] = system
            if not _MAC.fullmatch(system.lower()):
                neighbour["system"] = system.split(".")[0]
        remote = clean(row.get("neighbor_port"))
        if remote:
            neighbour["port"] = remote
        chassis = clean(row.get("neighbor_id"))
        if chassis:
            neighbour["reported_chassis_id"] = chassis
            if (canonical := normalize_mac(chassis)):
                neighbour["chassis_id"] = canonical
        reported_address = clean(row.get("neighbor_address"))
        if reported_address:
            neighbour["reported_management_address"] = reported_address
            addresses = []
            for item in reported_address.split(","):
                try:
                    address = ipaddress.ip_address(item.strip())
                    addresses.append({"family": f"ipv{address.version}", "value": str(address)})
                except ValueError:
                    mac = normalize_mac(item.strip())
                    if mac:
                        addresses.append({"family": "mac", "value": mac})
                    else:
                        neighbour.setdefault("issues", []).append(
                            f"management address is not a valid IPv4, IPv6 or MAC value: {item.strip()!r}")
            if addresses:
                neighbour["management_addresses"] = addresses
                ipv4 = [address["value"] for address in addresses if address["family"] == "ipv4"]
                if ipv4:
                    neighbour["management_address"] = ipv4[0]
        if not neighbour.keys() & {"system", "reported_system", "reported_chassis_id", "port"}:
            rejected += 1
            diagnostics.append(f"LLDP[row={index}]: no remote identity or port observation")
            trace("collectors", "networking/lldp_cache/neighbors", index, local,
                  "lldp_identity_absent", diagnostics[-1], row)
            continue
        if len(matches) == 1:
            key = next(iter(matches))
            interfaces[key].setdefault("lldp_neighbors", []).append(neighbour)
            trace("collectors", "networking/lldp_cache/neighbors", index, key,
                  "lldp_accepted", "neighbor observation retained", row, outcome="accepted")
        else:
            observation = {"neighbor": neighbour, "source_row": index, "matches": sorted(matches)}
            if local:
                observation["local_port"] = local
            unresolved.append(observation)
            reason = f"LLDP[row={index}]: local interface is {'ambiguous' if matches else 'unresolved'}; observation retained"
            diagnostics.append(reason)
            trace("collectors", "networking/lldp_cache/neighbors", index, local,
                  "lldp_local_port_unresolved", reason, row, outcome="partial")
        diagnostics.extend(neighbour.get("issues", []))
    return Fragment(
        asset=asset, path="network", state="partial" if diagnostics or rejected else "ok",
        function="host_lldp", observed_at=observed_at,
        value={"interfaces": interfaces, "lldp_unresolved": unresolved}, rejected=rejected,
        reason="; ".join(dict.fromkeys(diagnostics)),
    )
