#!/usr/bin/env python3
"""Collect full source evidence for manual topology repair via the bot container.

On the Docker host:
    python3 dump_graph_sources.py --container nerdush-ai --output /opt/nerdush

Creates exactly four nerdush-{check_mk,ansible_facts,snmp,netconf}-TIMESTAMP.json files.
Use --in-container for direct collection. --config and --bot-dir are container
paths. --request-timeout overrides per-request timeouts without editing config.

Each file starts at root.hosts[asset:sha256:...], with the same host keys in all
four files. A single shared locator registry assigns stable IDs by canonical
host name, independently of hardware identity, success or source. These are
diagnostic export IDs, not a rewrite/import of the resident topology graph.
Hardware, storage, network, OS and monitoring branches contain source data.
Unknown fields, original files, XML, binary OIDs and partial responses are also
embedded without truncation. No ZIPs or sidecar files are produced.
Checkmk exports all advertised columns of current topology/monitoring tables.
It reads the inventory already stored by Checkmk; it does not trigger inventory.
Ansible runs complete setup facts (including configured Windows targets).
SNMP walks the agent's entire accessible ISO tree (1) without a row/interface cap.
NETCONF preserves full wire replies, including hello and partial timeout output,
and attempts generic state/config, detailed Junos hardware/network operations.
Unsupported RPCs and failed protocols are reported, never replaced with defaults.
Protocols use the bot's settings, auth selection, framing and existing transports.
Timeouts and target credentials still determine the available coverage.
Connection secrets are not printed or exported from the Ansible inventory.
Source replies, including device configuration, are kept in private JSON files.
Exit 1 indicates failures/partial coverage; successfully obtained data is retained.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import importlib
import ipaddress
import json
import logging
import math
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET

SOURCES = ("checkmk", "ansible_facts", "snmp", "netconf")
TABLES = ("hosts", "services", "hostgroups", "servicegroups", "contactgroups",
          "contacts", "comments", "downtimes", "timeperiods", "status")
OPERATIONS = (
    "system", "chassis", "alarms", "environment", "routing_engine", "storage",
    "interfaces", "lldp", "lacp", "bgp_summary", "ospf_neighbors", "isis_adjacencies",
    "route_summary", "vlans", "uptime", "fpc", "bfd_sessions", "ospf_interfaces",
    "ospf_overview", "ipv6_neighbors", "ldp_neighbors", "security_zones",
)
EXTRA_RPCS = {
    "interfaces_detail": "<get-interface-information><detail/></get-interface-information>",
    "interfaces_extensive": "<get-interface-information><extensive/></get-interface-information>",
    "lldp_detail": "<get-lldp-neighbors-information><detail/></get-lldp-neighbors-information>",
    "bgp_neighbors": "<get-bgp-neighbor-information/>",
    "routes": "<get-route-information/>",
    "arp": "<get-arp-table-information><no-resolve/></get-arp-table-information>",
    "mac_table": "<get-ethernet-switching-table-information/>",
    "virtual_chassis": "<get-virtual-chassis-information/>",
    "committed_config": '<get-configuration database="committed"/>',
}


def now() -> str:
    """Timestamp an actual request, result or archive in UTC."""
    return datetime.now(UTC).isoformat()


def dump_name(source: str, run_id: str) -> str:
    """Name the four standalone source JSON documents for the same run."""
    label = "check_mk" if source == "checkmk" else source
    return f"nerdush-{label}-{run_id}.json"


def bot_modules(bot_dir: Path | None):
    """Locate the installed/bind-mounted bot without changing its working tree."""
    roots = ([bot_dir] if bot_dir else []) + [
        Path.cwd(), Path("/opt/nerdush/bot"), Path("/opt/nerdush"),
        Path("/app"), Path("/usr/src/app"),
    ]
    for root in roots:
        for candidate in (root / "sources", root):
            if (candidate / "nerdush" / "config.py").is_file():
                sys.path.insert(0, str(candidate))
                return importlib.import_module("nerdush.config")
    return importlib.import_module("nerdush.config")


def write_json(path: Path, payload) -> None:
    """Persist complete responses without field or length filtering."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)


async def live_wire(reader, lines: list[str], directory: Path):
    """Use bot socat settings/fixed16 framing; save bytes before validation/timeouts."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "request.lql").write_text("\n".join(lines), encoding="utf-8")
    process = await asyncio.create_subprocess_exec(
        reader.socat_binary, "-t", str(reader.socat_close_timeout_seconds),
        "-T", str(reader.socat_inactivity_timeout_seconds), "-", f"UNIX-CONNECT:{reader.socket_path}",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

    async def drain(pipe, output):
        """Persist all pipe chunks without a byte cap, including partial replies."""
        with output.open("wb") as stream:
            while chunk := await pipe.read(65536):
                stream.write(chunk)

    drains = [asyncio.create_task(drain(process.stdout, directory / "stdout.livestatus")),
              asyncio.create_task(drain(process.stderr, directory / "stderr.txt"))]
    try:
        process.stdin.write("\n".join(lines).encode("utf-8"))
        await process.stdin.drain()
        process.stdin.close()
        await asyncio.wait_for(process.wait(), reader.timeout_seconds)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        await asyncio.gather(*drains)
    if process.returncode:
        raise RuntimeError("socat request failed")
    output = (directory / "stdout.livestatus").read_bytes()
    if len(output) < 16:
        raise RuntimeError("incomplete Livestatus header")
    status, length = map(int, output[:16].decode("ascii").strip().split())
    if status != 200 or length < 0 or len(output[16:]) != length:
        raise RuntimeError("Livestatus response framing/status failed")
    return json.loads(output[16:])


async def live_rows(reader, table: str, columns: list[str], directory: Path) -> list[dict]:
    """Use the bot's socat/framing transport with no row or response-byte cap."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table) or any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in columns):
        raise ValueError("invalid Livestatus table/column identifier")
    lines = [f"GET {table}", f"Columns: {' '.join(columns)}", "OutputFormat: json",
             "ResponseHeader: fixed16", f"Timelimit: {math.ceil(reader.timeout_seconds)}", "", ""]
    rows = await live_wire(reader, lines, directory / uuid4().hex)
    return [dict(zip(columns, row, strict=True)) for row in rows]


