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

from nerdush.topology.card import build_host_passport, passport_fetch_contracts

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "nerdush" / "agent"
SELECTOR_REQUIRED = {
    "interface_optics", "interface_detail", "lacp", "bgp_neighbor", "route", "arp", "mac_table",
}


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
                "probes": {"snmp": {"available": family in {"snmp", "junos", "pfsense"}}},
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
    expected_snmp = {"system", "sensors", "storage", "neighbors"}
    snmp_paths = {
        "system.summary", "hardware.live", "network.interfaces", "storage.summary",
        "diagnostics.environment",
        "system.snmp", "hardware.snmp", "network.snmp_interfaces",
        "storage.snmp", "diagnostics.snmp_sensors", "network.snmp_neighbors",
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


def _summarize(result: Any) -> dict[str, Any]:
    payload = result.get("result", result) if isinstance(result, dict) else result
    if not isinstance(payload, dict):
        return {"status": "returned", "value_type": type(payload).__name__}
    if payload.get("error") or result.get("error"):
        return {"status": "failed", "error": payload.get("error") or result.get("error")}
    coverage = payload.get("coverage") or {}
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


async def live(
    hosts: list[str], config: Path, selectors: dict[str, str]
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
                            else "selector"
                        ] = selectors[path]
                    try:
                        describe_tool(container.agent, name)
                        outcome = await invoke_tool(container.agent, name, arguments)
                        summary = _summarize(outcome)
                    except Exception as exc:  # noqa: BLE001 - audit all paths
                        summary = {"status": "failed", "error": type(exc).__name__}
                    checks.append({"host": canonical, "path": path, "tool": name, **summary})
    finally:
        await container.redis.close()
    return {"checks": checks}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Contact configured devices (read only)")
    parser.add_argument("--host", action="append", default=[], help="Exact host; repeat for multiple")
    parser.add_argument(
        "--selector", action="append", default=[], metavar="PATH=VALUE",
        help="Exact selector for one guarded path, e.g. junos.diagnostics.interface_optics=xe-0/0/1",
    )
    parser.add_argument("--config", type=Path, default=ROOT / "config.yml")
    args = parser.parse_args()
    if args.live and not args.host:
        parser.error("--live requires at least one explicit --host")
    if args.host and not args.live:
        parser.error("--host requires --live")
    if args.selector and not args.live:
        parser.error("--selector requires --live")
    selectors: dict[str, str] = {}
    for item in args.selector:
        path, separator, value = item.partition("=")
        if not separator or not path or not value:
            parser.error("--selector requires PATH=VALUE")
        selectors[path] = value
    result = offline()
    if args.live and result["ok"]:
        result.update(asyncio.run(live(args.host, args.config, selectors)))
    print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))
    return 0 if result["ok"] and not any(
        item.get("status") == "failed" for item in result.get("checks", [])
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
