"""Write the second-generation graph and a comparison against the first one."""

from __future__ import annotations

import io
import json
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, BinaryIO
from zipfile import ZIP_DEFLATED, ZipFile

from nerdush import __version__

from .merge import default_declaration, read_path
from .model import Snapshot
from .records import to_mapping
from .class_factory import factory_for
from .schema import Declaration

if TYPE_CHECKING:
    from .repository import ResidentGraph


def as_tree(snapshot: Snapshot, declaration: Declaration | None = None, *, compact: bool = False) -> dict[str, Any]:
    """Serialize observed branches without omitting required empty collections."""

    from .query_schema import collection_type
    declaration = declaration or default_declaration()
    roots = {}
    for name, spec in declaration.kinds["Snapshot"]["fields"].items():
        declared = spec["type"].removesuffix("?")
        collection = collection_type(declared)
        kind = collection[1] if collection else declared
        value = getattr(snapshot, name)
        if not collection and kind not in declaration.kinds and value is None:
            continue  # Preserve the existing omission of unset scalar fields.
        # Diagnostics already live in runs.json; reverse postings are rebuilt.
        # Snapshot scalar context is canonical too: dropping it changes derived
        # network membership when an exported graph is restored and reindexed.
        if kind not in {"Run", "ComponentReport", "AssetSet"} and (not collection or kind in declaration.kinds):
            roots[name] = to_mapping(value, declaration, compact=compact)
    semantic = getattr(snapshot, "semantic", None)
    return {
        **({"scope": {"platform": "nerdush", "organization_id": snapshot.organization.id}}
           if getattr(snapshot, "organization", None) is not None else {}),
        "derived": {"configured_relations": {key: asdict(value) for key, value in semantic.configured_relations.items()}} if semantic else {},
        "root": roots,
    }


def runs_report(snapshot: Snapshot, declaration: Declaration | None = None) -> dict[str, Any]:
    """Separate errors, incomplete observations, absence and inapplicable branches."""

    declaration = declaration or default_declaration()
    by_state: Counter[str] = Counter()
    groups: dict[str, list[dict[str, Any]]] = {
        "failed": [], "partial": [], "absent": [], "not_applicable": [],
    }
    for run in snapshot.runs.values():
        by_state[run.state] += 1
        if run.state in groups:
            groups[run.state].append(asdict(run))
    unique_names = snapshot.host_names()
    return {
        "by_state": dict(by_state), "failures": groups["failed"],
        "partials": groups["partial"], "absent": groups["absent"],
        "not_applicable": groups["not_applicable"],
        "source_failures": snapshot.source_failures,
        "skipped_hosts": snapshot.skipped_hosts,
        "components": asdict(snapshot.component_report),
        "enrichment": snapshot.inventory_report,
        "indexes": snapshot.indexes.report() if snapshot.indexes is not None else {},
        "quality": {
            "missing_fields": [
                {"host": snapshot.hosts[run.asset].name, "path": run.path,
                 "fields": list(run.missing_fields)}
                for run in snapshot.runs.values() if run.missing_fields
            ],
            "observation_issues": _observation_issues(snapshot, declaration),
            "source_issues": _source_issues(snapshot),
        },
        "unfilled_branches": {
            (host.name if unique_names.get(host.name) == asset else asset): [path for path in factory_for(declaration).branch_types
                        if path.split(".")[0] not in {"sources", "resolution"} and path not in {"hardware", "storage", "network"}
                        and declaration.path_applies(path, host.platform)
                        and to_mapping(read_path(snapshot, asset, path), declaration) in (None, {}, [])]
            for asset, host in snapshot.hosts.items()
        },
        "timestamp_note": "Run timestamps describe this read/build; original inventory age is unknown.",
    }


def _observation_issues(snapshot: Snapshot, declaration: Declaration) -> list[dict[str, Any]]:
    """Expose retained record issues separately from missing metadata fields."""
    result = []

    def visit(value: Any, host: str, path: str) -> None:
        if isinstance(value, dict):
            if value.get("issues"):
                result.append({"host": host, "path": path, "issues": value["issues"]})
            for name, item in value.items():
                visit(item, host, f"{path}.{name}" if path else name)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                visit(item, host, f"{path}[{index}]")

    for host in (*snapshot.hosts.values(), *snapshot.monitoring_targets.values()):
        canonical = {key: value for key, value in to_mapping(host, declaration).items()
                     if key not in {"sources", "resolution"}}
        visit(canonical, host.name, "")
    return result