async def collect_checkmk(settings, root: Path, report: dict, request_timeout):
    """Discover all advertised fields; retain raw and parsed mk_inventory trees."""
    from nerdush.topology2.livestatus import LivestatusReader
    from nerdush.topology2.sources import RawData

    reader = LivestatusReader(settings.checkmk.livestatus_socket,
        timeout_seconds=request_timeout or settings.checkmk.query_timeout_seconds,
        max_concurrent=settings.checkmk.max_concurrent_queries)
    raw = RawData()
    report["tables"] = {}
    columns = await live_rows(reader, "columns", ["name", "table", "type", "description"], root / "wire/columns")
    write_json(root / "columns.json", columns)
    for table in TABLES:
        fields = list(dict.fromkeys(row["name"] for row in columns if row.get("table") == table))
        if not fields:
            report["tables"][table] = {"state": "not_advertised"}
            continue
        status = {"state": "ok", "columns": fields, "errors": {}}
        report["tables"][table] = status
        try:
            rows = await live_rows(reader, table, fields, root / "wire" / table)
        except Exception as exc:  # noqa: BLE001 - recover readable columns
            status.update(state="partial", full_query_error=type(exc).__name__)
            keys = ["host_name", "description"] if table == "services" else ["name"]
            keys = [key for key in keys if key in fields]
            if not keys:
                status.update(state="failed", error_type=type(exc).__name__)
                continue
            rows_by_key = {}
            for column in fields:
                selected = list(dict.fromkeys([*keys, column]))
                try:
                    part = await live_rows(reader, table, selected, root / "wire" / table)
                    write_json(root / "column_responses" / table / f"{column}.json", part)
                    for row in part:
                        identity = tuple(str(row[key]) for key in keys)
                        rows_by_key.setdefault(identity, {}).update(row)
                except Exception as field_error:  # noqa: BLE001 - isolate unsupported fields
                    status["errors"][column] = type(field_error).__name__
            rows = list(rows_by_key.values())
            if not rows:
                status["state"] = "failed"
            elif not status["errors"]:
                status["state"] = "recovered"
        write_json(root / "tables" / f"{table}.json", rows)
        status["rows"] = len(rows)
        print(f"  Checkmk {table}: {len(rows)} rows, {len(fields)} columns", flush=True)
        if table == "hosts":
            raw.hosts = {str(row["name"]): row for row in rows if row.get("name")}
            report["hosts"] = []
            for index, (name, row) in enumerate(raw.hosts.items()):
                folder = f"hosts/{index:06d}"
                item = {"name": name, "path": folder, "inventory_state": "absent"}
                report["hosts"].append(item)
                inventory = row.get("mk_inventory")
                if inventory is not None:
                    target = root / folder
                    target.mkdir(parents=True, exist_ok=True)
                    if isinstance(inventory, str):
                        (target / "mk_inventory.txt").write_text(inventory, encoding="utf-8")
                    try:
                        value = json.loads(inventory) if isinstance(inventory, str) and inventory else inventory
                        if isinstance(value, dict):
                            raw.inventory[name] = value
                            write_json(target / "inventory.json", value)
                            item["inventory_state"] = "ok"
                        elif inventory:
                            item["inventory_state"] = "invalid_shape"
                    except ValueError:
                        item["inventory_state"] = "invalid_json"
    report["scope"] = "all advertised columns of current topology/monitoring tables; stored mk_inventory"
    return raw


@dataclass
class Target:
    """A connection locator, independent of graph identity and registration."""
    name: str
    address: str
    variables: dict
    method: str
    groups: set = field(default_factory=set)
    checkmk_names: list = field(default_factory=list)
    folder: str = ""

    def public(self) -> dict:
        """Export routing evidence without inventory credentials or other vars."""
        return {"name": self.name, "address": self.address, "method": self.method,
                "groups": sorted(self.groups), "checkmk_names": self.checkmk_names,
                "path": self.folder}


def prepare_targets(raw, resolved, topology, standard) -> list[Target]:
    """Keep declared locators even when aliases/identities are ambiguous."""
    from nerdush.topology2 import connection_inventory as connections
    from nerdush.topology2.build import classify

    overrides, disabled, declared = connections.baseline_overrides(
        topology.ansible_inventory_baseline, standard["inventory"])
    members = connections.inventory_memberships(resolved)
    effective = resolved.get("_meta", {}).get("hostvars", {})
    baseline = set(effective) | set(members) | set(overrides)
    targets = []
    excluded = set(standard["inventory"]["excluded_addresses"])
    baseline_addresses = {}
    checkmk_addresses = {}
    for name in baseline:
        variables = {**effective.get(name, {}), **overrides.get(name, {})}
        address = str(variables.get("ansible_host") or raw.hosts.get(name, {}).get("address") or name).strip()
        baseline_addresses.setdefault(address, []).append(name)
    for name, row in raw.hosts.items():
        checkmk_addresses.setdefault(str(row.get("address") or "").strip(), []).append(name)
    matched = {}
    for name in baseline:
        exact = [host for host in raw.hosts if host.casefold() == name.casefold()]
        address = next(key for key, names in baseline_addresses.items() if name in names)
        # An address links aliases only when both inventories have one owner.
        # Shared/NAT addresses never merge distinct hosts or suppress a locator.
        matched[name] = exact or (checkmk_addresses.get(address, [])
            if len(baseline_addresses[address]) == 1 and len(checkmk_addresses.get(address, [])) == 1 else [])
    covered = {host for names in matched.values() for host in names}
    for name in sorted(baseline | set(raw.hosts)):
        if name.casefold() in disabled:
            continue
        variables = {**effective.get(name, {}), **overrides.get(name, {})}
        row = raw.hosts.get(name, {})
        address = str(variables.get("ansible_host") or row.get("address") or name).strip()
        if address in excluded:
            continue
        if name not in baseline and name in covered:
            continue
        names = matched.get(name, [name] if name in raw.hosts else [])
        if not row and len(names) == 1:
            row = raw.hosts[names[0]]
        groups = set(members.get(name, ())) | set(declared.get(name, ()))
        variables["ansible_host"] = address
        candidate = connections.ConnectionTarget(name, name, address, variables, row, bool(names),
            platform=classify(raw.inventory.get(names[0]) if len(names) == 1 else None,
                              row.get("labels", {}))[0], groups=groups)
        connections.classify_target(candidate, standard)
        if candidate.method == "unclassified" and groups & {"juniper_netconf", "juniper"}:
            candidate.method = "junos"
        targets.append(Target(name, address, candidate.variables, candidate.method, groups, names))
    for index, target in enumerate(targets):
        target.folder = f"hosts/{index:06d}"
    return targets


