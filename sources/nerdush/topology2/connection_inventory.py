"""Build the runtime connection inventory before collecting hardware facts.

Adapted from discovery.inventory and the historical pre_facts/final pipeline.
Candidates are operator declarations from Checkmk and the Git baseline; this
transient connection plan is independent of physical graph registration.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path

from nerdush.discovery import probes as transports
from nerdush.discovery.inventory import inventory_lock
from nerdush.discovery.snmp_text import decode_snmp_text

from .build import classify
from .enrichment_projection import get_path


@dataclass(slots=True)
class ConnectionTarget:
    """One permitted candidate, before any hardware identity is available."""

    name: str
    inventory_name: str
    address: str
    variables: dict
    row: dict
    monitored: bool
    method: str = "unclassified"
    platform: str = "unknown"
    criticality: str = "unmonitored"
    groups: set[str] = field(default_factory=set)
    probes: dict = field(default_factory=dict)


@dataclass(slots=True)
class ConnectionInventory:
    """A generation-bound target plan and its non-secret diagnostics."""

    targets: list[ConnectionTarget]
    generation: str
    failures: dict = field(default_factory=dict)
    inventory_path: str | None = None
    retired: set[str] = field(default_factory=set)


def baseline_overrides(path: str, policy: dict) -> tuple[dict, set[str], dict]:
    """Preserve disabled INI records and allowed operator host overrides."""
    if not Path(path).is_file() or Path(path).suffix in {".yml", ".yaml", ".json"}:
        return {}, set(), {}
    hosts, disabled, group, memberships = {}, set(), "", {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            group = line[1:-1]
            continue
        commented = line.startswith(("#", ";"))
        try:
            tokens = shlex.split(line[1:].strip() if commented else line, comments=True)
        except ValueError:
            continue
        if not tokens or "=" in tokens[0] or group.endswith((":vars", ":children")):
            continue
        name = tokens[0]
        if commented:
            disabled.add(name.casefold())
            continue
        variables = {key: value for token in tokens[1:] if "=" in token
                     for key, value in [token.split("=", 1)] if key in policy["connection_variables"]}
        if group == "pfsense":
            variables["nerdush_platform"] = "pfsense"
        hosts.setdefault(name, {}).update(variables)
        if group:
            memberships.setdefault(name, set()).add(group)
    return hosts, disabled, memberships


def inventory_memberships(inventory: dict) -> dict[str, set[str]]:
    """Expand Ansible child groups without losing inherited memberships."""
    result = {}

    def members(group, seen=frozenset()):
        """Resolve one group, stopping inventory cycles."""
        if group in seen:
            return set()
        spec = inventory.get(group, {})
        found = set(spec.get("hosts", []))
        for child in spec.get("children", []):
            found.update(members(child, seen | {group}))
        return found

    for group in inventory:
        if group != "_meta":
            for name in members(group):
                result.setdefault(name, set()).add(group)
    return result


def candidates(raw, resolved: dict, settings, standard: dict, generation: str) -> ConnectionInventory:
    """Join active baseline declarations to connectable Checkmk candidates."""
    policy = standard["inventory"]
    overrides, disabled, declared_groups = baseline_overrides(settings.ansible_inventory_baseline, policy)
    retired = {name.strip().casefold() for name in getattr(settings.enrichment, "retired_hosts", ()) if name.strip()}
    disabled.update(retired)
    effective = resolved.get("_meta", {}).get("hostvars", {})
    memberships = inventory_memberships(resolved)
    for name, groups in declared_groups.items():
        memberships.setdefault(name, set()).update(groups)
    baseline = {name: {**effective.get(name, {}), **overrides.get(name, {})}
                for name in set(effective) | set(memberships) | set(overrides)}
    for locator, platform in getattr(settings, "inventory_platforms", {}).items():
        # Exact names/addresses only: pf1, pf01 and any FQDN remain distinct.
        row_address = str(raw.hosts.get(locator, {}).get("address") or "").casefold()
        matches = [name for name, values in baseline.items()
                   if name.casefold() == locator.casefold()
                   or str(values.get("ansible_host") or "").casefold() == locator.casefold()
                   or row_address and str(values.get("ansible_host") or "").casefold() == row_address]
        for name in matches or [locator]:
            baseline.setdefault(name, {})["nerdush_platform"] = platform
            memberships.setdefault(name, set()).add(platform)
    plan = ConnectionInventory([], generation, retired=retired)
    used, blocked = set(), set()
    for locator, variables in sorted(baseline.items()):
        if locator.casefold() in disabled:
            blocked.add(locator.casefold())
            continue
        explicit_address = str(variables.get("ansible_host") or "").strip()
        address = explicit_address or locator
        matches = {name for name, row in raw.hosts.items()
                   if name.casefold() == locator.casefold() or (address and
                       str(row.get("address") or "").casefold() == address.casefold())}
        if len(matches) > 1:
            plan.failures[f"inventory:{locator}"] = "ambiguous name/address mapping"
            blocked.update(name.casefold() for name in matches)
            continue
        name = next(iter(matches), locator)
        if name.casefold() in disabled:
            blocked.add(name.casefold())
            continue
        if name in used:
            plan.targets = [target for target in plan.targets if target.name != name]
            plan.failures[f"inventory:{name}"] = "multiple baseline declarations map to one candidate"
            blocked.add(name.casefold())
            continue
        used.add(name)
        if not matches and not settings.enrichment.include_inventory_hosts:
            continue
        row = raw.hosts.get(name, {})
        address = explicit_address or str(row.get("address") or "").strip() or locator
        if address in policy["excluded_addresses"]:
            continue
        values = {key: value for key, value in variables.items() if key in policy["connection_variables"]}
        values["ansible_host"] = address
        if classify(raw.inventory.get(name), row.get("labels", {}))[2] == "virtual":
            values.setdefault("nerdush_virtual_machine", "true")
        plan.targets.append(ConnectionTarget(name, locator, address, values, row, bool(matches),
            platform=classify(raw.inventory.get(name), row.get("labels", {}))[0],
            groups=set(memberships.get(locator, ()))))
    for name, row in sorted(raw.hosts.items()):
        address = str(row.get("address") or "").strip()
        if name in used or name.casefold() in disabled | blocked or address in policy["excluded_addresses"]:
            continue
        values = {"ansible_host": address}
        if classify(raw.inventory.get(name), row.get("labels", {}))[2] == "virtual":
            values["nerdush_virtual_machine"] = "true"
        plan.targets.append(ConnectionTarget(name, name, address, values, row, True,
            platform=classify(raw.inventory.get(name), row.get("labels", {}))[0]))
    plan.targets = [target for target in plan.targets if target.name.casefold() not in blocked]
    return plan


def classify_target(target: ConnectionTarget, standard: dict) -> None:
    """Apply YAML access rules; permission and access method remain separate."""
    policy = standard["inventory"]
    evidence = {"variables": target.variables, "labels": target.row.get("labels", {}),
                "probes": target.probes, "inventory_platform": target.platform}
    method = "unclassified"
    for rule in policy["access_rules"]:
        for path in rule["fields"]:
            observed = decode_snmp_text(get_path(evidence, path, "")).casefold()
            for expected, selected in rule["values"].items():
                expected = str(expected).casefold()
                if (rule["match"] == "equals" and observed == expected or
                    rule["match"] == "contains" and expected in observed or
                    rule["match"] == "oid_prefix" and (observed == expected or observed.startswith(expected + "."))):
                    method = selected
                    break
            if method != "unclassified":
                break
        if method != "unclassified":
            break
    if method == "unclassified":
        method = next((group for group in policy["method_parents"] if group in target.groups), method)
    target.method = method
    target.platform = policy["platform_by_method"].get(method, target.platform)
    target.criticality = str(target.row.get("labels", {}).get("cmk/criticality") or policy["default_criticality"])
    for override in policy["connection_overrides"]:
        if re.fullmatch(override["name_pattern"], target.inventory_name):
            target.variables.update(override["variables"])


async def probe_targets(plan: ConnectionInventory, settings, standard: dict) -> None:
    """Reuse bounded discovery probes on declared candidates, before facts."""
    semaphore = asyncio.Semaphore(settings.service_probe_concurrency)
    from .collector_registry import CollectorRegistry
    registry = CollectorRegistry(standard)
    probes = [probe for source, spec in registry.sources.items() if registry.enabled(source, settings)
              for probe in spec.get("probes", []) if getattr(settings, probe["enabled_setting"])]
    engine = transports.SnmpEngine() if any(probe["protocol"] == "snmp" for probe in probes) else None

    async def one(target):
        """Keep one host's probe failure from removing its inventory entry."""
        try:
            ipaddress.ip_address(target.address)
        except ValueError:
            classify_target(target, standard)
            return
        async with semaphore:
            calls = {}
            for probe in probes:
                protocol = probe["protocol"]
                if protocol == "snmp":
                    calls[probe["name"]] = transports.probe_snmp_host(target.address, host=target.name,
                        settings=settings, engine=engine, timeout_seconds=settings.service_probe_timeout_seconds,
                        retries=settings.snmp_probe_retries)
                elif protocol == "agent":
                    calls[probe["name"]] = transports._probe_checkmk_agent(target.address,
                        port=getattr(settings, probe["port_setting"]), timeout_seconds=settings.service_probe_timeout_seconds,
                        max_bytes=getattr(settings, probe["max_bytes_setting"]))
                elif protocol == "tcp":
                    calls[probe["name"]] = transports._probe_tcp_port(target.address,
                        port=getattr(settings, probe["port_setting"]), timeout_seconds=settings.service_probe_timeout_seconds)
            results = await asyncio.gather(*calls.values(), return_exceptions=True)
            target.probes = {key: value if isinstance(value, dict) else {"available": False}
                             for key, value in zip(calls, results, strict=True)}
            classify_target(target, standard)
    try:
        if settings.service_probes_enabled:
            await asyncio.gather(*(one(target) for target in plan.targets))
        else:
            for target in plan.targets:
                classify_target(target, standard)
    finally:
        if engine is not None:
            engine.close_dispatcher()


