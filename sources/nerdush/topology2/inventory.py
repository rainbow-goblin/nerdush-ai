"""Project allow-listed Check_MK inventory fields into graph branches.

These collectors consume an already fetched tree. They do not contact hosts,
read Redis, parse monitoring prose, or borrow the first-generation graph.
Missing evidence stays missing; one bad row does not erase valid siblings.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import Any

from .collectors import ipairs, irows
from .normalization import clean, normalize
from .schema import Declaration


@dataclass(frozen=True, slots=True)
class Collection:
    """One projected branch and the gaps encountered while projecting it."""

    value: Any = None
    rejected: int = 0
    reason: str = ""
    invalid: bool = False

    @property
    def state(self) -> str:
        if self.value is None:
            return "failed" if self.invalid or self.rejected else "absent"
        return "partial" if self.reason or self.rejected else "ok"


def _integer(value: Any) -> bool:
    """Accept nonnegative inventory integers, excluding booleans."""

    return type(value) is int and value >= 0


def _project(tree: Any, subtree: str, kind: str, profile: str, declaration: Declaration | None) -> Collection:
    """Delegate source field names and transformations to the shared normalizer."""

    result = normalize(ipairs(tree, subtree), kind, declaration, source=profile)
    if declaration is None:
        from .merge import default_declaration
        declaration = default_declaration()
    violations = declaration.check_record(kind, result.value) if result.value else []
    issues = [*result.issues, *(f"{v.path}: {v.reason}" for v in violations)]
    if result.value:
        missing = [name for name in declaration.kinds[kind].get("complete_fields", [])
                   if name not in result.value]
        if missing:
            issues.append(f"{kind}: fields absent: {', '.join(missing)}")
    return Collection(None if violations else result.value or None,
                      reason="; ".join(issues) or ("" if result.value else f"no {kind} inventory"),
                      invalid=bool(violations or set(result.issues) - set(result.excluded)))


def server(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "") -> Collection:
    """Assemble independently normalized system and BIOS observations."""

    result = _project(tree, subtree, "Server", "checkmk.server", declaration)
    value = dict(result.value or {})
    bios = _project(tree, "software/bios", "Bios", "checkmk.bios", declaration)
    if bios.value:
        value["bios"] = bios.value
    reasons = [reason for reason in (result.reason, bios.reason) if reason]
    return Collection(value or None, reason="; ".join(reasons) or ("" if value else "no system inventory"),
                      invalid=result.invalid or bios.invalid)


def chassis(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "") -> Collection:
    """Project explicit chassis identity without inferring a vendor from prose."""

    return _project(tree, subtree, "Chassis", "checkmk.chassis", declaration)


def os(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "") -> Collection:
    """Project the declared OS attributes."""

    return _project(tree, subtree, "Os", "checkmk.os", declaration)


def cpu(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "") -> Collection:
    """Project CPU attributes with exact count conversion in the schema profile."""

    return _project(tree, subtree, "Cpu", "checkmk.cpu", declaration)


def memory(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "") -> Collection:
    """Collect usable RAM and populated DIMMs; sum installed RAM only without gaps."""

    pairs = ipairs(tree, subtree)
    normalized = normalize(pairs, "Memory", declaration, source="checkmk.memory")
    value: dict[str, Any] = normalized.value
    corrections = {clean(row.get("error_correction")) for row in irows(tree, subtree + "/arrays")}
    corrections.discard("")
    if len(corrections) == 1:
        value["error_correction"] = corrections.pop()
    rows = irows(tree, subtree + "/arrays/devices")
    modules: dict[str, Any] = {}
    rejected = int(bool(normalized.issues))
    for row in rows:
        if not isinstance(row, dict):
            rejected += 1
            continue
        size = row.get("size")
        if size == 0:  # an explicitly empty slot is not a missing DIMM
            continue
        result = normalize(row, "MemoryModule", declaration, source="checkmk.dimm")
        slot, module = clean(result.key), result.value
        if (not slot or slot in modules or result.issues
                or not set(module) >= {"size_bytes", "type", "form_factor"}):
            rejected += 1
            continue
        modules[slot] = module
    if modules:
        value["modules"] = modules
        if not rejected:
            value["installed_bytes"] = sum(item["size_bytes"] for item in modules.values())
    return Collection(value or None, rejected,
                      f"{rejected} invalid DIMM rows" if rejected else
                      ("" if value else "no memory inventory"))


def disks(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "") -> Collection:
    """Use device names from fsnode, preserving explicit size/model/serial values."""

    value: dict[str, Any] = {}
    rejected = 0
    rows = irows(tree, subtree)
    for row in rows:
        result = normalize(row, "Disk", declaration, source="checkmk.disk")
        name, disk = result.key, result.value
        fsnode = clean(row.get("fsnode")) if isinstance(row, dict) else ""
        if not name or name in value or result.issues:
            rejected += 1
            continue
        # The sysfs namespace identifies the NVMe bus; a product-name guess
        # would not establish HDD/SSD technology for the remaining devices.
        if "/nvme/" in fsnode:
            disk.update(type="nvme", bus="nvme")
        if disk:
            value[name] = disk
        else:
            rejected += 1
    return Collection(value if rows else None, rejected,
                      f"{rejected} invalid disk rows" if rejected else
                      ("" if rows else "disk inventory is absent"))


def network(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "") -> Collection:
    """Collect interface addresses and routes from explicit IPv4 inventory rows."""

    interfaces: dict[str, dict[str, Any]] = {}
    routes: list[dict[str, Any]] = []
    rejected = 0
    unsupported_ipv6 = 0
    diagnostics: list[str] = []
    interface_rows = irows(tree, subtree + "/interfaces")
    address_rows = irows(tree, subtree + "/addresses")
    route_rows = irows(tree, subtree + "/routes")
    for row in interface_rows:
        result = normalize(row, "Interface", declaration, source="checkmk.interface", platform=platform)
        name = result.key
        if not name or name in interfaces:
            rejected += 1
            continue
        interfaces[name] = result.value
        # A loopback legitimately has no hardware MAC.
        issues = [issue for issue in result.issues
                  if not (result.value.get("kind") == "virtual" and ".mac:" in issue
                          and row.get("phys_address") == "00:00:00:00:00:00")]
        diagnostics.extend(issues)
        rejected += bool(issues)
    for row in address_rows:
        if row.get("type") != "ipv4":
            if row.get("type") == "ipv6":
                unsupported_ipv6 += 1
            continue  # IPv6 is outside the present declared schema.
        name, address, prefix = clean(row.get("device")), row.get("address"), row.get("prefixlength")
        try:
            ip = ipaddress.IPv4Address(address)
            if not name or not _integer(prefix) or prefix > 32 or ip.is_unspecified:
                raise ValueError("invalid address or interface")
        except (ValueError, TypeError):
            rejected += 1
            continue
        interfaces.setdefault(name, {"addresses": {}})["addresses"][str(ip)] = {
            "prefix": prefix, "dns_names": [],
        }
    for row in route_rows:
        target, interface = row.get("target"), clean(row.get("device"))
        try:
            if ipaddress.ip_network(target, strict=False).version == 6:
                unsupported_ipv6 += 1
                continue
            destination = str(ipaddress.IPv4Network(target, strict=False))
            if not interface:
                raise ValueError("route has no interface")
            route = {"destination": destination, "interface": interface,
                     "type": "default" if destination == "0.0.0.0/0" else
                     ("connected" if row.get("type") == "local" else "static")}
            if row.get("gateway"):
                route["gateway"] = str(ipaddress.IPv4Address(row["gateway"]))
        except (ValueError, TypeError):
            rejected += 1
            continue
        routes.append(route)
    value: dict[str, Any] = {}
    if interfaces:
        value["interfaces"] = interfaces
    if routes:
        value["routes"] = routes
    gaps = []
    if rejected:
        gaps.append(f"{rejected} invalid network rows")
        gaps.extend(dict.fromkeys(diagnostics))
    if unsupported_ipv6:
        gaps.append(f"{unsupported_ipv6} IPv6 rows outside the current schema")
    if not value:
        gaps.append("address and route inventory is absent")
    return Collection(value or None, rejected, "; ".join(gaps))


# This registry is the executable side of queries.yml's extract names. The
# catalogue chooses which branches run; unknown names fail visibly in build().
EXTRACTORS = {"server": server, "chassis": chassis, "os": os,
              "cpu": cpu, "memory": memory, "disks": disks, "network": network}
