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
from .records import BRANCH_TYPES, to_mapping
from .merge import read_path


def as_tree(snapshot: Snapshot) -> dict[str, Any]:
    """Serialize the typed objects, leaving out whatever was never filled."""

    return {
        "root": {
            "hosts": {asset: to_mapping(host) for asset, host in snapshot.hosts.items()},
            "monitoring_targets": {
                name: to_mapping(target) for name, target in snapshot.monitoring_targets.items()
            },
            "subnets": {name: to_mapping(net) for name, net in snapshot.subnets.items()},
        }
    }


def runs_report(snapshot: Snapshot) -> dict[str, Any]:
    by_state: Counter[str] = Counter()
    failures: list[dict[str, Any]] = []
    for run in snapshot.runs.values():
        by_state[run.state] += 1
        if run.state != "ok":
            failures.append(asdict(run))
    return {
        "by_state": dict(by_state), "failures": failures,
        "source_failures": snapshot.source_failures,
        "skipped_hosts": snapshot.skipped_hosts,
        "unfilled_branches": {
            host.name: [path for path in BRANCH_TYPES
                        if path not in {"hardware", "storage", "network"}
                        and to_mapping(read_path(snapshot, asset, path)) in (None, {}, [])]
            for asset, host in snapshot.hosts.items()
        },
        "timestamp_note": "Run timestamps describe this read/build; original inventory age is unknown.",
    }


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
            1 for host in snapshot.hosts.values()
            for port in host.hardware.ports.values() if port.lldp_neighbor is not None
        ),
        "platforms": dict(Counter(host.platform for host in snapshot.hosts.values())),
        "anchors": dict(Counter(host.identity_anchor for host in snapshot.hosts.values())),
    }


def write_graph2_dump(
    snapshot: Snapshot, reference: dict[str, Any] | None, output: BinaryIO
) -> dict[str, Any]:
    """Write graph, run report and comparison into one archive."""

    manifest = {
        "format_version": 1,
        "generated_at": f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}",
        "version": __version__,
        "hosts": len(snapshot.hosts),
        "monitoring_targets": len(snapshot.monitoring_targets),
        "skipped_hosts": len(snapshot.skipped_hosts),
        "source_failures": snapshot.source_failures,
        "runs": len(snapshot.runs),
        "comparison": compare(snapshot, reference),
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