def render(plan: ConnectionInventory, settings, standard: dict) -> str:
    """Produce the same managed/method/criticality layout as the old inventory."""
    policy = standard["inventory"]
    groups = {policy["permission_group"]: []}
    for target in plan.targets:
        groups[policy["permission_group"]].append(target)
        method = target.method
        while method in policy["method_parents"]:
            groups.setdefault(method, []).append(target)
            method = policy["method_parents"][method]
        groups.setdefault(target.criticality, []).append(target)
        if target.method == "junos" and settings.juniper_netconf_enabled:
            variables = {**target.variables, "ansible_user": settings.juniper_netconf_user,
                         "ansible_port": settings.juniper_netconf_port,
                         "ansible_private_key_file": settings.juniper_netconf_private_key_file}
            # Explicit NETCONF group values retain their operator overrides.
            if "juniper_netconf" in target.groups:
                variables.update(target.variables)
            groups.setdefault("juniper_netconf", []).append(replace(target, variables=variables))
    lines = ["# Generated by Nerdush AI. DO NOT EDIT.", f"# topology_generation={plan.generation}",
             "# Connection overrides: Git inventory baseline.", ""]
    for name, members in sorted(groups.items(), key=lambda item: (item[0] != policy["permission_group"], item[0])):
        if not re.fullmatch(r"[\w.-]+", name):
            raise ValueError("invalid inventory group name")
        lines.append(f"[{name}]")
        for target in sorted(members, key=lambda item: item.inventory_name):
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", target.inventory_name):
                raise ValueError("invalid inventory host name")
            if any("\n" in str(value) or "\r" in str(value) for value in target.variables.values()):
                raise ValueError("invalid multiline inventory variable")
            variables = " ".join(f"{key}={shlex.quote(str(value))}" for key, value in sorted(target.variables.items())
                                 if key in policy["connection_variables"])
            lines.append(f"{target.inventory_name} {variables}".rstrip())
        lines.append("")
    lines.extend(["[all:children]", *groups, ""])
    return "\n".join(lines)


