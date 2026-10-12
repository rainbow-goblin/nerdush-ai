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
from .diagnostics import trace
from .normalization import clean, normalize
from .observations import distinct_keys, interface_observations
from .schema import Declaration


@dataclass(frozen=True, slots=True)
class Collection:
    """One projected branch and the gaps encountered while projecting it."""

    value: Any = None
    rejected: int = 0
    reason: str = ""
    invalid: bool = False
    missing_fields: tuple[str, ...] = ()

    @property
    def state(self) -> str:
        if self.value is None:
            return "failed" if self.invalid or self.rejected else "absent"
        return "partial" if self.reason or self.rejected else "ok"


def _integer(value: Any) -> bool:
    """Accept nonnegative inventory integers, excluding booleans."""

    return type(value) is int and value >= 0


def _project(tree: Any, subtree: str, kind: str, profile: str, declaration: Declaration | None,
             *, supplement: dict | None = None, supplement_issues: tuple[str, ...] = (), source_row=None) -> Collection:
    """Delegate source field names and transformations to the shared normalizer."""

    result = normalize(ipairs(tree, subtree) if source_row is None else source_row, kind, declaration, source=profile)
    if declaration is None:
        from .merge import default_declaration
        declaration = default_declaration()
    value = {**(supplement or {}), **result.value}
    violations = declaration.check_record(kind, value) if value else []
    issues = [*(issue for issue in result.issues if issue not in result.excluded),
              *supplement_issues,
              *(f"{v.path}: {v.reason}" for v in violations)]
    issues.extend(f"{kind}.{name}: structured inventory differs from parsed description"
                  for name in result.value if name in (supplement or {})
                  and result.value[name] != supplement[name])
    missing = []
    if value:
        missing = [name for name in declaration.kinds[kind].get("complete_fields", [])
                   if name not in value]
        if missing:
            issues.append(f"{kind}: fields absent: {', '.join(missing)}")
    trace("inventory", subtree, None, kind, "record_projection", "; ".join(issues),
          ipairs(tree, subtree), outcome="partial" if issues else "accepted")
    return Collection(None if violations else value or None,
                      reason="; ".join(issues) or ("" if value else f"no {kind} inventory"),
                      invalid=bool(violations or set(result.issues) - set(result.excluded)),
                      missing_fields=tuple(missing))


def server(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "") -> Collection:
    """Assemble independently normalized system and BIOS observations."""

    # SMBIOS packaging belongs to the system product even on platforms where
    # the network-appliance Chassis form is intentionally inapplicable.
    result = _project(tree, subtree, "Server", "checkmk.server", declaration,
                      source_row={**ipairs(tree, subtree), "_chassis": ipairs(tree, "hardware/chassis")})
    value = dict(result.value or {})
    bios = _project(tree, "software/bios", "Bios", "checkmk.bios", declaration)
    if bios.value:
        value["bios"] = bios.value
    reasons = [reason for reason in (result.reason, bios.reason) if reason]
    return Collection(value or None, reason="; ".join(reasons) or ("" if value else "no system inventory"),
                      invalid=result.invalid or bios.invalid)


def _description(tree: Any, path: str, description_spec: dict | None):
    """Read the caller's catalogue rules; standalone collectors use the shipped declaration."""
    from .descriptions import DescriptionProjection, project_description

    if description_spec is None:
        from .catalogue import default_catalogue
        description_spec = default_catalogue().document["paths"][path].get("description", {})
    return project_description(tree, description_spec) if description_spec else DescriptionProjection({})


def chassis(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "",
            *, description_spec: dict | None = None) -> Collection:
    """Use explicit fields first, then only the declared known manufacturer formats."""

    description = _description(tree, "hardware.chassis", description_spec)
    # Older Checkmk inventories attach enclosure identity to hardware/system;
    # SMBIOS chassis type and enclosure-specific identity live at hardware/chassis.
    # Prefer the native chassis observation and use the system only to fill gaps.
    fallback = normalize(ipairs(tree, subtree), "Chassis", declaration, source="checkmk.chassis")
    issues = [*description.issues, *(item for item in fallback.issues if item not in fallback.excluded)]
    issues.extend(f"Chassis.{name}: structured inventory differs from parsed description"
                  for name, value in fallback.value.items() if name in description.values and description.values[name] != value)
    supplement = {**description.values, **fallback.value}
    native = normalize(ipairs(tree, "hardware/chassis"), "Chassis", declaration, source="checkmk.chassis")
    issues.extend(f"Chassis.{name}: hardware/chassis differs from hardware/system; chassis value retained"
                  for name, value in native.value.items() if name in supplement and supplement[name] != value)
    # Remove disagreements from the supplement after reporting them; _project's
    # description-specific conflict wording does not apply to two structured nodes.
    supplement = {name: value for name, value in supplement.items() if name not in native.value}
    return _project(tree, "hardware/chassis", "Chassis", "checkmk.chassis", declaration,
                    supplement=supplement, supplement_issues=tuple(issues))


