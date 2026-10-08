"""Acquire static facts using retained transports and fixed YAML operations.

The Ansible event collection and NETCONF parsing were adapted from the retired
discovery service. Acquisition is independent of graph registration: missing
Checkmk inventory must not prevent us from gathering a host's identity.
"""
from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import tempfile
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import yaml

from nerdush.discovery import netconf_openssh as netconf
from nerdush.discovery import snmp_tools as snmp

from .connection_inventory import ConnectionTarget
from .class_factory import factory_for

logger = logging.getLogger(__name__)


def now() -> str:
    """Timestamp an actual acquisition event in UTC."""
    return datetime.now(UTC).isoformat()


def load_standard(path: str, declaration) -> dict:
    """Validate profiles and destinations once, before any network collection."""
    document = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(document, dict) or document.get("version") != 1:
        raise ValueError("invalid graph enrichment standard")
    if set(document.get("sources", {})) != {"ansible_facts", "netconf", "snmp"}:
        raise ValueError("graph enrichment sources must be explicitly declared")
    for source, spec in document["sources"].items():
        for destination, projection in spec["projections"].items():
            owner = "network" if destination.startswith("network.") else (
                "hardware.server" if destination.startswith("hardware.server.") else destination)
            if owner not in factory_for(declaration).branch_types:
                raise ValueError(f"{source}: undeclared graph destination {destination}")
            profile = declaration.normalization["profiles"].get(projection["profile"])
            if not profile or projection["kind"] not in profile["kinds"]:
                raise ValueError(f"{source}: projection needs a matching normalization profile")
            if projection.get("mode", "record") not in {
                "record", "map", "interfaces", "rows", "modules", "chassis", "root_mount", "lldp",
            }:
                raise ValueError(f"{source}: unsupported projection mode")
            selection = projection.get("select")
            if selection is not None and (not isinstance(selection, dict)
                    or set(selection) != {"field", "values"}
                    or not isinstance(selection["field"], str)
                    or not isinstance(selection["values"], list)):
                raise ValueError(f"{source}: invalid row selection declaration")
    playbook = document["sources"]["ansible_facts"]["playbook"]
    if len(playbook) != 1 or not playbook[0].get("tasks") or any(
            set(task) - {"name", "ansible.builtin.setup"} or "ansible.builtin.setup" not in task
            for task in playbook[0]["tasks"]):
        raise ValueError("graph facts playbook only allows ansible.builtin.setup")
    return document


def resolve_inventory(settings) -> dict:
    """Use Ansible's resolver so host/group vars and child groups are respected."""
    command = [settings.ansible_inventory_binary, "-i", settings.ansible_inventory_baseline, "--list"]
    for flag, path in (("--extra-vars", settings.ansible_vault_vars_path),
                       ("--vault-password-file", settings.ansible_vault_password_file)):
        if path:
            if not Path(path).is_file():
                raise RuntimeError("configured inventory credential file does not exist")
            command.extend([flag, "@" + path if flag == "--extra-vars" else path])
    if not Path(settings.ansible_inventory_baseline).exists():
        raise RuntimeError("configured inventory baseline does not exist")
    environment = os.environ.copy()
    if settings.ansible_config_path:
        if not Path(settings.ansible_config_path).is_file():
            raise RuntimeError("configured ansible config does not exist")
        environment["ANSIBLE_CONFIG"] = settings.ansible_config_path
    result = subprocess.run(command, capture_output=True, text=True, env=environment,
                            timeout=settings.enrichment.inventory_timeout_seconds, check=False)
    # Never expose stdout, stderr or effective connection variables in errors.
    if result.returncode:
        raise RuntimeError("ansible-inventory resolution failed")
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise TypeError("ansible-inventory response is not an object")
    return value


