"""The single write entry of the graph: merge one fragment into the snapshot.

Rules fixed by design:
  ok       the branch is replaced whole, so a removed disk disappears by itself
  partial  everything is replaced except the paths the owner could not fill
  failed   the branch is not touched and the previous values stay
  absent   no observations were available; previous data keeps its old timestamp
  not_applicable  clear a branch that the current platform cannot own

A branch is replaced by one assignment on a container object, so a reader that
holds the previous object keeps seeing a consistent branch. Every outcome
updates the run table; ``observed_at`` moves forward only on a successful or
partial collection, so the gap to ``attempted_at`` is what makes a value stale.
"""

from __future__ import annotations

from dataclasses import is_dataclass, replace
from functools import lru_cache
from ipaddress import ip_address
from pathlib import Path
from typing import Any

from .model import Fragment, Run, Snapshot
from .normalization import normalize
from .records import (
    BRANCH_TYPES,
    KEYED_BRANCHES,
    Host,
    RecordError,
    from_mapping,
    to_mapping,
)
from .schema import Declaration, load_declaration


class MergeRejected(RuntimeError):
    """The fragment did not fit its record type and was not written."""


def read_path(snapshot: Snapshot, asset: str, path: str) -> Any:
    """Read one value by its data path, walking objects and mappings alike."""

    node: Any = snapshot.hosts.get(asset)
    if node is None:
        return None
    for part in path.split("."):
        if part == "":
            continue
        if isinstance(node, dict):
            node = node.get(part)
        elif is_dataclass(node) and hasattr(node, part):
            node = getattr(node, part)
        else:
            return None
        if node is None:
            return None
    return node


# Produce the typed value of one branch from what its owner returned.
def build_branch(path: str, value: Any) -> Any:
    target = BRANCH_TYPES.get(path)
    if target is None:
        raise MergeRejected(f"{path} is not a declared branch")
    try:
        if path in KEYED_BRANCHES:
            if not isinstance(value, dict):
                raise RecordError(f"{path}: expected a mapping of records")
            return {str(key): from_mapping(target, item) for key, item in value.items()}
        return from_mapping(target, value)
    except RecordError as exc:
        raise MergeRejected(str(exc)) from exc


@lru_cache(maxsize=1)
def default_declaration() -> Declaration:
    """Use the shipped declaration for callers that do not supply one."""

    return load_declaration(Path(__file__).resolve().parents[2] / "topology_spec" / "schema.yml")


def merge(
    snapshot: Snapshot, fragment: Fragment, declaration: Declaration | None = None,
    *, rebuild_indexes: bool = True,
) -> Run:
    """Apply one fragment and return the run record it produced."""

    run = Run(
        asset=fragment.asset,
        function=fragment.function,
        path=fragment.path,
        attempted_at=fragment.observed_at,
        state=fragment.state,
        reason=fragment.reason,
        rejected=fragment.rejected,
        missing_fields=fragment.missing_fields,
    )
    if fragment.state in {"failed", "absent", "not_applicable"}:
        if fragment.state == "not_applicable":
            declaration = declaration or default_declaration()
            host = snapshot.hosts.get(fragment.asset)
            if fragment.path not in BRANCH_TYPES or host is None:
                return _reject(snapshot, run, "not_applicable needs a registered host and declared branch")
            if declaration.path_applies(fragment.path, host.platform):
                return _reject(snapshot, run, f"{fragment.path} applies to {host.platform}")
            if host is not None:
                _assign(host, fragment.path, {} if fragment.path in KEYED_BRANCHES else None)
                if rebuild_indexes:
                    reindex(snapshot)
            snapshot.runs[(fragment.asset, fragment.function)] = run
            return run
        snapshot.runs[(fragment.asset, fragment.function)] = _keep_observed(snapshot, run)
        return run

    if fragment.state not in {"ok", "partial"}:
        return _reject(snapshot, run, f"unknown fragment state {fragment.state!r}")
    declaration = declaration or default_declaration()
    # Normalize canonical records, then validate enum/range/key rules
    # that Python annotations cannot express. Rejected writes leave the host
    # and its indexes untouched.
    payload = fragment.value
    if is_dataclass(payload):
        payload = to_mapping(payload, declaration)
    try:
        if fragment.path == "":
            payload = {**payload, "asset": fragment.asset} if isinstance(payload, dict) else payload
            payload = normalize(payload, "Host", declaration).value
            violations = declaration.check_record("Host", payload)
        else:
            current = snapshot.hosts.get(fragment.asset)
            parts = fragment.path.split(".")
            owner = "Host" if len(parts) == 1 else {
                "hardware": "Hardware", "storage": "Storage", "network": "NetworkSection",
            }.get(parts[0], "")
            platform = current.platform if current and current.platform != "unknown" else ""
            # Wrapping the branch in its owner lets one recursive function also
            # normalize maps/lists without another branch-specific converter.
            if owner in declaration.kinds:
                payload = normalize({parts[-1]: payload}, owner, declaration).value[parts[-1]]
            violations = declaration.check_field(owner, parts[-1], payload, fragment.path, platform)
    except ValueError as exc:
        return _reject(snapshot, run, str(exc))
    if violations:
        return _reject(snapshot, run, "; ".join(f"{v.path}: {v.reason}" for v in violations))

    if fragment.path == "":
        try:
            host = from_mapping(Host, payload)
        except RecordError as exc:
            return _reject(snapshot, run, str(exc))
        existing = snapshot.hosts.get(fragment.asset)
        snapshot.hosts[fragment.asset] = _carry_branches(existing, host)
    else:
        host = snapshot.hosts.get(fragment.asset)
        if host is None:
            return _reject(snapshot, run, "the host is not registered yet")
        try:
            value = build_branch(fragment.path, payload)
        except MergeRejected as exc:
            return _reject(snapshot, run, str(exc))
        if fragment.state == "partial":
            value = _restore_incomplete(snapshot, fragment, value)
        try:
            _assign(host, fragment.path, value)
        except (AttributeError, TypeError) as exc:
            return _reject(snapshot, run, f"{fragment.path}: {exc}")

    run.observed_at = fragment.observed_at
    snapshot.runs[(fragment.asset, fragment.function)] = run
    if rebuild_indexes:
        reindex(snapshot)
    return run


