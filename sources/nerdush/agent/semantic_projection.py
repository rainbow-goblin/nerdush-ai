"""Deterministic, request-scoped model views of internal collector evidence.

The source payload remains in the request-local registry. This module is the
shared boundary used by automatic collection and model-facing query tools.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any

from nerdush.semantic_catalog import SemanticFieldCatalog, normalize_semantic_name

_MOUNT_PATH = re.compile(r"(?:^|\.)ansible_mounts\.(\d+)\.(mount|device|fstype|size_total|size_available)$")
_DEVICE_PATH = re.compile(r"(?:^|\.)ansible_devices\.([^.]+)\.(model|vendor|size)$")
_REMOTE_TYPES = {"nfs", "nfs4", "cifs", "smb", "smb3", "sshfs", "ceph", "glusterfs", "lustre", "9p"}
_PSEUDO_TYPES = {"tmpfs", "devtmpfs", "proc", "sysfs", "overlay", "squashfs", "cgroup", "cgroup2", "autofs", "ramfs", "fusectl", "securityfs"}


@dataclass(frozen=True)
class Projection:
    payload: str
    covered: frozenset[tuple[str, str]]
    dimensional_gaps: tuple[dict[str, str], ...] = ()


def project_explicit_path(payload: str, *, data_path: str, provenance: Mapping[str, Any]) -> str | None:
    """Allow requested diagnostic detail only for an explicit runtime path."""

    if not data_path:
        return None
    try:
        decoded = json.loads(payload)
    except (TypeError, ValueError):
        return None
    return json.dumps({
        "schema": "nerdush-explicit-path-view/v1",
        "requested_data_path": data_path,
        "result": decoded,
        "provenance": dict(provenance),
    }, ensure_ascii=False, separators=(",", ":"), default=str)


def project_fact_paths(payload: Mapping[str, Any], *, paths: str, provenance: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only fact paths explicitly requested through the model facade."""

    requested = [item.strip() for item in paths.split(",") if item.strip()]
    rows = _rows(payload, "results")
    return {
        "schema": "nerdush-fact-path-view/v1",
        "paths": requested,
        "results": [
            {"host": _host_name(row.get("host")), "observed_at": row.get("observed_at"),
             "values": {key: value for key, value in row.get("values", {}).items()
                        if any(fnmatchcase(key, pattern) for pattern in requested)}}
            for row in rows if isinstance(row.get("values"), Mapping)
        ],
        "coverage": {"available_hosts": payload.get("available_hosts"),
                     "next_offset": payload.get("next_offset"),
                     "selection_errors": payload.get("selection_errors", [])},
        "provenance": dict(provenance),
    }


