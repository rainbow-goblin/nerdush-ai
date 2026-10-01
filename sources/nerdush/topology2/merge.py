"""The single write entry of the graph: merge one fragment into the snapshot.

Rules fixed by design:
  ok       the branch is replaced whole, so a removed disk disappears by itself
  partial  everything is replaced except the paths the owner could not fill
  failed   the branch is not touched and the previous values stay

Every outcome updates the run table. ``observed_at`` moves forward only on a
successful or partial collection, so the gap between it and ``attempted_at``
is what makes a value stale.
"""

from __future__ import annotations

from typing import Any

from .model import Fragment, Run, Snapshot
from .schema import Declaration


class MergeRejected(RuntimeError):
    """The fragment did not match the declaration and was not written."""


def _walk(container: dict[str, Any], path: str, *, create: bool) -> tuple[dict[str, Any], str] | None:
    parts = path.split(".")
    node = container
    for part in parts[:-1]:
        nxt = node.get(part)
        if nxt is None:
            if not create:
                return None
            nxt = {}
            node[part] = nxt
        if not isinstance(nxt, dict):
            return None
        node = nxt
    return node, parts[-1]


def read_path(snapshot: Snapshot, asset: str, path: str) -> Any:
    host = snapshot.hosts.get(asset)
    if host is None:
        return None
    node: Any = host
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def merge(
    snapshot: Snapshot,
    fragment: Fragment,
    declaration: Declaration,
    *,
    declared_as: tuple[str, str] | None = None,
) -> Run:
    """Apply one fragment and return the run record it produced."""

    run = Run(
        asset=fragment.asset,
        function=fragment.function,
        attempted_at=fragment.observed_at,
        state=fragment.state,
        reason=fragment.reason,
        rejected=fragment.rejected,
    )
    if fragment.state == "failed":
        snapshot.runs[(fragment.asset, fragment.function)] = _keep_observed(snapshot, run)
        return run

    if declared_as is not None:
        violations = declaration.check_field(*declared_as, fragment.value, fragment.path)
        if violations:
            run.state = "failed"
            run.reason = "; ".join(f"{item.path}: {item.reason}" for item in violations[:5])
            snapshot.runs[(fragment.asset, fragment.function)] = _keep_observed(snapshot, run)
            raise MergeRejected(run.reason)

    host = snapshot.hosts.setdefault(fragment.asset, {})
    if fragment.path == "":
        host.update(fragment.value or {})
    else:
        previous = read_path(snapshot, fragment.asset, fragment.path)
        value = fragment.value
        if fragment.state == "partial" and isinstance(previous, dict) and isinstance(value, dict):
            value = _restore_incomplete(previous, value, fragment)
        located = _walk(host, fragment.path, create=True)
        if located is None:
            run.state = "failed"
            run.reason = f"{fragment.path} is not a branch"
            snapshot.runs[(fragment.asset, fragment.function)] = _keep_observed(snapshot, run)
            raise MergeRejected(run.reason)
        node, leaf = located
        node[leaf] = value

    run.observed_at = fragment.observed_at
    snapshot.runs[(fragment.asset, fragment.function)] = run
    reindex(snapshot)
    return run


# Produce a value that keeps whatever the owner could not collect this time.
def _restore_incomplete(previous: dict[str, Any], value: dict[str, Any], fragment: Fragment) -> dict[str, Any]:
    merged = dict(value)
    prefix = fragment.path + "."
    for path in fragment.incomplete:
        relative = path[len(prefix):] if path.startswith(prefix) else path
        parts = [part for part in relative.split(".") if part]
        if not parts:
            continue
        _restore_one(previous, merged, parts)
    return merged


def _restore_one(previous: Any, target: dict[str, Any], parts: list[str]) -> None:
    head, rest = parts[0], parts[1:]
    if head == "*":
        if not isinstance(previous, dict):
            return
        for key, item in previous.items():
            if key in target and isinstance(target[key], dict):
                _restore_one(item, target[key], rest)
        return
    if not rest:
        if isinstance(previous, dict) and head in previous and head not in target:
            target[head] = previous[head]
        return
    if isinstance(previous, dict) and head in previous and isinstance(target.get(head), dict):
        _restore_one(previous[head], target[head], rest)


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
        add(snapshot.by_name, host.get("name"), asset)
        for alias in host.get("aliases") or []:
            add(snapshot.by_name, alias, asset)
        hardware = host.get("hardware") or {}
        for port in (hardware.get("ports") or {}).values():
            add(snapshot.by_mac, port.get("mac"), asset)
        for disk in (hardware.get("disks") or {}).values():
            add(snapshot.by_serial, disk.get("serial"), asset)
            add(snapshot.by_serial, disk.get("wwn"), asset)
        server = hardware.get("server") or {}
        add(snapshot.by_serial, server.get("product_uuid"), asset)
        for interface in ((host.get("network") or {}).get("interfaces") or {}).values():
            for address, record in (interface.get("addresses") or {}).items():
                add(snapshot.by_ip, address, asset)
                for name in record.get("dns_names") or []:
                    add(snapshot.by_name, name, asset)
                    add(snapshot.by_name, name.split(".")[0], asset)
        for path in _branch_paths(host):
            snapshot.by_branch.setdefault(path, set()).add(asset)


def _branch_paths(node: Any, prefix: str = "", depth: int = 0):
    if not isinstance(node, dict) or depth > 3:
        return
    for key, value in node.items():
        path = f"{prefix}.{key}".lstrip(".")
        yield path
        yield from _branch_paths(value, path, depth + 1)
