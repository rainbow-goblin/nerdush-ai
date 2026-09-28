#!/usr/bin/env python3
"""Audit passport paths; optionally exercise live collectors on explicit hosts.

Offline: PYTHONPATH=sources python sources/scripts/audit_collection_paths.py
Live:    PYTHONPATH=sources python sources/scripts/audit_collection_paths.py --live --host ex4550-01

Live mode runs read-only collectors and prints coverage/row counts, never raw
SNMP data or secrets. It requires access to the configured runtime and devices.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from nerdush.topology.card import build_host_passport, passport_fetch_contracts

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "nerdush" / "agent"
SELECTOR_REQUIRED = {
    "interface_optics", "interface_detail", "lacp", "bgp_neighbor", "route", "arp", "mac_table",
    "operational_rpc", "snmp_subtree",
}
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


def registered_tool_names() -> set[str]:
    """Read the declared internal name set without loading external services."""
    module = ast.parse((AGENT / "tools.py").read_text(encoding="utf-8"))
    for statement in module.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "INTERNAL_RUNTIME_TOOL_NAMES"
            for target in statement.targets
        ):
            return set(ast.literal_eval(statement.value.args[0]))
    raise RuntimeError("internal runtime tool catalog not found")


def literal_set(path: Path, name: str) -> set[str]:
    """Read a constant tuple/frozenset from the actual collector source."""
    for statement in ast.parse(path.read_text(encoding="utf-8")).body:
        if not isinstance(statement, ast.Assign) or not any(
            isinstance(target, ast.Name) and target.id == name
            for target in statement.targets
        ):
            continue
        value = statement.value
        return set(ast.literal_eval(value.args[0] if isinstance(value, ast.Call) else value))
    raise RuntimeError(f"{name} not found in {path}")


# Produce literal mapping keys for this module's workflow.
def literal_mapping_keys(path: Path, name: str) -> set[str]:
    for statement in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in statement.targets
        ):
            return set(ast.literal_eval(statement.value))
    raise RuntimeError(f"{name} not found in {path}")


# Produce implemented tool names for this module's workflow.
def implemented_tool_names() -> set[str]:
    names: set[str] = set()
    for source in AGENT.glob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                isinstance(decorator, ast.Name) and decorator.id == "tool"
                for decorator in node.decorator_list
            ):
                names.add(node.name)
    return names


# Produce offline for this module's workflow.
def offline() -> dict[str, Any]:
    declared, implemented = registered_tool_names(), implemented_tool_names()
    families: dict[str, Any] = {}
    errors: list[str] = []
    for family in ("linux", "freebsd", "junos", "pfsense", "snmp", "windows", "unclassified"):
        host = f"audit-{family}"
        passport = build_host_passport({
            "name": host, "type": "host", "id": f"host:{host}",
            "attributes": {
                "nerdush": {"platform": family},
                "probes": {"snmp": {"available": family in {"snmp", "junos", "pfsense", "freebsd", "linux"}}},
            },
        })
        contracts = passport_fetch_contracts(passport)
        families[family] = sorted(contracts)
        for path, contract in contracts.items():
            for candidate in contract.get("candidates") or []:
                name = candidate.get("tool")
                if name not in declared or name not in implemented:
                    errors.append(f"{family}:{path} -> {name}: absent runtime collector")
                if candidate.get("arguments", {}).get("host") not in (None, host):
                    errors.append(f"{family}:{path} -> {name}: host mismatch")
    junos_paths = set(families["junos"])
    declared_operations = literal_set(ROOT / "nerdush" / "discovery" / "netconf_tools.py", "DIAGNOSTIC_OPERATIONS")
    advertised_operations = {
        "system", "chassis", "interfaces", "interface_detail", "config",
    } | {
        path.rsplit(".", 1)[-1]
        for path in junos_paths if path.startswith("junos.diagnostics.")
    }
    for missing in sorted(declared_operations - advertised_operations):
        errors.append(f"junos operation {missing} has no passport path")
    for extra in sorted(advertised_operations - declared_operations):
        errors.append(f"junos passport operation {extra} has no NETCONF implementation")
    profiles = literal_mapping_keys(ROOT / "nerdush" / "discovery" / "snmp_tools.py", "SNMP_PROFILES")
    expected_subtrees = {f"diagnostics.snmp_mib_{profile}" for profile in profiles | {"vendor"}}
    expected_subtrees.add("diagnostics.snmp_subtree")
    for family in ("junos", "linux", "freebsd", "snmp", "pfsense"):
        for missing in sorted(expected_subtrees - set(families[family])):
            errors.append(f"{family} SNMP subtree {missing} has no passport path")
    expected_snmp = {"system", "sensors", "storage", "neighbors", "vlan_names", "mac_table"}
    snmp_paths = {
        "system.summary", "hardware.live", "network.interfaces", "storage.summary",
        "diagnostics.environment",
        "system.snmp", "hardware.snmp", "network.snmp_interfaces",
        "storage.snmp", "diagnostics.snmp_sensors", "network.snmp_neighbors",
        "diagnostics.snmp_vlan_names", "diagnostics.snmp_mac_table",
        "diagnostics.vlan_names", "diagnostics.mac_table",
    }
    for missing in sorted(snmp_paths - set(families["snmp"])):
        errors.append(f"SNMP capability {missing} has no passport path")
    snmp_passport = build_host_passport({
        "name": "audit-snmp", "type": "host", "id": "host:audit-snmp",
        "attributes": {"nerdush": {"platform": "snmp"}},
    })
    actual_snmp = {
        candidate.get("arguments", {}).get("operation")
        for contract in passport_fetch_contracts(snmp_passport).values()
        for candidate in contract.get("candidates") or []
        if candidate.get("tool") == "get_snmp_standard"
    }
    for missing in sorted(expected_snmp - actual_snmp):
        errors.append(f"SNMP operation {missing} has no passport path")
    return {"ok": not errors, "families": families, "errors": errors}


# Produce summarize for this module's workflow.
def _summarize(result: Any) -> dict[str, Any]:
    payload = result.get("result", result) if isinstance(result, dict) else result
    if not isinstance(payload, dict):
        return {"status": "returned", "value_type": type(payload).__name__}
    if payload.get("error") or result.get("error"):
        return {"status": "failed", "error": payload.get("error") or result.get("error")}
    coverage = payload.get("coverage") or {}
    if isinstance(coverage, dict) and coverage.get("supported") is False:
        return {"status": "unsupported", "source": payload.get("source"), "coverage": coverage}
    source_data = payload.get("data")
    data_truncated = (
        isinstance(source_data, dict) and source_data.get("truncated") is True
    )
    return {
        "status": "partial" if data_truncated or (
            isinstance(coverage, dict) and coverage.get("complete") is False
        ) else "returned",
        "source": payload.get("source"),
        "component_count": payload.get("component_count"),
        "interface_count": payload.get("interface_count"),
        "row_count": payload.get("row_count"),
        "truncated": data_truncated,
        "coverage": coverage if isinstance(coverage, dict) else {},
    }


# Produce live for this module's workflow.
async def live(
    hosts: list[str], config: Path, selectors: dict[str, str], *, all_pages: bool = False,
) -> dict[str, Any]:
    from nerdush.bootstrap import build_container
    from nerdush.config import load_settings
    from nerdush.tool_cli import describe_tool, invoke_tool

    container = build_container(load_settings(config))
    checks: list[dict[str, Any]] = []
    try:
        for host in hosts:
            identity = await container.topology_repository.resolve_host_identity(host)
            if identity.get("status") != "verified":
                checks.append({"host": host, "status": "unverified_identity"})
                continue
            canonical = identity["canonical_name"]
            passport = await container.topology_repository.host_card(canonical)
            if not isinstance(passport, dict):
                checks.append({"host": canonical, "status": "passport_unavailable"})
                continue
            for path, contract in sorted(passport_fetch_contracts(passport).items()):
                for candidate in contract.get("candidates") or []:
                    name = candidate.get("tool")
                    arguments = dict(candidate.get("arguments") or {})
                    selected_operation = arguments.get("diagnostic") or path.rsplit(".", 1)[-1]
                    if selected_operation in SELECTOR_REQUIRED and path not in selectors:
                        checks.append({"host": canonical, "path": path, "status": "selector_required"})
                        continue
                    if path in selectors:
                        if selected_operation not in SELECTOR_REQUIRED:
                            checks.append({"host": canonical, "path": path, "status": "selector_not_applicable"})
                            continue
                        arguments[
                            "interface" if selected_operation == "interface_detail"
                            else "root" if selected_operation == "snmp_subtree"
                            else "selector"
                        ] = selectors[path]
                    try:
                        describe_tool(container.agent, name)
                        outcome = await invoke_tool(container.agent, name, arguments)
                        summary = _summarize(outcome)
                        if all_pages and name == "get_snmp_subtree" and summary["status"] in {"partial", "returned"}:
                            seen: set[str] = set()
                            pages = 1
                            row_count = summary.get("row_count") or 0
                            payload = outcome.get("result", outcome) if isinstance(outcome, dict) else {}
                            cursor = payload.get("next_cursor") if isinstance(payload, dict) else None
                            while cursor:
                                if cursor in seen:
                                    raise RuntimeError("SNMP subtree cursor did not advance")
                                seen.add(cursor)
                                next_page = await invoke_tool(
                                    container.agent, name, {**arguments, "cursor": cursor}
                                )
                                summary = _summarize(next_page)
                                if summary["status"] == "failed":
                                    break
                                pages += 1
                                row_count += summary.get("row_count") or 0
                                payload = next_page.get("result", next_page) if isinstance(next_page, dict) else {}
                                cursor = payload.get("next_cursor") if isinstance(payload, dict) else None
                            summary["pages"] = pages
                            summary["row_count_total"] = row_count
                    except Exception as exc:  # noqa: BLE001 - audit all paths
                        summary = {"status": "failed", "error": type(exc).__name__}
                    checks.append({"host": canonical, "path": path, "tool": name, **summary})
    finally:
        await container.redis.close()
    return {"checks": checks}


# Run the command-line entry point for this module.
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Contact configured devices (read only)")
    parser.add_argument("--host", action="append", default=[], help="Exact host; repeat for multiple")
    parser.add_argument(
        "--selector", action="append", default=[], metavar="PATH=VALUE",
        help="Exact selector for one guarded path, e.g. junos.diagnostics.interface_optics=xe-0/0/1",
    )
    parser.add_argument("--config", type=Path, default=ROOT / "config.yml")
    parser.add_argument(
        "--walk-archive", type=Path,
        help="Analyze exported snmpwalk ZIP locally; print OID counts only",
    )
    parser.add_argument(
        "--all-pages", action="store_true",
        help="in live mode, follow every SNMP subtree next_cursor until complete",
    )
    args = parser.parse_args()
    if args.live and not args.host:
        parser.error("--live requires at least one explicit --host")
    if args.host and not args.live:
        parser.error("--host requires --live")
    if args.selector and not args.live:
        parser.error("--selector requires --live")
    if args.all_pages and not args.live:
        parser.error("--all-pages requires --live")
    selectors: dict[str, str] = {}
    for item in args.selector:
        path, separator, value = item.partition("=")
        if not separator or not path or not value:
            parser.error("--selector requires PATH=VALUE")
        selectors[path] = value
    result = offline()
    if args.walk_archive:
        result["walk_archive"] = audit_walk_archive(args.walk_archive)
    if args.live and result["ok"]:
        result.update(asyncio.run(live(args.host, args.config, selectors, all_pages=args.all_pages)))
    print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))
    return 0 if result["ok"] and not any(
        item.get("status") == "failed" for item in result.get("checks", [])
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