def stage_validated(content: str, settings) -> str:
    """Validate an immutable generation file without replacing public inventory.

    Source collectors and pinned graph callers keep using this private file
    even when another generation becomes the current public inventory.
    """
    output = Path(settings.runtime_inventory_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=".ansible-inventory-", dir=output.parent))
    staged = directory / "ansible-hosts"
    try:
        descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        result = subprocess.run([settings.ansible_inventory_binary, "-i", str(staged), "--list"],
            capture_output=True, text=True, timeout=settings.enrichment.inventory_timeout_seconds, check=False)
        if result.returncode or not isinstance(json.loads(result.stdout), dict):
            raise RuntimeError("generated connection inventory validation failed")
        return str(staged)
    except BaseException:
        shutil.rmtree(directory)
        raise


def discard_staged(path: str | None) -> None:
    """Remove only a private staged generation owned by this module."""
    if not path:
        return
    staged = Path(path)
    if staged.name != "ansible-hosts" or not staged.parent.name.startswith(".ansible-inventory-"):
        raise ValueError("not a private staged connection inventory")
    shutil.rmtree(staged.parent, ignore_errors=True)


def promote_staged(path: str, settings) -> None:
    """Publish a validated generation while retaining its pinned private file.

    This short synchronous commit is called alongside the resident reference
    swap. Validation and collection have already completed before this point.
    """
    staged, output = Path(path), Path(settings.runtime_inventory_path)
    with inventory_lock(settings.inventory_lock_path):
        descriptor, name = tempfile.mkstemp(prefix=".ansible-hosts-", dir=output.parent)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream, staged.open("rb") as source:
                shutil.copyfileobj(source, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)


def write_validated(content: str, settings) -> None:
    """Validate and publish for compatibility callers without a pinned graph."""
    staged = stage_validated(content, settings)
    try:
        promote_staged(staged, settings)
    finally:
        discard_staged(staged)