class AssetCatalog:
    """Assign export IDs once, reusing explicit/unique locator alias matches."""

    def __init__(self, raw, targets, reports):
        """Include failed/unqueried hosts and never depend on UUID/MAC availability."""
        groups = []
        for target in targets:
            groups.append(set([target.name, *target.checkmk_names]))
        groups.extend({name} for name in raw.hosts)
        groups.extend({item["name"]} for report in reports.values()
                      for item in report.get("hosts", []) if item.get("name"))
        components = []
        for names in groups:
            tokens = {name.casefold() for name in names}
            overlaps = [part for part in components if tokens & {name.casefold() for name in part}]
            for part in overlaps:
                names |= part
                components.remove(part)
            components.append(names)
        self.by_name = {}
        self.hosts = {}
        for names in sorted(components, key=lambda part: sorted(part)[0]):
            checkmk = sorted(names & set(raw.hosts))
            canonical = (checkmk or sorted(names))[0]
            asset = "asset:sha256:" + hashlib.sha256(
                ("nerdush-source-dump:v1:" + canonical.casefold()).encode("utf-8")).hexdigest()
            addresses = {str(raw.hosts[name].get("address") or "") for name in checkmk}
            addresses.update(target.address for target in targets if target.name in names)
            self.hosts[asset] = {"name": canonical, "aliases": sorted(names - {canonical}),
                                 "addresses": sorted(addresses - {""})}
            for name in names:
                self.by_name[name.casefold()] = asset

    def asset(self, name):
        """Resolve a known locator without fuzzy matching or address guessing."""
        return self.by_name[name.casefold()]


def read_json(path: Path, default=None):
    """Read a staged response; the original bytes are retained separately."""
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default


def branch(host: dict, path: str) -> dict:
    """Create a nested destination without flattening source leaf values."""
    value = host
    for key in path.split("."):
        value = value.setdefault(key, {})
    return value