def os(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "",
       *, description_spec: dict | None = None) -> Collection:
    """Keep structured OS attributes authoritative and parse only declared text formats."""

    if declaration is None:
        from .merge import default_declaration
        declaration = default_declaration()
    # The same declared prefixes prevent OS text becoming a hardware model.
    prefixes = declaration.normalization["profiles"]["checkmk.server"]["fields"]["model"]["steps"][0]["prefixes"]
    description = clean(ipairs(tree, "hardware/system").get("product"))
    projected = _description(tree, "os", description_spec)
    value = dict(projected.values)
    if description and any(description.startswith(prefix) for prefix in prefixes):
        value["description"] = description
    return _project(tree, subtree, "Os", "checkmk.os", declaration,
                    supplement=value, supplement_issues=projected.issues)


def cpu(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "") -> Collection:
    """Project CPU attributes with exact count conversion in the schema profile."""

    return _project(tree, subtree, "Cpu", "checkmk.cpu", declaration)


def memory(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "") -> Collection:
    """Keep RAM and flash observations separately; total RAM only with complete sizes."""

    pairs = ipairs(tree, subtree)
    normalized = normalize(pairs, "Memory", declaration, source="checkmk.memory")
    value: dict[str, Any] = dict(normalized.value)
    corrections = {clean(row.get("error_correction")) for row in irows(tree, subtree + "/arrays")
                   if isinstance(row, dict)} - {""}
    if len(corrections) == 1:
        value["error_correction"] = corrections.pop()
    rows = irows(tree, subtree + "/arrays/devices")
    names = [clean(row.get("locator")) or (f"index{row['index']}" if type(row.get("index")) is int
             and row["index"] > 0 else f"row{index}") if isinstance(row, dict) else f"row{index}"
             for index, row in enumerate(rows)]
    keys = distinct_keys(names, rows)
    repeated = {name for name in names if names.count(name) > 1}
    modules: dict[str, Any] = {}
    flash_devices: dict[str, Any] = {}
    rejected = 0
    ram_complete = True
    diagnostics = list(normalized.issues)
    for index, (row, key) in enumerate(zip(rows, keys, strict=True)):
        if not isinstance(row, dict):
            rejected += 1
            ram_complete = False
            reason = f"MemoryDevice[row={index}]: expected record, got {type(row).__name__}"
            diagnostics.append(reason)
            trace("inventory", subtree + "/arrays/devices", index, key, "row_shape", reason, row)
            continue
        if type(row.get("size")) is int and row["size"] == 0:
            trace("inventory", subtree + "/arrays/devices", index, key,
                  "empty_slot", "size is explicitly zero", row, outcome="excluded")
            continue
        flash = clean(row.get("type")).casefold() == "flash"
        kind, profile = ("MemoryDevice", "checkmk.flash") if flash else ("MemoryModule", "checkmk.dimm")
        result = normalize(row, kind, declaration, source=profile)
        module = dict(result.value)
        problems = list(result.issues)
        if names[index] in repeated:
            problems.append("repeated locator or source index; observations retained separately")
            if not flash:
                ram_complete = False
        # Required observations may arrive from later collectors. Keep siblings
        # today, and distinguish absent attributes from rejected source rows.
        missing = sorted({"size_bytes", "type", "form_factor"} - module.keys())
        if missing:
            problems.append(f"fields absent: {', '.join(missing)}")
        if not flash and ("size_bytes" not in module or "type" not in module):
            ram_complete = False
        if not module:
            rejected += 1
            ram_complete = False
            diagnostics.append(f"{kind}[{key}]: no declared observations")
            trace("inventory", subtree + "/arrays/devices", index, key,
                  "memory_empty", diagnostics[-1], row)
            continue
        if problems:
            module["issues"] = problems
            diagnostics.append(f"{kind}[{key}]: {'; '.join(problems)}")
        (flash_devices if flash else modules)[key] = module
        trace("inventory", subtree + "/arrays/devices", index, key,
              "flash_retained" if flash else "dimm_accepted",
              "; ".join(problems) or "memory device retained", row,
              outcome="partial" if problems else "accepted")
    if modules:
        value["modules"] = modules
        if ram_complete:
            value["installed_bytes"] = sum(module["size_bytes"] for module in modules.values())
    if flash_devices:
        value["flash_devices"] = flash_devices
    return Collection(value or None, rejected, "; ".join(diagnostics) or ("" if value else "no memory inventory"))


