"""Write the second-generation graph and a comparison against the first one."""

from __future__ import annotations

import io
import json
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any, BinaryIO
from zipfile import ZIP_DEFLATED, ZipFile

from nerdush import __version__

from .model import Snapshot


def as_tree(snapshot: Snapshot) -> dict[str, Any]:
    return {
        "root": {
            "hosts": snapshot.hosts,
            "monitoring_targets": snapshot.monitoring_targets,
            "subnets": snapshot.subnets,
        }
    }


def runs_report(snapshot: Snapshot) -> dict[str, Any]:
    by_state: Counter[str] = Counter()
    failures: list[dict[str, Any]] = []
    for run in snapshot.runs.values():
        by_state[run.state] += 1
        if run.state != "ok":
            failures.append(asdict(run))
    return {"by_state": dict(by_state), "failures": failures[:200]}


# Produce a side-by-side count of both generations.
def compare(snapshot: Snapshot, old_snapshots: dict[str, Any]) -> dict[str, Any]:
    graph = getattr(old_snapshots.get("graph"), "graph", None) or {}
    old_hosts = [
        node for node in graph.get("nodes") or []
        if node.get("type") in {"host", "logical_object"}
    ]
    old_names = {str(node.get("name")) for node in old_hosts}
    new_names = {host["name"] for host in snapshot.hosts.values()}
    old_ports = sum(1 for node in graph.get("nodes") or [] if node.get("type") == "interface")
    new_ports = sum(
        len((host.get("hardware") or {}).get("ports") or {}) for host in snapshot.hosts.values()
    )
    return {
        "hosts": {"old": len(old_names), "new": len(new_names),
                  "only_old": sorted(old_names - new_names),
                  "only_new": sorted(new_names - old_names)},
        "ports": {"old_interface_nodes": old_ports, "new": new_ports},
        "lldp_links": sum(
            1 for host in snapshot.hosts.values()
            for port in ((host.get("hardware") or {}).get("ports") or {}).values()
            if "lldp_neighbor" in port
        ),
        "platforms": dict(Counter(host.get("platform") for host in snapshot.hosts.values())),
        "anchors": dict(Counter(host.get("identity_anchor") for host in snapshot.hosts.values())),
    }


def write_graph2_dump(
    snapshot: Snapshot, old_snapshots: dict[str, Any], output: BinaryIO
) -> dict[str, Any]:
    """Write graph, run report and comparison into one archive."""

    manifest = {
        "format_version": 1,
        "generated_at": f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}",
        "version": __version__,
        "hosts": len(snapshot.hosts),
        "runs": len(snapshot.runs),
        "comparison": compare(snapshot, old_snapshots),
    }
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for name, payload in (
            ("manifest.json", manifest),
            ("graph2.json", as_tree(snapshot)),
            ("runs.json", runs_report(snapshot)),
        ):
            buffer = io.StringIO()
            json.dump(payload, buffer, ensure_ascii=False, indent=2)
            archive.writestr(name, buffer.getvalue())
    output.flush()
    output.seek(0)
    return manifest