def _reject(snapshot: Snapshot, run: Run, reason: str) -> Run:
    run.state = "failed"
    run.reason = reason
    snapshot.runs[(run.asset, run.function)] = _keep_observed(snapshot, run)
    raise MergeRejected(reason)


# Keep the branches a re-registration does not carry.
def _carry_branches(previous: Host | None, host: Host) -> Host:
    """A new header does not drop the branches other owners already filled."""

    if previous is None:
        return host
    for name in ("hardware", "storage", "network", "services", "os", "timezone", "hosted_on"):
        carried = getattr(previous, name)
        current = getattr(host, name)
        if carried is None:
            continue
        if current is None or to_mapping(current) in ({}, None):
            setattr(host, name, carried)
    return host


def _assign(host: Host, path: str, value: Any) -> None:
    parts = path.split(".")
    node: Any = host
    for part in parts[:-1]:
        node = getattr(node, part)
    setattr(node, parts[-1], value)


# Produce a value that keeps whatever the owner could not collect this time.
def _restore_incomplete(snapshot: Snapshot, fragment: Fragment, value: Any) -> Any:
    previous = read_path(snapshot, fragment.asset, fragment.path)
    if not isinstance(previous, dict) or not isinstance(value, dict):
        return value
    prefix = fragment.path + "."
    merged = dict(value)
    for path in fragment.incomplete:
        relative = path.removeprefix(prefix)
        parts = [part for part in relative.split(".") if part]
        if len(parts) != 2 or parts[0] != "*":
            continue
        field_name = parts[1]
        for key, item in merged.items():
            kept = previous.get(key)
            if kept is None or getattr(item, field_name, None) is not None:
                continue
            carried = getattr(kept, field_name, None)
            if carried is not None:
                merged[key] = replace(item, **{field_name: carried})
    return merged


def _keep_observed(snapshot: Snapshot, run: Run) -> Run:
    earlier = snapshot.runs.get((run.asset, run.function))
    if earlier is not None:
        run.observed_at = earlier.observed_at
    return run


# Produce the derived indexes; they are never serialized.
def reindex(snapshot: Snapshot) -> None:
    snapshot.by_name.clear()
    snapshot.by_ip.clear()
    snapshot.by_mac.clear()
    snapshot.by_serial.clear()
    snapshot.by_branch.clear()

    def add(index: dict[str, set[str]], key: Any, asset: str) -> None:
        if isinstance(key, str) and key:
            index.setdefault(key, set()).add(asset)

    for asset, host in snapshot.hosts.items():
        add(snapshot.by_name, host.name, asset)
        add(snapshot.by_ip, host.checkmk_address, asset)
        connection_address = snapshot.connection_targets.get(asset, {}).get("address")
        if connection_address:
            try:
                add(snapshot.by_ip, str(ip_address(connection_address)), asset)
            except ValueError:
                add(snapshot.by_name, connection_address, asset)
        for alias in host.aliases:
            add(snapshot.by_name, alias, asset)
        for port in host.hardware.ports.values():
            add(snapshot.by_mac, port.mac, asset)
        for disk in host.hardware.disks.values():
            add(snapshot.by_serial, disk.serial, asset)
            add(snapshot.by_serial, disk.wwn, asset)
        if host.hardware.server is not None:
            add(snapshot.by_serial, host.hardware.server.product_uuid, asset)
            add(snapshot.by_serial, host.hardware.server.serial, asset)
            if host.hardware.server.board is not None:
                add(snapshot.by_serial, host.hardware.server.board.serial, asset)
        if host.hardware.chassis is not None:
            add(snapshot.by_serial, host.hardware.chassis.serial, asset)
        for interface in host.network.interfaces.values():
            for address, record in interface.addresses.items():
                add(snapshot.by_ip, address, asset)
                for name in record.dns_names:
                    add(snapshot.by_name, name, asset)
                    add(snapshot.by_name, name.split(".")[0], asset)
        for path in _branch_paths(to_mapping(host)):
            snapshot.by_branch.setdefault(path, set()).add(asset)


def _branch_paths(node: Any, prefix: str = "", depth: int = 0):
    if not isinstance(node, dict) or depth > 3:
        return
    for key, value in node.items():
        if value in (None, {}, []):
            continue
        path = f"{prefix}.{key}".lstrip(".")
        yield path
        yield from _branch_paths(value, path, depth + 1)

