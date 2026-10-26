"""Project acquired facts into existing graph types using YAML profiles.

This module assembles containers, addresses and source rows. Field selection,
unit conversions and record validation remain in the graph's shared schema.
No credentials or unselected raw payloads enter the resident graph.
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from typing import Any

from .normalization import normalize
from .observations import distinct_keys
from .schema import Declaration


@dataclass(slots=True)
class BranchObservation:
    """One normalized source branch, with its original observation time."""

    source: str
    path: str
    value: dict | list
    observed_at: str | None
    attempted_at: str
    complete: bool
    issues: list[str] = field(default_factory=list)
    state: str = "ok"
    origins: dict = field(default_factory=dict)
    coverage_only: bool = False


def get_path(value: Any, path: str, default=None):
    """Read declared paths without treating false or zero as absent."""
    for part in path.split(".") if path else ():
        if not isinstance(value, dict) or part not in value:
            return default
        value = value[part]
    return value


def put_path(value: dict, path: str, item: Any) -> None:
    """Assemble a canonical container using a schema-declared destination."""
    parts = path.split(".")
    for part in parts[:-1]:
        value = value.setdefault(part, {})
    value[parts[-1]] = item


def _addresses(row: dict, *, allow_unknown_prefix=False) -> tuple[dict, list[str]]:
    """Normalize actual IP/prefix evidence; never invent a missing netmask."""
    candidates = []
    for name in ("ipv4", "ipv4_secondaries", "ipv6", "addresses"):
        items = row.get(name, [])
        if isinstance(items, dict):
            candidates.append(items)
        elif isinstance(items, list):
            candidates.extend(items)
    result, issues = {}, []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        try:
            ip = ipaddress.ip_address(item["address"])
            prefix = item.get("prefix_length", item.get("prefix"))
            if isinstance(prefix, str) and prefix.isdecimal():
                prefix = int(prefix)
            if prefix is None and "netmask" in item:
                prefix = ipaddress.IPv4Network(f"0.0.0.0/{item['netmask']}").prefixlen
            if prefix is None and allow_unknown_prefix:
                continue
            if type(prefix) is not int:
                raise ValueError("missing integer prefix")
            ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
            result[str(ip)] = {"prefix": prefix, "dns_names": []}
        except (KeyError, ValueError, TypeError):
            issues.append("interface address has invalid or missing IP/prefix evidence")
    return result, issues


def _rows(payload: dict, spec: dict, source_spec: dict) -> list[tuple[str, dict]]:
    """Select source rows by the declared container shape and stable row key."""
    mode = spec.get("mode", "record")
    value = get_path(payload, spec.get("from", ""))
    if mode == "record":
        return [("", value)] if isinstance(value, dict) else []
    if mode == "map":
        return [(str(key), {**row, "name": str(key)}) for key, row in (value or {}).items() if isinstance(row, dict)] \
            if isinstance(value, dict) else []
    if mode == "devices":
        if not isinstance(value, dict):
            return []
        mounts = payload.get("ansible_mounts")
        mounted = {}
        if isinstance(mounts, list):
            for item in mounts:
                if not isinstance(item, dict):
                    continue
                device, mount = item.get("device"), item.get("mount")
                if isinstance(device, str) and device.startswith("/dev/") and isinstance(mount, str) and mount:
                    mounted.setdefault(device, set()).add(mount)
        owners = {}
        for name, device in value.items():
            if not isinstance(device, dict):
                continue
            parts = device.get("partitions")
            for part in (str(name), *map(str, parts if isinstance(parts, dict) else ())):
                owners.setdefault(part, set()).add(str(name))
        rows = []
        for name, device in value.items():
            if not isinstance(device, dict):
                continue
            name = str(name)
            partitions = device.get("partitions")
            partitions = partitions if isinstance(partitions, dict) else {}
            roles = set()
            names = {name, *map(str, partitions)}
            for part_name, partition in partitions.items():
                if owners.get(str(part_name)) != {name}:
                    continue
                if not isinstance(partition, dict):
                    continue
                links = partition.get("links")
                masters = links.get("masters") if isinstance(links, dict) else None
                if isinstance(masters, list):
                    roles.update("mdraid:" + master for master in masters
                                 if isinstance(master, str) and re.fullmatch(r"md\d+", master))
            points = {mount for part in names if owners.get(part) == {name}
                      for mount in mounted.get("/dev/" + part, ())}
            rows.append((name, {**device, "name": name, "storage_roles": sorted(roles),
                                "mount_points": sorted(points)}))
        return rows
    if mode == "interfaces":
        result = []
        address_only_fields = set(spec.get("address_only_fields", []))
        records = [(str(name), payload.get("ansible_" + str(name).replace("-", "_")))
                   for name in payload.get("ansible_interfaces", [])]
        address_owners = {}
        for name, row in records:
            if isinstance(row, dict) and set(row) - address_only_fields:
                addresses, _ = _addresses(row)
                for ip, value in addresses.items():
                    address_owners.setdefault((ip, value["prefix"]), set()).add(name)
        for name, row in records:
            if isinstance(row, dict):
                if row and set(row) <= address_only_fields:
                    addresses, issues = _addresses(row)
                    owners = set()
                    if addresses and not issues:
                        owners = set.intersection(*(address_owners.get((ip, value["prefix"]), set())
                                                    for ip, value in addresses.items()))
                    if len(owners) == 1:
                        # The full source record already carries every exact
                        # address/prefix. Keep this redundant address-only fact
                        # in sources.raw without inventing another interface or
                        # inferring identity from a label suffix/shared MAC.
                        continue
                row = {**row, "name": str(name), "physical_evidence": bool(row.get("pciid") or row.get("physical_evidence"))}
                result.append((str(name), row))
        return result
    if mode in {"rows", "list", "modules", "chassis", "root_mount", "lldp"}:
        rows = [row for row in value or [] if isinstance(row, dict)] if isinstance(value, list) else []
        selection = spec.get("select")
        if selection:
            rows = [row for row in rows if get_path(row, selection["field"]) in selection["values"]]
        if mode in {"modules", "chassis"}:
            classes = source_spec["entity"]["module_classes" if mode == "modules" else "chassis_classes"]
            rows = [row for row in rows if str(row.get("class")) in classes]
        if mode == "chassis":
            # Multiple chassis in a stack are not one invented host serial.
            return [("", rows[0])] if len(rows) == 1 else []
        if mode == "root_mount":
            rows = [row for row in rows if row.get("mount") == "/"]
            return [("", rows[0])] if len(rows) == 1 else []
        names = [str(row.get(spec.get("key", "name")) or "") for row in rows]
        keys = distinct_keys(names, rows)
        return list(zip(keys, rows, strict=True))
    raise ValueError(f"unsupported projection mode {mode}")


def project(source: str, payload: dict, standard: dict, declaration: Declaration,
            *, platform: str, observed_at: str, complete: bool = True) -> list[BranchObservation]:
    """Build source branches without borrowing values from another source."""
    source_spec = standard["sources"][source]
    branches, branch_issues, excluded = {}, {}, []
    # Unknown is a pending classification, not a platform exclusion.
    validation_platform = "" if platform == "unknown" else platform
    for path, spec in source_spec["projections"].items():
        if path in payload.get("_branch_skipped", {}):
            excluded.append(BranchObservation(source, path, {}, None, observed_at,
                False, [payload["_branch_skipped"][path]], "absent", coverage_only=True))
            continue
        mode = spec.get("mode", "record")
        if mode == "lldp":
            continue
        if not declaration.path_applies(path, platform):
            excluded.append(BranchObservation(source, path, {}, None, observed_at,
                                               True, [], "not_applicable"))
            continue
        root = "network" if path.startswith("network.") else path
        if path.startswith("hardware.server."):
            root = "hardware.server"
        if spec.get("scope") == "branch":
            root = path
        issues = branch_issues.setdefault(root, [])
        selected = [] if mode == "list" else {}
        rows = _rows(payload, spec, source_spec)
        if mode == "interfaces":
            missing_rows = [name for name in payload.get("ansible_interfaces", [])
                            if not isinstance(payload.get("ansible_" + str(name).replace("-", "_")), dict)]
            if missing_rows:
                issue = f"{path}: listed interfaces have no record: {', '.join(map(str, missing_rows))}"
                issues.append(issue)
                branch_issues.setdefault("hardware.ports", []).append(issue)
        normalized_rows = [normalize(row, spec["kind"], declaration,
                                     source=spec["profile"], platform=platform) for _, row in rows]
        # Allocate keys after normalization: canonical names may collide, and
        # replacing an already disambiguated source key would silently drop rows.
        keys = ([str(result.key or key) for (key, _), result in zip(rows, normalized_rows, strict=True)]
                if spec["kind"] == "Interface" else [key for key, _ in rows])
        if spec["kind"] == "Interface" or spec.get("distinct_keys", False):
            keys = distinct_keys(keys, [row for _, row in rows])
        source_value = get_path(payload, spec.get("from", ""))
        if isinstance(source_value, list) and any(not isinstance(row, dict) for row in source_value):
            issue = f"{path}: source collection contains a non-record row"
            issues.append(issue)
            if spec["kind"] == "Interface":
                branch_issues.setdefault("hardware.ports", []).append(issue)
        for key, (_, row), normalized in zip(keys, rows, normalized_rows, strict=True):
            issues.extend(issue for issue in normalized.issues if issue not in normalized.excluded)
            if mode not in {"record", "chassis", "root_mount", "list"} and not key:
                issues.append(f"{path}: source row has no stable collection key")
                continue
            value = normalized.value
            if spec["kind"] == "Interface":
                addresses, address_issues = _addresses(row, allow_unknown_prefix=spec.get("allow_unknown_prefix", False))
                issues.extend(address_issues)
                value = {**value, "name": normalized.key or value.get("name") or key, "addresses": addresses}
                if value.get("kind") == "physical":
                    port = normalize(row, "Port", declaration, source=spec["profile"], platform=platform).value
                    port["name"] = value["name"]
                    selected_port = branches.setdefault("hardware.ports", {})
                    selected_port[key] = port
                    # L3 address gaps do not make the independent port read partial.
                    branch_issues.setdefault("hardware.ports", []).extend(
                        issue for issue in normalized.issues if issue not in normalized.excluded)
            if not value or declaration.check_record(spec["kind"], value, platform=validation_platform):
                if value:
                    issues.append(f"{path}: source row does not satisfy {spec['kind']}")
                continue
            if mode in {"record", "chassis", "root_mount"}:
                selected = value
            elif mode == "list":
                selected.append(value)
            else:
                selected[key] = value
        supplied_empty = mode in {"map", "devices"} and isinstance(get_path(payload, spec.get("from", "")), dict)
        supplied_empty = supplied_empty or (mode == "interfaces" and "ansible_interfaces" in payload)
        supplied_empty = supplied_empty or (mode in {"rows", "list", "modules"} and isinstance(get_path(payload, spec.get("from", "")), list))
        if spec["kind"] == "Interface" and (selected or supplied_empty):
            branches.setdefault("hardware.ports", {})
            # Port coverage uses physical-row and container issues independently
            # of L3 addresses and unrelated logical-interface values.
            branch_issues.setdefault("hardware.ports", [])
        if selected or supplied_empty:
            # Compose nested records into their existing writable owner branch.
            if root != path:
                put_path(branches.setdefault(root, {}), path.removeprefix(root + "."), selected)
            else:
                branches[root] = selected if isinstance(selected, list) else {**branches.get(root, {}), **selected}
    result = excluded
    for path, value in branches.items():
        issues = list(dict.fromkeys([*branch_issues.get(path, []),
                                    *payload.get("_branch_issues", {}).get(path, [])]))
        covered = payload.get("_branch_complete", {}).get(path, complete)
        result.append(BranchObservation(source, path, value, observed_at, observed_at,
            covered and not issues, issues, "partial" if issues or not covered else "ok"))
    return result


def lldp_rows(source: str, payload: dict, standard: dict) -> list[dict] | None:
    """Adapt source names to the existing host_lldp input; do no matching here."""
    for spec in standard["sources"][source]["projections"].values():
        if spec.get("mode") == "lldp":
            rows = get_path(payload, spec["from"])
            if isinstance(rows, list):
                return [{destination: row.get(field) for destination, field in spec["fields"].items()}
                        for row in rows if isinstance(row, dict)]
    return None
