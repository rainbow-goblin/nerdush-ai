#!/usr/bin/env python3
"""Audit the current YAML collector bindings; optional live checks require hosts.

Offline inspection constructs adapters with inert backends and never opens a
connection. Live inspection reuses the application's registered adapters and
identity resolution, returning counts and coverage rather than raw payloads.
Selectors use SOURCE.COLLECTION=VALUE from the offline path list.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import inspect
import json
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zipfile import ZipFile

import yaml

from nerdush.infrastructure_query.collectors import FixedCollectorAdapter

ROOT = Path(__file__).resolve().parents[1]

WALK_ROOTS = {
    "system": ("SNMPv2-MIB::sysDescr.0", "SNMPv2-SMI::mib-2.1.1.0"),
    "entity": ("ENTITY-MIB::entPhysicalDescr.", "SNMPv2-SMI::mib-2.47.1.1.1.1.2."),
    "interfaces": ("IF-MIB::ifName.", "SNMPv2-SMI::mib-2.31.1.1.1.1."),
    "interface_description_fallback": ("IF-MIB::ifDescr.", "SNMPv2-SMI::mib-2.2.2.1.2."),
    "sensors": ("ENTITY-SENSOR-MIB::entPhySensorType.", "SNMPv2-SMI::mib-2.99.1.1.1.1."),
    "storage": ("HOST-RESOURCES-MIB::hrStorageDescr.", "SNMPv2-SMI::mib-2.25.2.3.1.3."),
    "neighbors": ("LLDP-MIB::lldpRemChassisId.", "SNMPv2-SMI::iso.0.8802.1.1.2.1.4.1.1.5."),
    "vlan_names": ("Q-BRIDGE-MIB::dot1qVlanStaticName.", "SNMPv2-SMI::mib-2.17.7.1.4.3.1.1."),
    "bridge_fdb": ("BRIDGE-MIB::dot1dTpFdbAddress.", "SNMPv2-SMI::mib-2.17.4.3.1.1."),
}


def audit_walk_archive(path: Path) -> dict[str, Any]:
    """Count advertised MIB rows without extracting files or printing values."""
    report: dict[str, Any] = {}
    with ZipFile(path) as archive:
        for entry in archive.infolist():
            if entry.is_dir():
                continue
            if entry.file_size > 64 * 1024 * 1024:
                raise ValueError(f"walk entry exceeds 64 MiB: {entry.filename}")
            counts = {key: 0 for key in WALK_ROOTS}
            with archive.open(entry) as stream:
                for raw in stream:
                    # Never expose values, including sysContact, IPs, or vendor
                    # private MIBs from an operator-provided walk.
                    lhs = raw.split(b" = ", 1)[0].decode("utf-8", "replace")
                    if b" = " not in raw:
                        continue
                    for key, roots in WALK_ROOTS.items():
                        if any(lhs.startswith(root) for root in roots):
                            counts[key] += 1
            report[Path(entry.filename).name] = counts
    return report


def _catalogue(config: Path) -> dict:
    """Read the operator-selected catalogue without loading credentials."""
    data = yaml.safe_load(config.read_text())
    path = data["agent"]["infrastructure_query"]["collector_catalog_file"]
    return yaml.safe_load((config.parent / path).read_text())


def _backends() -> set[str]:
    """Derive dispatch names from the real adapter rather than another registry."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(FixedCollectorAdapter._collect)))
    return {
        right.value
        for node in ast.walk(tree) if isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Name) and node.left.id == "backend"
        and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq)
        for right in node.comparators if isinstance(right, ast.Constant)
        and isinstance(right.value, str)
    }


def offline(config: Path = ROOT / "config.yml") -> dict[str, Any]:
    """Validate every collection against the canonical adapter's dispatch."""
    errors, paths = [], {}
    backends = _backends()
    for name, spec in _catalogue(config)["sources"].items():
        for operation, binding in spec["operations"].items():
            if binding["backend"] not in backends:
                errors.append(f"{name}.{operation}: unsupported backend {binding['backend']}")
        try:
            adapter = FixedCollectorAdapter(
                name, spec, {backend: object() for backend in backends},
                topology_settings=SimpleNamespace(), query_settings=SimpleNamespace(),
                observations=SimpleNamespace(),
            )
            for collection in adapter.collections:
                path = f"{name}.{collection}"
                paths[path] = {"fields": list(adapter.collections[collection]["fields"]),
                               "supported": adapter.supports(collection)}
                if not paths[path]["supported"]:
                    errors.append(f"{path}: no executable fields")
        except (KeyError, TypeError, ValueError) as exc:
            errors.append(f"{name}: {exc}")
    return {"ok": not errors, "paths": paths, "errors": errors}