def collect_setup(selected: list[ConnectionTarget], settings, standard: dict) -> dict[str, tuple[dict, str, bool]]:
    """Collect fixed setup facts, retaining per-host failure and capture times."""
    import ansible_runner  # type: ignore

    answers = {}
    by_locator = {target.inventory_name: target.name for target in selected}

    def event_handler(event: dict) -> bool:
        """Keep useful partial facts while withholding arbitrary event output."""
        data = event.get("event_data", {})
        name = by_locator.get(data.get("host"))
        if name:
            result = data.get("res", {})
            facts = result.get("ansible_facts")
            if isinstance(facts, dict):
                # Runner backends may omit the ansible_ namespace inside facts.
                facts = {key if key.startswith("ansible_") else "ansible_" + key: value
                         for key, value in facts.items()}
                answers[name] = (facts, now(), event.get("event") == "runner_on_ok")
        return True

    playbook = deepcopy(standard["sources"]["ansible_facts"]["playbook"])
    playbook[0]["tasks"][0]["ansible.builtin.setup"]["gather_subset"] = settings.ansible_gather_subset
    if settings.ansible_vault_vars_path:
        playbook[0]["vars_files"] = [settings.ansible_vault_vars_path]
    envvars = {"ANSIBLE_NOCOLOR": "1", "ANSIBLE_SSH_PASSWORD_MECHANISM": settings.ansible_ssh_password_mechanism}
    if settings.ansible_config_path:
        envvars["ANSIBLE_CONFIG"] = settings.ansible_config_path
    if settings.ansible_vault_password_file:
        envvars["ANSIBLE_VAULT_PASSWORD_FILE"] = settings.ansible_vault_password_file
    with tempfile.TemporaryDirectory(prefix="nerdush-graph-facts-") as directory:
        project_dir = Path(directory) / "project"
        project_dir.mkdir(mode=0o700)
        (project_dir / "facts.yml").write_text(yaml.safe_dump(playbook), encoding="utf-8")
        cmdline = ["--check", "--forks", str(settings.ansible_forks),
                   "--limit", ",".join(target.inventory_name for target in selected)]
        if settings.ansible_ssh_common_args:
            cmdline.extend(["--ssh-common-args", settings.ansible_ssh_common_args])
        ansible_runner.run(private_data_dir=directory, project_dir=str(project_dir),
                           inventory=settings.runtime_inventory_path, playbook="facts.yml",
                           cmdline=shlex.join(cmdline), event_handler=event_handler, envvars=envvars,
                           quiet=True, json_mode=True, suppress_ansible_output=True,
                           timeout=settings.ansible_facts_timeout_seconds)
    return answers


def collect_netconf(target: ConnectionTarget, settings, standard: dict) -> dict:
    """Adapt the old Junos parser to the new YAML-declared fixed RPC set."""
    connection = netconf.target_from_inventory(settings.runtime_inventory_path, target.inventory_name)
    if connection is None:
        raise RuntimeError("NETCONF target is absent from validated runtime inventory")
    if not Path(connection.private_key_file).is_file():
        raise RuntimeError("configured NETCONF key file does not exist")
    requests = tuple(netconf.NetconfRequest(**item) for item in standard["sources"]["netconf"]["requests"])
    replies = netconf.execute_netconf_requests(connection, requests,
        ssh_binary=settings.juniper_netconf_ssh_binary,
        ssh_common_args=settings.juniper_netconf_ssh_common_args,
        timeout_seconds=min(settings.juniper_netconf_timeout_seconds, settings.enrichment.host_timeout_seconds))
    system = netconf._required_reply(replies, "nerdush-system-information")
    facts = {key: value for key, value in {
        "ansible_net_hostname": netconf._first_text(system, "host-name"),
        "ansible_net_model": netconf._first_text(system, "hardware-model"),
        "ansible_net_serialnum": netconf._first_text(system, "serial-number"),
        "ansible_net_system": netconf._first_text(system, "os-name") or "Junos",
        "ansible_net_version": netconf._first_text(system, "os-version"),
    }.items() if value}
    errors = []
    coverage = {"hardware.chassis": True, "os": True}
    for message, parser, destination in (
        ("nerdush-chassis-inventory", netconf._parse_chassis_inventory, "ansible_net_chassis_inventory"),
        ("nerdush-interface-information", netconf._parse_interfaces, ""),
        ("nerdush-lldp-neighbors", netconf._parse_lldp_neighbors, "ansible_net_neighbors"),
    ):
        reply = netconf._optional_reply(replies, message, errors)
        branch = {"nerdush-chassis-inventory": "hardware.modules",
                  "nerdush-interface-information": "network", "nerdush-lldp-neighbors": "lldp"}[message]
        coverage[branch] = reply is not None
        if branch == "network":
            coverage["hardware.ports"] = reply is not None
        if reply is not None:
            value = parser(reply)
            if destination:
                facts[destination] = value
            else:
                facts.update(value)
    facts["_complete"] = not errors
    facts["_branch_complete"] = coverage
    return facts