def disks(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "") -> Collection:
    """Use device names from fsnode, preserving explicit size/model/serial values."""

    value: dict[str, Any] = {}
    rejected = 0
    diagnostics: list[str] = []
    rows = irows(tree, subtree)
    for index, row in enumerate(rows):
        result = normalize(row, "Disk", declaration, source="checkmk.disk")
        name, disk = result.key, result.value
        fsnode = clean(row.get("fsnode")) if isinstance(row, dict) else ""
        if not name or name in value or result.issues:
            rejected += 1
            conditions = list(result.issues)
            if not name:
                conditions.append("fsnode does not produce a device key")
            if name in value:
                conditions.append(f"duplicate device key {name}")
            reason = f"Disk[{name or f'row={index}'}]: {'; '.join(conditions)}"
            diagnostics.append(reason)
            trace("inventory", subtree, index, name, "disk_rejected", reason, row)
            continue
        # The sysfs namespace identifies the NVMe bus; a product-name guess
        # would not establish HDD/SSD technology for the remaining devices.
        if "/nvme/" in fsnode:
            disk.update(type="nvme", bus="nvme")
        if disk:
            value[name] = disk
            trace("inventory", subtree, index, name, "disk_accepted", "disk retained", row, outcome="accepted")
        else:
            rejected += 1
            reason = f"Disk[{name}]: no declared attributes were collected"
            diagnostics.append(reason)
            trace("inventory", subtree, index, name, "disk_empty", reason, row)
    return Collection(value if rows else None, rejected,
                      f"{rejected} invalid disk rows; {'; '.join(diagnostics)}" if rejected else
                      ("" if rows else "disk inventory is absent"))