def _source_issues(snapshot: Snapshot) -> list[dict[str, Any]]:
    """Report source coverage/preservation gaps without recounting patch mirrors."""
    result = []
    for host in (*snapshot.hosts.values(), *snapshot.monitoring_targets.values()):
        for source, evidence in host.sources.items():
            for path, coverage in evidence.coverage.items():
                if coverage.state != "not_applicable" and coverage.issues:
                    result.append({"host": host.name, "source": source, "path": path,
                                   "state": coverage.state, "issues": list(coverage.issues)})
            raw = evidence.raw
            if raw is None:
                continue
            if raw.issues:
                result.append({"host": host.name, "source": source, "path": "$raw",
                               "state": raw.state, "issues": list(raw.issues)})
            for path, record in raw.objects.items():
                if record.issues:
                    result.append({"host": host.name, "source": source, "path": "$raw." + path,
                                   "state": "partial", "issues": list(record.issues)})
    return result


# Produce a side-by-side count against whatever the first generation reported.
def compare(snapshot: Snapshot, reference: dict[str, Any] | None) -> dict[str, Any]:
    """Compare with a plain reference, not with the first-generation objects.

    ``reference`` is ``{"host_names": [...], "interface_count": int}``. The
    caller fills it, so this package never reads the old snapshot classes.
    """

    reference = reference or {}
    old_names = {str(name) for name in reference.get("host_names") or []}
    new_names = {host.name for host in snapshot.hosts.values()}
    return {
        "hosts": {"old": len(old_names), "new": len(new_names),
                  "only_old": sorted(old_names - new_names),
                  "only_new": sorted(new_names - old_names)},
        "ports": {"old_interface_nodes": int(reference.get("interface_count") or 0),
                  "new": sum(len(host.hardware.ports) for host in snapshot.hosts.values())},
        "lldp_links": sum(
            len(interface.lldp_neighbors) for host in snapshot.hosts.values()
            for interface in host.network.interfaces.values()
        ) + sum(
            1 for host in snapshot.hosts.values() for key, port in host.hardware.ports.items()
            if not host.network.interfaces.get(key) or not host.network.interfaces[key].lldp_neighbors
            if port.lldp_neighbor is not None
        ),
        "lldp_unresolved": sum(len(host.network.lldp_unresolved) for host in snapshot.hosts.values()),
        "platforms": dict(Counter(host.platform for host in snapshot.hosts.values())),
        "anchors": dict(Counter(host.identity_anchor for host in snapshot.hosts.values())),
    }


def graph_summary(snapshot: Snapshot) -> dict[str, Any]:
    """Summarize only this topology2 graph, with no comparison source."""
    return {
        "ports": sum(len(host.hardware.ports) for host in snapshot.hosts.values()),
        "lldp_links": sum(
            len(interface.lldp_neighbors) for host in snapshot.hosts.values()
            for interface in host.network.interfaces.values()
        ) + sum(
            1 for host in snapshot.hosts.values() for key, port in host.hardware.ports.items()
            if not host.network.interfaces.get(key) or not host.network.interfaces[key].lldp_neighbors
            if port.lldp_neighbor is not None
        ),
        "platforms": dict(Counter(host.platform for host in snapshot.hosts.values())),
        "anchors": dict(Counter(host.identity_anchor for host in snapshot.hosts.values())),
    }


def write_graph2_dump(
    snapshot: Snapshot, reference: dict[str, Any] | None, output: BinaryIO,
    *, declaration: Declaration | None = None, resident: ResidentGraph | None = None,
) -> dict[str, Any]:
    """Write a pinned graph and its collection metadata without activating Live properties."""

    if resident is not None and resident.snapshot is not snapshot:
        raise ValueError("resident metadata belongs to another graph")

    manifest = {
        "format_version": 10,
        "generated_at": f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}",
        "version": __version__,
        "hosts": len(snapshot.hosts),
        "monitoring_targets": len(snapshot.monitoring_targets),
        "skipped_hosts": len(snapshot.skipped_hosts),
        "source_failures": snapshot.source_failures,
        "runs": len(snapshot.runs),
        "component_unmatched": len(snapshot.component_report.gaps),
        "summary": graph_summary(snapshot),
    }
    if reference is not None:
        manifest["comparison"] = compare(snapshot, reference)
    if resident is not None:
        manifest.update(source="process_memory", generation=resident.generation,
                        collected_at=resident.collected_at)
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for name, payload in (
            ("manifest.json", manifest),
            ("graph2.json", as_tree(snapshot, declaration, compact=True)),
            ("runs.json", runs_report(snapshot, declaration)),
        ):
            buffer = io.StringIO()
            json.dump(payload, buffer, ensure_ascii=False, indent=2)
            archive.writestr(name, buffer.getvalue())
    output.flush()
    output.seek(0)
    return manifest