def _rows(payload: Any, name: str) -> list[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return []
    rows = payload.get(name)
    if isinstance(rows, Mapping) and rows.get("format") == "table-v1":
        columns = rows.get("columns", [])
        rows = [dict(zip(columns, values, strict=False)) for values in rows.get("rows", []) if isinstance(values, list)]
    return [dict(row) for row in rows] if isinstance(rows, list) else []


def _host_name(value: Any) -> str:
    if isinstance(value, Mapping):
        return str(value.get("canonical_host") or value.get("name") or "")
    return str(value or "")


def _flatten(value: Any, prefix: str = "") -> list[tuple[str, Any]]:
    if isinstance(value, Mapping):
        result: list[tuple[str, Any]] = []
        for key, child in value.items():
            name = f"{prefix}.{key}" if prefix else str(key)
            result.extend(_flatten(child, name))
        return result
    if isinstance(value, list):
        return [item for index, child in enumerate(value) for item in _flatten(child, f"{prefix}.{index}")]
    return [(prefix, value)] if prefix else []


def _usable(value: Any) -> bool:
    return isinstance(value, (str, int, float, bool)) and value is not False and value is not None and str(value).strip().casefold() not in {"", "unknown", "unavailable", "none", "null"}


def _value_matches(path: str, *, keys: set[str], patterns: list[str]) -> bool:
    normalized = normalize_semantic_name(path.rsplit(".", 1)[-1])
    return normalized in keys or any(
        fnmatchcase(path, pattern) or fnmatchcase(f"facts.{path}", pattern)
        for pattern in patterns
    )


def _locality(fstype: str, device: str) -> str:
    kind = fstype.casefold().strip()
    if kind in _REMOTE_TYPES or device.startswith("//") or ":/" in device:
        return "remote"
    if kind in _PSEUDO_TYPES:
        return "pseudo"
    if device.startswith("/dev/") or kind in {"zfs", "btrfs"}:
        return "local"
    return "unknown"


def _mounts(flat: list[tuple[str, Any]]) -> list[dict[str, Any]]:
    by_index: dict[str, dict[str, Any]] = defaultdict(dict)
    for path, value in flat:
        match = _MOUNT_PATH.search(path)
        if match and _usable(value):
            by_index[match.group(1)][match.group(2)] = value
    result = []
    for item in by_index.values():
        if "size_total" not in item or not item.get("mount"):
            continue
        device = str(item.get("device", ""))
        filesystem = str(item.get("fstype", ""))
        result.append({
            "mount": str(item.get("mount", "")),
            "device": device,
            "fstype": filesystem,
            "capacity_bytes": item["size_total"],
            **({"available_bytes": item["size_available"]} if "size_available" in item else {}),
            "locality": _locality(filesystem, device),
        })
    return result


def _filesystem_summary(mounts: list[dict[str, Any]]) -> dict[str, Any]:
    local = [row for row in mounts if row["locality"] == "local"]
    unknown = [row for row in mounts if row["locality"] == "unknown"]
    domains: dict[str, dict[str, Any]] = {}
    ambiguous = bool(unknown)
    for row in local:
        device = row["device"]
        # ZFS datasets and btrfs subvolumes may share one allocation pool.
        if not device or row["fstype"].casefold() in {"zfs", "btrfs"}:
            ambiguous = True
            continue
        previous = domains.get(device)
        if previous is not None and previous["capacity_bytes"] != row["capacity_bytes"]:
            ambiguous = True
        domains.setdefault(device, row)
    if not local and not unknown:
        return {"status": "no_local_filesystems_observed"}
    if ambiguous or not local:
        return {"status": "cannot_prove_independent_local_capacity"}
    try:
        total = sum(int(row["capacity_bytes"]) for row in domains.values())
    except (TypeError, ValueError):
        return {"status": "capacity_units_unknown"}
    return {"status": "computed", "local_capacity_bytes": total, "distinct_devices": len(domains)}


def project_semantic_payload(
    payload: str | Mapping[str, Any],
    *,
    catalog: SemanticFieldCatalog,
    fields: Sequence[str],
    targets: Sequence[str] = (),
    source_tier: str = "",
    dimensions: Mapping[str, Any] | None = None,
    provenance: Mapping[str, Any] | None = None,
) -> Projection:
    """Select requested fields, retaining dimensions and per-source provenance."""

    try:
        decoded = json.loads(payload) if isinstance(payload, str) else payload
    except (TypeError, ValueError):
        decoded = None
    canonical = [item for field in fields if (item := catalog.resolve(field)) is not None]
    field_ids = list(dict.fromkeys(field for field, _ in canonical))
    requested = {str(host).casefold(): str(host) for host in targets if str(host)}
    rows = _rows(decoded, "results") or _rows(decoded, "hosts")
    if not rows and isinstance(decoded, Mapping):
        rows = [dict(decoded)]
    groups = _rows(decoded, "groups")
    observations: list[dict[str, Any]] = []
    covered: set[tuple[str, str]] = set()
    gaps: list[dict[str, str]] = []
    qualifier = dimensions or {}
    exact_mount = str(qualifier.get("mount") or qualifier.get("mountpoint") or "")
    exact_device = str(qualifier.get("device") or "")

    for row in rows:
        host = _host_name(row.get("host") or row.get("canonical_host") or row.get("hostname"))
        if not host and len(requested) == 1:
            host = next(iter(requested.values()))
        if requested and host.casefold() not in requested:
            continue
        host = requested.get(host.casefold(), host)
        flat = _flatten(row.get("values", row))
        for field_id in field_ids:
            definition = catalog.document.fields[field_id]
            if field_id == "host.filesystem.capacity":
                mounts = _mounts(flat)
                matching = [item for item in mounts if
                    (not exact_mount or item["mount"] == exact_mount)
                    and (not exact_device or item["device"] == exact_device)
                ]
                selected = (matching if (exact_mount or exact_device)
                            else [item for item in matching if item["locality"] in {"local", "unknown"}])
                if selected:
                    observations.append({
                        "host": host, "field": field_id,
                        "observed_at": row.get("observed_at"),
                        "filesystems": selected,
                        "excluded_remote_or_pseudo": len(matching) - len(selected),
                        "summary": _filesystem_summary(selected) if not (exact_mount or exact_device) else {"status": "exact"},
                    })
                    covered.add((host, field_id))
                else:
                    gaps.append({"host": host, "field": field_id, "reason":
                                 "no_local_filesystem_observed" if matching else "requested_filesystem_not_observed"})
                continue
            if field_id.startswith("host.storage.device.") and source_tier == "redis":
                attribute = field_id.rsplit(".", 1)[-1]
                expected = "size" if attribute == "capacity" else attribute
                devices = [
                    {"device": match.group(1), "value": value}
                    for path, value in flat
                    if (match := _DEVICE_PATH.search(path)) is not None
                    and match.group(2) == expected and _usable(value)
                ]
                if devices:
                    observations.append({"host": host, "field": field_id,
                                         "observed_at": row.get("observed_at"),
                                         "devices": devices})
                    covered.add((host, field_id))
                continue
            binding = definition.bindings.get(source_tier)
            patterns = binding.result_paths if binding else []
            keys = set(definition.coverage.accepted_keys)
            values = [
                {"path": path, "value": value}
                for path, value in flat
                if _usable(value) and _value_matches(path, keys=keys, patterns=patterns)
            ]
            if values:
                observations.append({"host": host, "field": field_id,
                                     "observed_at": row.get("observed_at"), "values": values})
                covered.add((host, field_id))

    for group in groups:
        value = group.get("value")
        if "host.monitoring.status" not in field_ids or not _usable(value):
            continue
        for member in group.get("hosts", []):
            host = str(member)
            if requested and host.casefold() not in requested:
                continue
            host = requested.get(host.casefold(), host)
            observations.append({"host": host, "field": "host.monitoring.status", "values": [{"value": value}]})
            covered.add((host, "host.monitoring.status"))

    result = {
        "schema": "nerdush-semantic-view/v1",
        "requested_fields": field_ids,
        "observations": observations,
        "coverage": {"covered": len(covered), "requested": len(requested) * len(field_ids), "dimensional_gaps": gaps},
        "provenance": dict(provenance or {}),
    }
    return Projection(json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str), frozenset(covered), tuple(gaps))