class BoundedSnmpService(snmp.SnmpInterfaceService):
    """Reuse the legacy transport with bounded ENTITY reads and physical evidence."""

    def __init__(self, settings, standard: dict) -> None:
        """Bind the fixed MIB columns declared by the enrichment standard."""
        super().__init__(settings)
        self.standard = standard["sources"]["snmp"]

    async def _collect_inventory(self, engine, target):
        """Bound ENTITY rows, including an extra row to detect truncation."""
        values = await snmp._get(engine, target, self.settings,
            [snmp.ObjectType(snmp.ObjectIdentity(oid)) for oid in snmp.SYSTEM_OIDS.values()])
        identity = {key: snmp._snmp_value(value) for key, value in zip(snmp.SYSTEM_OIDS, values, strict=False)}
        spec = self.standard["entity"]
        rows = []
        async for oid, raw in snmp._walk_column(engine, target, self.settings,
                                                spec["root"], self.settings.snmp_tool_max_table_rows):
            index = int(oid.rsplit(".", 1)[-1])
            row = {"index": index, "description": snmp._snmp_value(raw)}
            fields = list(spec["fields"].items())
            values = await snmp._get(engine, target, self.settings, [snmp.ObjectType(snmp.ObjectIdentity(
                spec["root"].rsplit(".", 1)[0] + f".{suffix}.{index}")) for _, suffix in fields])
            row.update({key: value for (key, _), raw in zip(fields, values, strict=False)
                        if (value := snmp._snmp_value(raw)) is not None})
            rows.append(row)
        return identity, rows

    async def _collect_interfaces(self, engine, target):
        """Extend retained interface collection with MAC and actual ifType."""
        rows = await super()._collect_interfaces(engine, target)
        for row in rows:
            fields = self.standard["interface_columns"]
            values = await snmp._get(engine, target, self.settings, [snmp.ObjectType(snmp.ObjectIdentity(
                f"{oid}.{row['index']}")) for oid in fields.values()])
            for key, raw in zip(fields, values, strict=False):
                if key == "mac" and hasattr(raw, "asOctets"):
                    octets = raw.asOctets()
                    if len(octets) == 6:
                        row[key] = ":".join(f"{byte:02x}" for byte in octets)
                elif key == "interface_type":
                    row[key] = snmp._integer(raw)
        return rows

    async def collect(self, target: ConnectionTarget) -> tuple[dict, bool, list[str]]:
        """Isolate failed SNMP branches and resolve LLDP local names explicitly."""
        payload, complete, issues, coverage = {}, True, [], {}
        for operation in ("inventory", "interfaces", "neighbors"):
            try:
                if operation == "inventory":
                    answer = await self.query_inventory(host=target.name, address=target.address)
                    payload.update({key: answer[key] for key in ("system", "components") if key in answer})
                    if len(answer.get("components", [])) >= self.settings.snmp_tool_max_table_rows:
                        answer["coverage"]["complete"] = False
                elif operation == "interfaces":
                    answer = await self.query_interfaces(host=target.name, address=target.address)
                    if "interfaces" in answer:
                        payload["interfaces"] = answer["interfaces"]
                else:
                    answer = await self.query_standard(host=target.name, address=target.address, operation="neighbors")
                    if "data" in answer:
                        payload["neighbors"] = answer["data"]
                if answer.get("error"):
                    issues.append(f"snmp:{operation}:{answer['error']}")
                complete = complete and bool(answer.get("coverage", {}).get("complete"))
                coverage[operation] = bool(answer.get("coverage", {}).get("complete")) and not answer.get("error")
            except Exception as exc:  # noqa: BLE001 - isolate a bounded SNMP branch
                issues.append(f"snmp:{operation}:{type(exc).__name__}")
                complete = False
                coverage[operation] = False
        if payload.get("neighbors"):
            columns = {}
            for key in ("id", "subtype"):
                try:
                    answer = await self.query_subtree(host=target.name, address=target.address,
                        root=self.standard["lldp_local"][key], limit=self.settings.snmp_tool_max_table_rows)
                except Exception as exc:  # noqa: BLE001 - local LLDP failure must not discard other branches
                    answer = {}
                    issues.append(f"snmp:lldp_local:{key}:{type(exc).__name__}")
                if answer.get("error") or not answer.get("coverage", {}).get("complete"):
                    coverage["neighbors"] = False
                    complete = False
                columns[key] = {row["oid"].rsplit(".", 1)[-1]: row["value"] for row in answer.get("rows", [])}
            for row in payload["neighbors"]:
                number = str(row.get("local_port_number") or "")
                local_id = columns["id"].get(number)
                subtype = snmp._integer(columns["subtype"].get(number))
                if local_id is not None:
                    row["local_port_id"] = local_id
                if subtype is not None:
                    row["local_port_id_subtype"] = subtype
                if subtype == self.standard["lldp_local"]["interface_name_subtype"]:
                    row["local_interface"] = local_id
        payload["_branch_complete"] = {
            "hardware.chassis": coverage.get("inventory", False),
            "hardware.modules": coverage.get("inventory", False),
            "hardware.ports": coverage.get("interfaces", False),
            "network": coverage.get("interfaces", False), "lldp": coverage.get("neighbors", False)}
        return payload, complete and not issues, issues