def network(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "") -> Collection:
    """Retain interfaces, dual-stack addresses and explicit route observations."""

    interfaces: dict[str, dict[str, Any]] = {}
    routes: list[dict[str, Any]] = []
    rejected = 0
    diagnostics: list[str] = []
    for index, row, key, interface, issues in interface_observations(
        irows(tree, subtree + "/interfaces"), "Interface", declaration, platform,
    ):
        if not isinstance(row, dict):
            rejected += 1
            diagnostics.extend(issues)
            trace("inventory", subtree + "/interfaces", index, key, "row_shape", "; ".join(issues), row)
            continue
        interfaces[key] = interface
        diagnostics.extend(issues)
        trace("inventory", subtree + "/interfaces", index, key, "interface_fields",
              "; ".join(issues) or "interface retained", row, outcome="partial" if issues else "accepted")
    for index, row in enumerate(irows(tree, subtree + "/addresses")):
        name = clean(row.get("device")) if isinstance(row, dict) else ""
        condition = "address is not a valid IP value"
        try:
            if not isinstance(row, dict) or not isinstance(row.get("address"), str):
                raise TypeError(condition)
            ip = ipaddress.ip_address(row["address"])
            condition = "address family disagrees with source type"
            if row.get("type") not in {None, f"ipv{ip.version}"}:
                raise ValueError(condition)
            condition = "device is absent or invalid"
            if not name:
                raise ValueError(condition)
            prefix = row.get("prefixlength")
            condition = f"prefixlength must be an integer in 0..{ip.max_prefixlen}"
            if not _integer(prefix) or prefix > ip.max_prefixlen:
                raise ValueError(condition)
            condition = "address is unspecified"
            if ip.is_unspecified:
                raise ValueError(condition)
        except (ValueError, TypeError):
            rejected += 1
            reason = f"Address[row={index}, device={name or 'unknown'}]: {condition}"
            diagnostics.append(reason)
            trace("inventory", subtree + "/addresses", index, name, "address_invalid", reason, row)
            continue
        # Addresses with a duplicate interface label cannot safely choose one
        # indexed record. A name-only observation retains this evidence instead.
        matches = [key for key, item in interfaces.items() if item.get("name", key) == name]
        key = matches[0] if len(matches) == 1 else name
        interfaces.setdefault(key, {"name": name, "addresses": {}})["addresses"][str(ip)] = {
            "prefix": prefix, "dns_names": [],
        }
        trace("inventory", subtree + "/addresses", index, key,
              "address_accepted", "IP address retained", row, outcome="accepted")
    for index, row in enumerate(irows(tree, subtree + "/routes")):
        if not isinstance(row, dict):
            rejected += 1
            diagnostics.append(f"Route[row={index}]: expected a record")
            trace("inventory", subtree + "/routes", index, None, "row_shape", diagnostics[-1], row)
            continue
        target, interface = clean(row.get("target")), clean(row.get("device"))
        route: dict[str, Any] = {"interface": interface, "type": "unknown", "source_row": index}
        if target:
            route["reported_target"] = target
        if (reported_type := clean(row.get("type"))):
            route["reported_type"] = reported_type
        if (gateway := clean(row.get("gateway"))):
            route["reported_gateway"] = gateway
        issues = []
        if target in {"unreachable", "blackhole", "prohibit", "throw"}:
            route["type"] = target
        else:
            try:
                destination = ipaddress.ip_network(target, strict=False)
                route["destination"] = str(destination)
                route["type"] = "default" if destination.prefixlen == 0 else (
                    "connected" if row.get("type") == "local" else "static")
            except ValueError:
                issues.append("target is not a valid network; reported target retained")
        if row.get("gateway"):
            try:
                if not isinstance(row["gateway"], str):
                    raise TypeError
                canonical = ipaddress.ip_address(row["gateway"])
                if "destination" in route and canonical.version != ipaddress.ip_network(route["destination"]).version:
                    raise ValueError
                route["gateway"] = str(canonical)
            except (ValueError, TypeError):
                issues.append("gateway is not a valid IP value for the route; reported gateway retained")
        if not interface or not ("destination" in route or target):
            rejected += 1
            diagnostics.append(f"Route[row={index}]: device or target observation is absent")
            trace("inventory", subtree + "/routes", index, interface, "route_invalid", diagnostics[-1], row)
            continue
        if issues:
            route["issues"] = issues
            diagnostics.append(f"Route[row={index}, device={interface}]: {'; '.join(issues)}")
        routes.append(route)
        trace("inventory", subtree + "/routes", index, interface,
              "route_accepted", "; ".join(issues) or "route observation retained", row,
              outcome="partial" if issues else "accepted")
    value: dict[str, Any] = {}
    if interfaces:
        value["interfaces"] = interfaces
    if routes:
        value["routes"] = routes
    if not value:
        diagnostics.append("address and route inventory is absent")
    return Collection(value or None, rejected, "; ".join(dict.fromkeys(diagnostics)))


def gpus(tree: Any, subtree: str, declaration: Declaration | None = None, platform: str = "") -> Collection:
    """Normalize Checkmk hardware/video rows and retain actual source product text."""
    values, rejected, issues = {}, 0, []
    for row in irows(tree, subtree):
        result = normalize(row, "Gpu", declaration, source="checkmk.gpu")
        if not result.key or not result.value.get("pci_address"):
            rejected += 1
            issues.extend(result.issues)
            continue
        proposed = {**result.value, "inventory_reported": True}
        if result.key in values and values[result.key] != proposed:
            rejected += 1
            issues.append("conflicting GPU inventory for PCI address " + result.key)
            continue
        values[result.key] = proposed
        issues.extend(item for item in result.issues if item not in result.excluded)
    return Collection(values or None, rejected=rejected, reason="; ".join(issues))


# This registry is the executable side of queries.yml's extract names. The
# catalogue chooses which branches run; unknown names fail visibly in build().
EXTRACTORS = {"server": server, "chassis": chassis, "os": os,
              "cpu": cpu, "memory": memory, "gpus": gpus, "disks": disks, "network": network}