def capture_file(path: Path) -> dict:
    """Embed exact bytes as UTF-8 or base64, with a hash for lossless recovery."""
    data = path.read_bytes()
    result = {"size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    try:
        result.update(encoding="utf-8", text=data.decode("utf-8"))
    except UnicodeDecodeError:
        result.update(encoding="base64", base64=base64.b64encode(data).decode("ascii"))
    return result


def xml_tree(element: ET.Element) -> dict:
    """Preserve namespaced tags, attributes, mixed text and repeated-child order."""
    result = {"tag": element.tag, "attributes": dict(element.attrib),
              "text": element.text, "tail": element.tail, "children": {}}
    order = []
    for child in element:
        children = result["children"].setdefault(child.tag, [])
        order.append({"tag": child.tag, "index": len(children)})
        children.append(xml_tree(child))
    result["child_order"] = order
    return result


def inventory_tree(value):
    """Turn Checkmk Nodes into natural branches, retaining every other property."""
    if isinstance(value, list):
        return [inventory_tree(item) for item in value]
    if not isinstance(value, dict):
        return value
    # Keep ordinary dictionaries untouched in shape; unfold only inventory Nodes.
    result = {key: inventory_tree(item) for key, item in value.items() if key != "Nodes"}
    nodes = value.get("Nodes")
    if isinstance(nodes, dict):
        for key, item in nodes.items():
            if key in result:
                result.setdefault("_nodes", {})[key] = inventory_tree(item)
            else:
                result[key] = inventory_tree(item)
    elif "Nodes" in value:
        result["Nodes"] = inventory_tree(nodes)
    return result


def place_inventory(host, inventory):
    """Expose complete Checkmk subtrees, including unsupported source branches."""
    for key, value in inventory_tree(inventory).items():
        destination = key if key in {"hardware", "storage", "network", "os"} else "extensions.checkmk.inventory"
        if destination == key:
            branch(host, destination)["inventory"] = value
        else:
            branch(host, destination)[key] = value


def fact_path(name, value):
    """Group complete Ansible values by topic; unknown names remain available."""
    key = name.removeprefix("ansible_")
    if isinstance(value, dict) and any(field in value for field in ("macaddress", "ipv4", "ipv6", "device")):
        if "type" in value or "macaddress" in value:
            return f"network.interfaces.{key}"
    if key.startswith(("processor", "architecture", "machine")):
        return "hardware.cpu.facts"
    if key.startswith(("mem", "swap")):
        return "hardware.memory.facts"
    if key in {"devices", "device_links"}:
        return "hardware.disks.facts"
    if key.startswith(("bios", "board", "chassis", "product", "system_vendor", "form_factor")):
        return "hardware.server.facts"
    if key.startswith(("mount", "lvm", "zfs", "iscsi", "fibre_channel")):
        return "storage.facts"
    if key.startswith(("interface", "default_ipv", "all_ipv", "dns", "hostname", "fqdn", "domain", "nodename")):
        return "network.facts"
    if key.startswith(("distribution", "os_family", "kernel", "pkg_mgr", "service_mgr", "python", "selinux", "apparmor", "lsb")):
        return "os.facts"
    if key.startswith("virtualization"):
        return "virtualization.facts"
    return "extensions.ansible_facts.facts"


def place_facts(host, facts):
    """Retain original fact names and values with no schema whitelist or cap."""
    for key, value in facts.items():
        branch(host, fact_path(key, value))[key] = value


def oid_path(oid):
    """Route familiar MIB families; retain the full OID in every leaf record."""
    families = (
        ("1.3.6.1.2.1.31", "network.interfaces.if_mib"),
        ("1.3.6.1.2.1.2", "network.interfaces.if_mib"),
        ("1.0.8802.1.1.2", "network.lldp"),
        ("1.3.6.1.2.1.17", "network.bridges"),
        ("1.3.6.1.2.1.4", "network.ip"),
        ("1.3.6.1.2.1.47", "hardware.entity"),
        ("1.3.6.1.2.1.99", "hardware.sensors"),
        ("1.3.6.1.2.1.25.2", "storage.host_resources"),
        ("1.3.6.1.2.1.25.3", "hardware.host_resources"),
        ("1.3.6.1.2.1.25", "os.host_resources"),
        ("1.3.6.1.2.1.1", "os.system"),
        ("1.3.6.1.4.1", "extensions.snmp.enterprises"),
    )
    for prefix, path in families:
        if oid == prefix or oid.startswith(prefix + "."):
            return path
    return "extensions.snmp.other"


def place_oids(host, path):
    """Nest all OID components; keep duplicate observations instead of overwriting."""
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                host["collection"].setdefault("packing_issues", []).append("invalid OID line retained in evidence.files")
                continue
            value = branch(host, oid_path(row["oid"])).setdefault("oids", {})
            for component in row["oid"].split("."):
                value = value.setdefault(component, {})
            value.setdefault("observations", []).append(row)


def operation_path(name):
    """Place full NETCONF replies by topic without reducing their XML fields."""
    if name.startswith("interfaces") or name.startswith("interface_optics"):
        return "network.interfaces.operations"
    if name.startswith("lldp"):
        return "network.lldp.operations"
    if name in {"chassis", "fpc", "virtual_chassis", "environment", "alarms"}:
        return "hardware.operations"
    if name == "storage":
        return "storage.operations"
    if name in {"system", "uptime", "routing_engine"}:
        return "os.operations"
    if name in {"running_config", "committed_config"}:
        return "configuration.operations"
    if name in {"get"} or name.startswith("extra_"):
        return "extensions.netconf.operations"
    return "network.operations"


def place_netconf(host, directory, item):
    """Include each RPC status and complete structured reply plus original wire files."""
    for name, status in item.get("operations", {}).items():
        operation = {"collection": status}
        request = read_json(directory / name / "request.json")
        if request is not None:
            operation["request"] = request
        for kind in ("reply", "hello"):
            path = directory / name / f"{kind}.xml"
            if path.is_file():
                try:
                    operation[kind] = xml_tree(ET.parse(path).getroot())
                except (ET.ParseError, RecursionError):
                    operation.setdefault("packing_issues", []).append(f"{kind} XML retained in evidence.files")
        branch(host, operation_path(name))[name] = operation


def source_tree(directory, report, catalog):
    """Build a standalone topology-style document with a common host key set."""
    hosts = {asset: {**identity, "hardware": {}, "storage": {}, "network": {},
                     "os": {}, "services": {}, "extensions": {},
                     "collection": {"state": "not_collected"}, "evidence": {"files": {}}}
             for asset, identity in catalog.hosts.items()}
    root = {"hosts": hosts, "collection": report, "source_evidence": {"files": {}}}
    folder_owners = {}
    source = report["source"]
    for item in report.get("hosts", []):
        if not item.get("name"):
            continue
        host = hosts[catalog.asset(item["name"])]
        host["collection"].setdefault("attempts", []).append(item)
        host["collection"]["state"] = item.get("state", item.get("inventory_state", "ok"))
        if item.get("path"):
            folder_owners[item["path"]] = host
            path = directory / item["path"]
            if source == "ansible_facts":
                place_facts(host, read_json(path / "facts.json", {}))
            elif source == "snmp":
                place_oids(host, path / "oids.jsonl")
            elif source == "netconf":
                place_netconf(host, path, item)
    if source == "checkmk":
        for row in read_json(directory / "tables/hosts.json", []):
            if not row.get("name"):
                continue
            host = hosts[catalog.asset(row["name"])]
            branch(host, "monitoring").setdefault("hosts", []).append(row)
            host["collection"]["state"] = "ok"
            inventory = row.get("mk_inventory")
            try:
                inventory = json.loads(inventory) if isinstance(inventory, str) else inventory
                if isinstance(inventory, dict):
                    place_inventory(host, inventory)
            except ValueError:
                host["collection"]["inventory_state"] = "invalid_json"
        for row in read_json(directory / "tables/services.json", []):
            name = row.get("host_name")
            if name and name.casefold() in catalog.by_name:
                host = hosts[catalog.asset(name)]
                host["services"].setdefault(str(row.get("description", "")), []).append(row)
        root["monitoring"] = {path.stem: read_json(path) for path in sorted((directory / "tables").glob("*.json"))
                              if path.stem not in {"hosts", "services"}}
    # Every staging file is embedded exactly once, even files from failed/unknown
    # requests; nothing relies on a surviving temporary directory or sidecar.
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(directory).as_posix()
        owner = next((host for folder, host in folder_owners.items()
                      if relative.startswith(folder + "/")), None)
        files = owner["evidence"]["files"] if owner is not None else root["source_evidence"]["files"]
        files[relative] = capture_file(path)
    return {"root": root}


def pack(directory, output, report, catalog):
    """Atomically publish one private JSON; all metadata and bytes are inside it."""
    payload = source_tree(directory, report, catalog)
    descriptor, staged = tempfile.mkstemp(prefix=".source-json-", dir=output.parent)
    os.close(descriptor)
    try:
        write_json(Path(staged), payload)
        os.replace(staged, output)
    finally:
        Path(staged).unlink(missing_ok=True)


def facts_inventory(targets: list[Target], directory: Path) -> Path:
    """Keep effective host vars and group membership in a private YAML inventory."""
    import yaml

    children = {}
    hosts = {}
    for target in targets:
        hosts[target.name] = target.variables
        groups = target.groups - {"all", "ungrouped", "_meta"}
        groups.add("dump_windows" if target.method == "windows" or
                   target.variables.get("ansible_connection") in {"winrm", "psrp"} else "dump_unix")
        for group in groups:
            children.setdefault(group, {"hosts": {}})["hosts"][target.name] = {}
    path = directory / "inventory.yml"
    path.write_text(yaml.safe_dump({"all": {"hosts": hosts, "children": children}}, sort_keys=True), encoding="utf-8")
    return path


def collect_ansible(topology, targets, root: Path, report: dict, request_timeout):
    """Save unfiltered setup responses/events, including partial facts on failure."""
    import ansible_runner
    import yaml

    selected = [target for target in targets if target.method not in {"snmp", "junos"} and
                target.variables.get("ansible_connection") not in {"network_cli", "netconf", "httpapi"}]
    report["excluded_targets"] = [target.public() for target in targets if target not in selected]
    states = {target.name: {**target.public(), "state": "not_returned"} for target in selected}
    report["hosts"] = list(states.values())
    report["gather_subset"] = ["all"]
    if not selected:
        report["state"] = "no_targets"
        return
    with tempfile.TemporaryDirectory(prefix="nerdush-raw-facts-") as temporary:
        directory = Path(temporary)
        project = directory / "project"
        project.mkdir()
        inventory = facts_inventory(selected, directory)
        playbook = []
        for group, module in (("dump_unix", "ansible.builtin.setup"),
                              ("dump_windows", "ansible.windows.setup")):
            task = {"name": "Collect complete source facts", module: {
                "gather_subset": ["all"],
                "gather_timeout": math.ceil(request_timeout or topology.ansible_facts_timeout_seconds),
            }}
            play = {"name": "Collect raw facts", "hosts": group, "gather_facts": False,
                    "check_mode": True, "tasks": [task]}
            if topology.ansible_vault_vars_path:
                play["vars_files"] = [topology.ansible_vault_vars_path]
            playbook.append(play)
        (project / "facts.yml").write_text(yaml.safe_dump(playbook), encoding="utf-8")
        env = {"ANSIBLE_NOCOLOR": "1", "ANSIBLE_SSH_PASSWORD_MECHANISM": topology.ansible_ssh_password_mechanism}
        if topology.ansible_config_path:
            env["ANSIBLE_CONFIG"] = topology.ansible_config_path
        if topology.ansible_vault_password_file:
            env["ANSIBLE_VAULT_PASSWORD_FILE"] = topology.ansible_vault_password_file

        def event_handler(event):
            """Write original event/result/fact dictionaries before any normalization."""
            data = event.get("event_data", {})
            name = data.get("host")
            state = states.get(name)
            if state is None or "res" not in data:
                return True
            target_dir = root / state["path"]
            target_dir.mkdir(parents=True, exist_ok=True)
            with (target_dir / "events.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False) + "\n")
            result = data["res"]
            write_json(target_dir / "result.json", result)
            if isinstance(result.get("ansible_facts"), dict):
                write_json(target_dir / "facts.json", result["ansible_facts"])
                state["fact_count"] = len(result["ansible_facts"])
            kind = event.get("event")
            if kind in {"runner_on_ok", "runner_on_failed", "runner_on_unreachable"}:
                state.update(state="ok" if kind == "runner_on_ok" and not result.get("failed") else "failed",
                             event=kind, collected_at=now())
            return True

        command = ["--check", "--forks", str(topology.ansible_forks)]
        if topology.ansible_ssh_common_args:
            command.extend(["--ssh-common-args", topology.ansible_ssh_common_args])
        runner = ansible_runner.run(private_data_dir=str(directory), project_dir=str(project),
            inventory=str(inventory), playbook="facts.yml", cmdline=shlex.join(command),
            event_handler=event_handler, envvars=env, quiet=True, json_mode=True,
            suppress_ansible_output=True, timeout=topology.ansible_facts_timeout_seconds)
        report["runner"] = {"status": runner.status, "rc": runner.rc}


def snmp_value(oid: str, value) -> dict:
    """Keep the ASN.1 type, complete rendering and original binary octets."""
    row = {"oid": oid, "type": type(value).__name__, "value": value.prettyPrint()}
    if hasattr(value, "asOctets"):
        octets = value.asOctets()
        row.update(hex=octets.hex(), base64=base64.b64encode(octets).decode("ascii"))
    elif type(value).__name__ in {"Integer", "Integer32", "Counter32", "Counter64", "Gauge32", "Unsigned32", "TimeTicks"}:
        row["integer"] = int(value)
    return row


async def collect_snmp(topology, targets, root: Path, report: dict, request_timeout):
    """Stream the full accessible ISO MIB view; retain rows before transport failure."""
    from nerdush.discovery import snmp_tools as snmp

    settings = topology.model_copy(update={"snmp_tool_timeout_seconds": request_timeout}) if request_timeout else topology
    semaphore = asyncio.Semaphore(settings.snmp_tool_global_concurrency)
    report.update(scope="agent-accessible ISO subtree 1; no row/interface/host-duration cap", hosts=[])

    async def one(target):
        """Collect one declared endpoint with the bot's per-host SNMP auth policy."""
        state = {**target.public(), "state": "collecting", "root": "1", "rows": 0, "started_at": now()}
        report["hosts"].append(state)
        async with semaphore:
            engine = None
            token = None
            auth = None
            try:
                auth_host = target.checkmk_names[0] if len(target.checkmk_names) == 1 else target.name
                auth = snmp.select_snmp_auth(settings, auth_host)
                state["auth_host"] = auth_host
                token = snmp._QUERY_AUTH.set((settings, auth))
                engine = snmp.SnmpEngine()
                try:
                    address = str(ipaddress.ip_address(target.address))
                except ValueError:
                    candidates = await asyncio.to_thread(socket.getaddrinfo, target.address, auth.port,
                                                         socket.AF_UNSPEC, socket.SOCK_DGRAM)
                    address = candidates[0][4][0]
                state.update(resolved_address=address, version=auth.version)
                transport_class = snmp.Udp6TransportTarget if ":" in address else snmp.UdpTransportTarget
                transport = await transport_class.create((address, auth.port),
                    timeout=settings.snmp_tool_timeout_seconds, retries=settings.snmp_tool_retries)
                directory = root / target.folder
                directory.mkdir(parents=True, exist_ok=True)
                previous = (1,)
                with (directory / "oids.jsonl").open("w", encoding="utf-8") as stream:
                    async for oid, value in snmp._walk_column(engine, transport, settings, "1", None):
                        if type(value).__name__ == "EndOfMibView":
                            break
                        current = tuple(map(int, oid.split(".")))
                        if current <= previous:
                            raise RuntimeError("non-increasing SNMP OID")
                        stream.write(json.dumps(snmp_value(oid, value), ensure_ascii=False) + "\n")
                        state["rows"] += 1
                        state["last_oid"] = oid
                        previous = current
                state["state"] = "ok" if state["rows"] else "empty"
            except Exception as exc:  # noqa: BLE001 - keep previously streamed rows
                state.update(state="partial" if state["rows"] else "failed", error_type=type(exc).__name__,
                             error=snmp.safe_snmp_error(str(exc), auth.community if auth else ""))
            finally:
                state["finished_at"] = now()
                if engine is not None:
                    engine.close_dispatcher()
                if token is not None:
                    snmp._QUERY_AUTH.reset(token)
            print(f"  SNMP {target.name}: {state['state']}, {state['rows']} OIDs", flush=True)
    await asyncio.gather(*(one(target) for target in targets))


def netconf_requests(extra: list[str]):
    """Build a broad read-only RPC set; configuration/state reads are unfiltered."""
    from nerdush.discovery.netconf_openssh import NetconfRequest
    from nerdush.discovery.netconf_tools import build_diagnostic_request

    requests = {"get": NetconfRequest("raw-get", "<get/>"),
                "running_config": NetconfRequest("raw-running-config", "<get-config><source><running/></source></get-config>")}
    requests.update((name, build_diagnostic_request(name)) for name in OPERATIONS)
    requests.update((name, NetconfRequest(f"raw-{name}", body)) for name, body in EXTRA_RPCS.items())
    for tag in extra:
        requests[f"extra_{tag}"] = build_diagnostic_request("operational_rpc", selector=tag)
    return requests


def netconf_exchange(connection, request, topology, directory: Path, request_timeout) -> tuple[dict, ET.Element | None]:
    """Reuse bot SSH/framing, preserving complete/partial wire output before parsing."""
    from nerdush.discovery import netconf_openssh as netconf

    directory.mkdir(parents=True, exist_ok=True)
    body = f'<rpc xmlns="{netconf.NETCONF_BASE_NAMESPACE}" message-id="{request.message_id}">{request.body}</rpc>'
    payload = netconf.NETCONF_DELIMITER.join((netconf.CLIENT_HELLO, body, netconf.CLOSE_SESSION_RPC, ""))
    timeout = request_timeout or max(topology.juniper_netconf_timeout_seconds,
                                    topology.enrichment.host_timeout_seconds)
    state = {"state": "collecting", "started_at": now(), "rpc": request.body}
    stdout, stderr = b"", b""
    reply = None
    try:
        completed = subprocess.run(netconf._ssh_command(connection,
            ssh_binary=topology.juniper_netconf_ssh_binary,
            ssh_common_args=topology.juniper_netconf_ssh_common_args),
            input=payload.encode("utf-8"), capture_output=True, check=False, timeout=timeout)
        stdout, stderr = completed.stdout, completed.stderr
        state["ssh_rc"] = completed.returncode
        messages = netconf._netconf_messages(stdout.decode("utf-8"))
        hello = next((item for item in messages if netconf._root_name(item) == "hello"), None)
        state["hello_received"] = hello is not None
        if hello is not None:
            (directory / "hello.xml").write_bytes(ET.tostring(hello, encoding="utf-8", xml_declaration=True))
        reply = next((item for item in messages if netconf._root_name(item) == "rpc-reply" and
                      item.attrib.get("message-id") == request.message_id), None)
        if reply is not None:
            (directory / "reply.xml").write_bytes(ET.tostring(reply, encoding="utf-8", xml_declaration=True))
            errors = [item for item in reply.iter() if netconf._root_name(item) == "rpc-error"]
            state["state"] = "rpc_error" if errors else "ok"
            state["error_tags"] = [netconf._first_text(item, "error-tag") for item in errors]
        else:
            state["state"] = "failed"
        if completed.returncode or hello is None:
            state["state"] = "partial" if reply is not None else "failed"
    except subprocess.TimeoutExpired as exc:
        stdout, stderr = exc.stdout or b"", exc.stderr or b""
        state.update(state="partial" if stdout else "failed", error_type="TimeoutExpired")
    except Exception as exc:  # noqa: BLE001 - save wire data even when XML is malformed
        state.update(state="partial" if stdout else "failed", error_type=type(exc).__name__)
    finally:
        (directory / "stdout.netconf").write_bytes(stdout)
        if stderr:
            (directory / "stderr.txt").write_bytes(stderr)
        state["finished_at"] = now()
        write_json(directory / "request.json", {"message_id": request.message_id, "body": request.body})
    return state, reply


async def collect_netconf(topology, targets, root: Path, report: dict, request_timeout, extra):
    """Try every locator; isolate each RPC, discover per-interface optics reads."""
    from nerdush.discovery import netconf_openssh as netconf
    from nerdush.discovery.netconf_tools import build_diagnostic_request

    requests = netconf_requests(extra)
    report.update(scope="full XML/wire state/config and hardware/network RPCs; no projection", hosts=[])
    semaphore = asyncio.Semaphore(topology.juniper_netconf_discovery_concurrency)

    async def one(target):
        """Keep successful replies when later operations fail or are unsupported."""
        state = {**target.public(), "state": "collecting", "operations": {}, "requested_operations": list(requests)}
        report["hosts"].append(state)
        explicit = "juniper_netconf" in target.groups or target.variables.get("ansible_connection") == "netconf"
        variables = target.variables if explicit else {}
        connection = netconf.NetconfTarget(target.name, target.address,
            variables.get("ansible_user", topology.juniper_netconf_user),
            int(variables.get("ansible_port", topology.juniper_netconf_port)),
            variables.get("ansible_private_key_file", topology.juniper_netconf_private_key_file))
        interfaces = set()
        async with semaphore:
            for name, request in requests.items():
                result, reply = await asyncio.to_thread(netconf_exchange, connection, request, topology,
                    root / target.folder / name, request_timeout)
                state["operations"][name] = result
                if result["state"] == "failed" and name == "get" and not result.get("hello_received"):
                    state["not_attempted_after_transport_failure"] = list(requests)[1:]
                    break
                if reply is not None and name.startswith("interfaces"):
                    for interface in netconf._elements(reply, "physical-interface"):
                        interface_name = netconf._direct_text(interface, "name")
                        if interface_name:
                            interfaces.add(interface_name)
            for index, name in enumerate(sorted(interfaces)):
                key = f"interface_optics_{index:06d}"
                try:
                    request = build_diagnostic_request("interface_optics", selector=name)
                    result, _ = await asyncio.to_thread(netconf_exchange, connection, request, topology,
                        root / target.folder / key, request_timeout)
                    result["interface"] = name
                    state["operations"][key] = result
                except Exception as exc:  # noqa: BLE001 - one interface cannot discard a host
                    state["operations"][key] = {"state": "failed", "interface": name, "error_type": type(exc).__name__}
        values = [item["state"] for item in state["operations"].values()]
        state["state"] = "ok" if values and all(value == "ok" for value in values) else (
            "partial" if any(value in {"ok", "partial", "rpc_error"} for value in values) else "failed")
        print(f"  NETCONF {target.name}: {state['state']}, {len(values)} RPCs", flush=True)
    async def isolated(target):
        """Keep an invalid locator or one unexpected host error from cancelling peers."""
        try:
            await one(target)
        except Exception as exc:  # noqa: BLE001 - preserve host isolation
            state = next(item for item in report["hosts"] if item["name"] == target.name)
            state.update(state="partial" if state["operations"] else "failed", error_type=type(exc).__name__)

    await asyncio.gather(*(isolated(target) for target in targets))


async def collect_all(args) -> int:
    """Collect four sources, then publish four JSONs using one shared ID registry."""
    config = bot_modules(args.bot_dir)
    settings = config.load_settings(args.config)
    import yaml
    from nerdush import __version__
    from nerdush.topology2.enrichment_collectors import resolve_inventory
    from nerdush.topology2.sources import RawData

    topology = settings.topology
    if topology.enrichment is None:
        raise ValueError("topology.enrichment configuration is required")
    standard = yaml.safe_load(Path(topology.enrichment.standard_file).read_text(encoding="utf-8"))
    args.output.mkdir(parents=True, exist_ok=True)
    os.umask(0o077)
    bootstrap = RawData()
    targets = []
    target_error = None
    failed = False
    reports = {}
    with tempfile.TemporaryDirectory(prefix="nerdush-raw-sources-") as temporary:
        for source in SOURCES:
            print(f"Collecting raw {source} ...", flush=True)
            root = Path(temporary) / source
            root.mkdir()
            report = {"format": "nerdush-source-tree-v2", "version": __version__, "source": source,
                      "run_id": args.run_id, "started_at": now(), "state": "ok",
                      "identity_policy": "shared canonical locator name; export IDs independent of hardware identity",
                      "schema_note": "lossless diagnostic tree in topology2 style; not a resident graph import"}
            reports[source] = report
            try:
                if source == "checkmk":
                    bootstrap = await collect_checkmk(settings, root, report, args.request_timeout)
                else:
                    if source == "ansible_facts":
                        try:
                            resolved = await asyncio.to_thread(resolve_inventory, topology)
                        except Exception as exc:  # noqa: BLE001 - still try Checkmk-only locators
                            resolved = {}
                            target_error = type(exc).__name__
                        try:
                            targets = prepare_targets(bootstrap, resolved, topology, standard)
                        except Exception as exc:  # noqa: BLE001 - retain Checkmk endpoints on baseline failure
                            target_error = type(exc).__name__
                            targets = [Target(name, str(row.get("address") or name), {}, "unclassified",
                                       checkmk_names=[name], folder=f"hosts/{index:06d}")
                                       for index, (name, row) in enumerate(sorted(bootstrap.hosts.items()))]
                    if target_error:
                        report["baseline_resolution_error"] = target_error
                    if source == "ansible_facts":
                        await asyncio.to_thread(collect_ansible, topology, targets, root, report, args.request_timeout)
                    elif source == "snmp":
                        await collect_snmp(topology, targets, root, report, args.request_timeout)
                    else:
                        await collect_netconf(topology, targets, root, report, args.request_timeout, args.netconf_rpc)
                host_states = [item.get("state", "ok") for item in report.get("hosts", [])]
                table_states = [item["state"] for item in report.get("tables", {}).values()]
                if report["state"] == "ok" and (target_error or
                        report.get("runner", {}).get("rc", 0) != 0 or
                        any(state not in {"ok", "empty"} for state in host_states) or
                        any(state not in {"ok", "recovered", "not_advertised"} for state in table_states)):
                    report["state"] = "partial"
                if not report.get("hosts") and source != "checkmk":
                    report["state"] = "no_targets"
            except Exception as exc:  # noqa: BLE001 - retain partial files and continue
                report.update(state="partial" if any(root.rglob("*")) else "failed", error_type=type(exc).__name__)
            if source == "checkmk":
                # A later table can fail after the hosts response was saved.
                # Recover those actual locators instead of losing the bootstrap.
                for row in read_json(root / "tables/hosts.json", []):
                    if row.get("name"):
                        bootstrap.hosts[row["name"]] = row
                for row in read_json(root / "tables/services.json", []):
                    if row.get("host_name"):
                        bootstrap.hosts.setdefault(row["host_name"], {"name": row["host_name"]})
                for name, row in bootstrap.hosts.items():
                    try:
                        inventory = row.get("mk_inventory")
                        inventory = json.loads(inventory) if isinstance(inventory, str) else inventory
                        if isinstance(inventory, dict):
                            bootstrap.inventory[name] = inventory
                    except ValueError:
                        pass  # Invalid originals remain in the saved host response.
            report["finished_at"] = now()
            failed |= report["state"] != "ok"
        catalog = AssetCatalog(bootstrap, targets, reports)
        for source in SOURCES:
            output = args.output / dump_name(source, args.run_id)
            pack(Path(temporary) / source, output, reports[source], catalog)
            print(f"Saved {source}: {reports[source]['state']}; {len(catalog.hosts)} assets; {output}", flush=True)
    return int(failed)


def through_container(args) -> int:
    """Run via docker exec; validate and atomically copy four JSONs to the host."""
    args.output.mkdir(parents=True, exist_ok=True)
    remote = f"/tmp/nerdush-raw-sources-{args.run_id}"
    command = ["docker", "exec", "-i", args.container, "python3", "-",
               "--in-container", "--output", remote, "--run-id", args.run_id]
    for flag, value in (("--config", args.config), ("--bot-dir", args.bot_dir),
                        ("--request-timeout", args.request_timeout)):
        if value is not None:
            command.extend([flag, str(value)])
    for tag in args.netconf_rpc:
        command.extend(["--netconf-rpc", tag])
    completed = subprocess.run(command, input=Path(__file__).read_bytes(), check=False)
    failed = completed.returncode != 0
    copied = 0
    common_assets = None
    for source in SOURCES:
        name = dump_name(source, args.run_id)
        descriptor, staged = tempfile.mkstemp(prefix=".raw-dump-", dir=args.output)
        os.close(descriptor)
        try:
            result = subprocess.run(["docker", "cp", f"{args.container}:{remote}/{name}", staged], check=False)
            if result.returncode:
                failed = True
                continue
            document = read_json(Path(staged))
            tree = document["root"]
            if tree["collection"]["source"] != source or tree["collection"]["run_id"] != args.run_id:
                raise ValueError("copied source/run does not match requested export")
            assets = set(tree["hosts"])
            if common_assets is not None and assets != common_assets:
                raise ValueError("source JSONs do not share the same asset registry")
            common_assets = assets
            os.chmod(staged, 0o600)
            os.replace(staged, args.output / name)
            copied += 1
            print(f"Saved on host: {args.output / name}", flush=True)
        finally:
            Path(staged).unlink(missing_ok=True)
    if copied == len(SOURCES):
        subprocess.run(["docker", "exec", args.container, "python3", "-c",
                        "import shutil,sys; shutil.rmtree(sys.argv[1])", remote], check=False)
    else:
        print(f"Copied {copied}/4 JSON files; remaining files are at {args.container}:{remote}", file=sys.stderr)
    return int(failed)


def main(argv=None) -> int:
    """Expose host/container execution and explicit request-timeout/RPC overrides."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--container", default="nerdush-ai", help="running Docker container")
    parser.add_argument("--output", type=Path, default=Path("/opt/nerdush"), help="host output directory")
    parser.add_argument("--config", type=Path, help="bot config.yml inside the container")
    parser.add_argument("--bot-dir", type=Path, help="bot checkout/sources directory inside the container")
    parser.add_argument("--in-container", action="store_true", help="collect directly in current environment")
    parser.add_argument("--request-timeout", type=float, help="per-request seconds; source config is used by default")
    parser.add_argument("--netconf-rpc", action="append", default=[], metavar="GET_INFORMATION_TAG",
                        help="additional guarded read-only Junos RPC tag; may be repeated")
    parser.add_argument("--run-id", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.request_timeout is not None and (not math.isfinite(args.request_timeout) or args.request_timeout <= 0):
        parser.error("request timeout must be finite and positive")
    args.run_id = args.run_id or f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.run_id):
        parser.error("invalid run id")
    logging.basicConfig(level=logging.ERROR)
    try:
        return asyncio.run(collect_all(args)) if args.in_container else through_container(args)
    except (OSError, RuntimeError, ValueError, TypeError, ImportError) as exc:
        print(f"Source collection failed: {type(exc).__name__}; check container, bot path and configuration", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