def _summarize(result: dict) -> dict:
    """Count complete adapter results without printing inventory or secrets."""
    failed = bool(result.get("error")) or (
        not result.get("query_complete") and not result.get("rows")
    )
    return {"status": "failed" if failed else "returned" if result.get("query_complete") else "partial",
            "row_count": len(result.get("rows", [])),
            "complete": result.get("query_complete", False),
            "selection_limited": bool(result.get("selection_limited")),
            "issue_codes": sorted({str(issue.get("code")) for issue in result.get("issues", [])})}


async def live(hosts: list[str], config: Path, selectors: dict[str, str], organization=None) -> dict:
    """Exercise registered adapters for resolved hosts; never create another pipeline."""
    from nerdush.bootstrap import build_container
    from nerdush.config import load_settings

    from nerdush.organization import operator_scope
    settings = load_settings(config)
    container = build_container(settings)
    with operator_scope(settings, organization):
        return await _live_scoped(hosts, selectors, container)


async def _live_scoped(hosts, selectors, container):
    checks = []
    try:
        await container.topology2.initialize()
        service = container.agent.infrastructure_service
        for host in hosts:
            identity = await container.topology2.resolve_host_identity(host)
            if identity.get("status") != "verified":
                checks.append({"host": host, "status": "failed", "issue_codes": [identity.get("error")]})
                continue
            for name, adapter in service.adapters.items():
                if not isinstance(adapter, FixedCollectorAdapter):
                    continue
                if not service.enabled(name):
                    checks.append({"host": host, "source": name, "status": "source_disabled"})
                    continue
                for collection, spec in adapter.collections.items():
                    path = f"{name}.{collection}"
                    available = await adapter.describe(collection)
                    fields = tuple(field for field in available if "identity" not in spec["fields"][field] and (
                        not adapter.operations[spec["fields"][field].get("operation", spec.get("operation"))].get("platforms")
                        or identity.get("platform_family") in adapter.operations[
                            spec["fields"][field].get("operation", spec.get("operation"))]["platforms"]))
                    if not fields:
                        continue
                    try:
                        result = await adapter.read(collection, fields, identities=[identity],
                            freshness="live", options={"Selector": selectors[path]} if path in selectors else {})
                        summary = _summarize(result)
                    except Exception as exc:  # noqa: BLE001 - continue independent audit paths
                        summary = {"status": "failed", "issue_codes": [type(exc).__name__]}
                    checks.append({"host": identity["canonical_name"], "path": path, **summary})
    finally:
        await container.redis.close()
    return {"checks": checks}


def main() -> int:
    """Keep collection, local archive inspection and live execution explicit."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.yml")
    parser.add_argument("--organization", help="Configured organization for --live")
    parser.add_argument("--live", action="store_true", help="Contact configured devices (read only)")
    parser.add_argument("--host", action="append", default=[], help="Exact host; repeat for multiple")
    parser.add_argument("--selector", action="append", default=[], metavar="SOURCE.COLLECTION=VALUE")
    parser.add_argument("--walk-archive", type=Path, help="Inspect local snmpwalk ZIP; print OID counts only")
    parser.add_argument("--all-pages", action="store_true",
                        help="Compatibility flag: current adapter results always count every retained row")
    args = parser.parse_args()
    if args.live and not args.host:
        parser.error("--live requires at least one explicit --host")
    if (args.host or args.selector or args.all_pages) and not args.live:
        parser.error("--host, --selector and --all-pages require --live")
    result = offline(args.config)
    selectors = {}
    for item in args.selector:
        path, separator, value = item.partition("=")
        if not separator or path not in result["paths"] or not value:
            parser.error("--selector requires a current SOURCE.COLLECTION=VALUE path from the offline audit")
        selectors[path] = value
    if args.walk_archive:
        result["walk_archive"] = audit_walk_archive(args.walk_archive)
    if args.live and result["ok"]:
        result.update(asyncio.run(live(args.host, args.config, selectors, args.organization)))
    print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))
    return int(not result["ok"] or any(item["status"] == "failed" for item in result.get("checks", [])))


if __name__ == "__main__":
    raise SystemExit(main())
