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
from ipaddress import ip_address
from typing import Any

from .model import Fragment, Run, Snapshot
from .normalization import normalize
from .records import (
    Host,
    RecordError,
    from_mapping,
    to_mapping,
)
from .schema import Declaration
from .class_factory import default_declaration, factory_for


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


def build_branch(path: str, value: Any, declaration: Declaration | None = None) -> Any:
    """Build any declared nested branch through its schema-generated factory."""
    try:
        return factory_for(declaration or default_declaration()).branch(path, value)
    except RecordError as exc:
        raise MergeRejected(str(exc)) from exc


def merge(
    snapshot: Snapshot, fragment: Fragment, declaration: Declaration | None = None,
    *, rebuild_indexes: bool = True,
) -> Run:
    """Apply one fragment and return the run record it produced."""

    run = type(snapshot)._FACTORY.classes["Run"](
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
            if fragment.path not in factory_for(declaration).branch_types or host is None:
                return _reject(snapshot, run, "not_applicable needs a registered host and declared branch")
            if declaration.path_applies(fragment.path, host.platform):
                return _reject(snapshot, run, f"{fragment.path} applies to {host.platform}")
            if host is not None:
                _, spec = factory_for(declaration).field_at(fragment.path)
                empty = {} if spec["type"].startswith("map[") else () if spec["type"].startswith("list[") else None
                _assign(host, fragment.path, empty)
                if rebuild_indexes:
                    reindex(snapshot, declaration)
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
            try:
                owner, spec = factory_for(declaration).field_at(fragment.path)
            except RecordError as exc:
                return _reject(snapshot, run, str(exc))
            field_name = fragment.path.split(".")[-1]
            platform = current.platform if current and current.platform != "unknown" else ""
            # Wrapping the branch in its owner lets one recursive function also
            # normalize maps/lists without another branch-specific converter.
            if owner in declaration.kinds:
                payload = normalize({field_name: payload}, owner, declaration).value[field_name]
            violations = declaration.check_field(owner, field_name, payload, fragment.path, platform)
    except ValueError as exc:
        return _reject(snapshot, run, str(exc))
    if violations:
        return _reject(snapshot, run, "; ".join(f"{v.path}: {v.reason}" for v in violations))

    if fragment.path == "":
        try:
            host = from_mapping(factory_for(declaration).classes["Host"], payload)
        except RecordError as exc:
            return _reject(snapshot, run, str(exc))
        existing = snapshot.hosts.get(fragment.asset)
        snapshot.hosts[fragment.asset] = _carry_branches(existing, host)
    else:
        host = snapshot.hosts.get(fragment.asset)
        if host is None:
            return _reject(snapshot, run, "the host is not registered yet")
        try:
            value = build_branch(fragment.path, payload, declaration)
        except MergeRejected as exc:
            return _reject(snapshot, run, str(exc))
        if fragment.state == "partial":
            value = _restore_incomplete(snapshot, fragment, value)
        try:
            _assign(host, fragment.path, value)
        except (AttributeError, TypeError, RecordError) as exc:
            return _reject(snapshot, run, f"{fragment.path}: {exc}")

    run.observed_at = fragment.observed_at
    snapshot.runs[(fragment.asset, fragment.function)] = run
    if rebuild_indexes:
        reindex(snapshot, declaration)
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
    for name in type(host)._FACTORY.branch_types:
        if "." in name:
            continue
        carried = getattr(previous, name)
        current = getattr(host, name)
        if carried is None:
            continue
        if current is None or to_mapping(current) in ({}, None):
            setattr(host, name, carried)
    return host


def _assign(host: Host, path: str, value: Any) -> None:
    """Replace an immutable parent spine while assigning mutable containers once."""
    factory = type(host)._FACTORY

    def assign(node: Any, parts: list[str], prefix: str = "") -> Any:
        name = parts[0]
        branch_path = f"{prefix}.{name}".strip(".")
        if len(parts) == 1:
            child = value
        elif getattr(node, name) is None:
            nested = value
            for part in reversed(parts[1:]):
                nested = {part: nested}
            child = factory.branch(branch_path, nested)
        else:
            child = assign(getattr(node, name), parts[1:], branch_path)
        if type(node).__dataclass_params__.frozen:
            return replace(node, **{name: child})
        setattr(node, name, child)
        return node

    assign(host, path.split("."))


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
def reindex(snapshot: Snapshot, declaration: Declaration | None = None, *, cancel=None, references_only=False,
            generation=None) -> None:
    """Rebuild every index from the final graph; no old asset posting survives.

    Build dictionaries privately before assigning them. Repositories call this
    on a staged snapshot, so active requests retain a coherent older bundle.
    """
    import re
    from copy import copy

    from .indexes import build_indexes, build_reference_indexes, check_cancel
    from .identity import check_assets
    from .field_references import compact_storage

    check_cancel(cancel)
    declaration = declaration or default_declaration()
    published, snapshot = snapshot, copy(snapshot)
    compact_storage(snapshot, declaration, cancel=cancel)
    check_assets(snapshot)
    if not references_only:
        from .subnets import materialize
        materialize(snapshot, declaration, cancel=cancel)
    bundle = None if references_only else build_indexes(snapshot, declaration, cancel=cancel)
    reference_indexes = build_reference_indexes(snapshot, declaration, cancel=cancel) if references_only else None
    namespaces = {name: {} for name in ("by_name", "by_ip", "by_mac", "by_serial")}
    if bundle is not None:
        namespaces.update(bundle.references)
    elif reference_indexes is not None:
        namespaces.update(reference_indexes)
    else:
        # Small/custom declarations still support the established host indexes.
        for asset, host in snapshot.hosts.items():
            namespaces["by_name"].setdefault(host.name, set()).add(asset)
            for alias in host.aliases:
                namespaces["by_name"].setdefault(alias, set()).add(asset)
            if host.checkmk_address:
                namespaces["by_ip"].setdefault(host.checkmk_address, set()).add(asset)
    branch = {}
    from .dns_enrichment import fresh_names
    from .discovery_enrichment import fresh_addresses
    for asset, host in snapshot.hosts.items():
        check_cancel(cancel)
        for name in fresh_names(host):
            namespaces["by_name"].setdefault(name, set()).add(asset)
        for address in fresh_addresses(host):
            namespaces["by_ip"].setdefault(address, set()).add(asset)
        address = snapshot.connection_targets.get(asset, {}).get("address")
        if address:
            try:
                namespace, value = "by_ip", str(ip_address(address))
            except ValueError:
                namespace, value = "by_name", address
            namespaces[namespace].setdefault(value, set()).add(asset)
        if not references_only:
            for path in _branch_paths(to_mapping(host, declaration)):
                branch.setdefault(path, set()).add(asset)
    references = {asset.casefold(): {asset} for asset in snapshot.hosts}
    from .identity import hardware_asset_references
    for asset, host in snapshot.hosts.items():
        for reference in hardware_asset_references(host, declaration):
            references.setdefault(reference, set()).add(asset)
    ips_by_asset = {}
    for address, assets in namespaces["by_ip"].items():
        for asset in assets:
            ips_by_asset.setdefault(asset, set()).add(address)
    for index in namespaces.values():
        for value, assets in index.items():
            references.setdefault(value.casefold(), set()).update(assets)
    if bundle is not None:
        from uuid import uuid4
        from .identity import build_entity_index
        bundle.identity_generation = (generation or getattr(snapshot.indexes, "identity_generation", "")
                                      or f"topology2-{uuid4().hex}")
        bundle.entities = build_entity_index(bundle, declaration, references, cancel=cancel, snapshot=snapshot)
        from .identity import build_reference_links
        build_reference_links(bundle, declaration, cancel=cancel)
        names = {asset for asset in snapshot.hosts}
        names.update(references)
        for index in namespaces.values():
            names.update(index)
        bundle.reference_patterns = tuple((name, re.compile(
            r"(?<![\w.:-])" + re.escape(name) + r"(?!\w|[.:-]\w)", re.IGNORECASE))
            for name in sorted(names, key=len, reverse=True) if name)
    # All work/checks precede publication; no cancellation point separates
    # the compatibility dictionaries and the completed typed bundle.
    check_cancel(cancel)
    for name, index in namespaces.items():
        setattr(snapshot, name, index)
    snapshot.by_branch, snapshot.by_reference, snapshot.indexes = branch, references, bundle
    snapshot.ips_by_asset = ips_by_asset
    if bundle is not None:
        from .semantic import build_semantic_indexes
        bundle.semantic = build_semantic_indexes(snapshot, references=namespaces, cancel=cancel)
    check_cancel(cancel)
    # Compaction and derived roots belong to the same publication as indexes.
    # A later failure cannot leave new records paired with the old bundle.
    roots = {rule['owners'] for rule in declaration.storage_links} | {'hosts', 'subnets'}
    for name in roots:
        if name in declaration.kinds['Snapshot']['fields']:
            setattr(published, name, getattr(snapshot, name))
    for name in (*namespaces, 'by_branch', 'by_reference', 'indexes', 'ips_by_asset'):
        setattr(published, name, getattr(snapshot, name))


def _branch_paths(node: Any, prefix: str = "", depth: int = 0):
    if not isinstance(node, dict) or depth > 3:
        return
    for key, value in node.items():
        if value in (None, {}, []):
            continue
        path = f"{prefix}.{key}".lstrip(".")
        yield path
        yield from _branch_paths(value, path, depth + 1)

