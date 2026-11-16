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
from time import monotonic

import yaml

from nerdush.discovery import netconf_openssh as netconf
from nerdush.discovery import snmp_tools as snmp
from nerdush.discovery.acquisition_errors import safe_detail, transport_reason
from nerdush.discovery.pci import gpu_inventory

from .class_factory import factory_for
from .connection_inventory import ConnectionTarget

logger = logging.getLogger(__name__)


class SetupAnswers(dict):
    """Retain per-host transport outcomes alongside successful setup tuples."""

    def __init__(self):
        super().__init__()
        self.failures = {}


def now() -> str:
    """Timestamp an actual acquisition event in UTC."""
    return datetime.now(UTC).isoformat()


def load_standard(path: str, declaration) -> dict:
    """Validate profiles and destinations once, before any network collection."""
    document = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(document, dict) or document.get("version") != 2:
        raise ValueError("invalid graph enrichment standard")
    if not isinstance(document.get("sources"), dict) or not document["sources"]:
        raise ValueError("graph enrichment sources must be explicitly declared")
    from .collector_registry import CollectorRegistry
    CollectorRegistry(document)
    for source, spec in document["sources"].items():
        if spec["phase"] == "domain":
            root = declaration.kinds["Snapshot"]["fields"].get(spec["root"], {})
            kind = declaration.kinds.get(root.get("type"), {})
            acquisition = kind.get("acquisition_field")
            if (not acquisition or acquisition not in kind.get("fields", {})
                    or spec["projections"] or root.get("runtime")):
                raise ValueError(f"{source}: domain collector requires an acquisition-aware canonical root")
        for destination, projection in spec["projections"].items():
            owner = "network" if destination.startswith("network.") else (
                "hardware.server" if destination.startswith("hardware.server.") else destination)
            if owner not in factory_for(declaration).branch_types:
                raise ValueError(f"{source}: undeclared graph destination {destination}")
            profile = declaration.normalization["profiles"].get(projection["profile"])
            if not profile or projection["kind"] not in profile["kinds"]:
                raise ValueError(f"{source}: projection needs a matching normalization profile")
            if projection.get("mode", "record") not in {
                "record", "map", "devices", "interfaces", "rows", "list", "modules", "chassis", "root_mount", "lldp",
            }:
                raise ValueError(f"{source}: unsupported projection mode")
            if "scope" in projection and projection["scope"] != "branch":
                raise ValueError(f"{source}: unsupported projection scope")
            if "distinct_keys" in projection and (type(projection["distinct_keys"]) is not bool
                    or projection.get("mode") not in {"rows", "map", "devices", "modules", "interfaces"}):
                raise ValueError(f"{source}: invalid distinct collection-key policy")
            if "allow_unknown_prefix" in projection and (projection["kind"] != "Interface"
                    or type(projection["allow_unknown_prefix"]) is not bool):
                raise ValueError(f"{source}: invalid interface prefix policy")
            if "address_only_fields" in projection and (
                    projection.get("mode") != "interfaces" or not isinstance(projection["address_only_fields"], list)
                    or not projection["address_only_fields"]
                    or any(not isinstance(name, str) or not name for name in projection["address_only_fields"])):
                raise ValueError(f"{source}: invalid address-only interface fields")
            selection = projection.get("select")
            if selection is not None and (not isinstance(selection, dict)
                    or set(selection) != {"field", "values"}
                    or not isinstance(selection["field"], str)
                    or not isinstance(selection["values"], list)):
                raise ValueError(f"{source}: invalid row selection declaration")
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


def collect_setup(selected: list[ConnectionTarget], settings, standard: dict, source="ansible_facts") -> dict[str, tuple[dict, str, bool]]:
    """Collect setup, PCI and optional NVIDIA evidence in one Ansible session."""
    import ansible_runner  # type: ignore

    answers = SetupAnswers()
    pci_answers = {}
    nvidia_answers = {}
    export_answers = {}
    pci_skipped = set()
    fstab_answers = {}
    link_answers = {}
    mount_answers = {}
    by_locator = {target.inventory_name: target.name for target in selected}
    platform_by_name = {target.name: target.platform for target in selected}
    playbook = deepcopy(standard["sources"][source]["playbook"])
    pci_tasks = {task["name"] for task in playbook[0]["tasks"]
                 if task.get("register") == "lspci_gpu"}
    nvidia_tasks = {task["name"] for task in playbook[0]["tasks"] if task.get("register") == "nvidia_gpu"}
    export_tasks = {task["name"]: task["register"] for task in playbook[0]["tasks"]
                    if task.get("register") in {"nfs_exports", "nfs_export_list"}}
    fstab_tasks = {task["name"] for task in playbook[0]["tasks"] if task.get("register") == "fstab_dns"}
    link_tasks = {task["name"] for task in playbook[0]["tasks"] if task.get("register") == "linux_links"}
    mount_tasks = {task["name"] for task in playbook[0]["tasks"] if task.get("register") == "linux_mounts"}

    def event_handler(event: dict) -> bool:
        """Keep useful partial facts while withholding arbitrary event output."""
        # Runner emits start/progress events with a host and task but no result.
        # Only completed task events may change facts or acquisition outcomes.
        if event.get("event") not in {"runner_on_ok", "runner_on_skipped",
                                      "runner_on_failed", "runner_on_unreachable"}:
            return True
        data = event.get("event_data", {})
        name = by_locator.get(data.get("host"))
        if name:
            result = data.get("res", {})
            if not isinstance(result, dict):
                return True
            if event.get("event") in {"runner_on_failed", "runner_on_unreachable"}:
                detail = safe_detail(result.get("msg") or result.get("stderr") or result.get("exception"))
                reason = "ansible_" + transport_reason(detail)
                if event.get("event") == "runner_on_unreachable" or data.get("task") not in pci_tasks | nvidia_tasks | export_tasks.keys() | fstab_tasks | link_tasks | mount_tasks:
                    answers.failures[name] = reason
                logger.warning("TOPOLOGY2 Ansible task failed host=%s task=%s event=%s rc=%s reason=%s detail=%s",
                    name, data.get("task"), event.get("event"), result.get("rc"), reason, detail)
            if data.get("task") in export_tasks:
                if event.get("event") == "runner_on_ok" and result.get("rc") == 0:
                    from nerdush.discovery.nfs_exports import advertised_export_inventory, export_inventory
                    parser = export_inventory if export_tasks[data["task"]] == "nfs_exports" else advertised_export_inventory
                    rows, issues = parser(result.get("stdout", ""))
                    previous = export_answers.get(name)
                    if previous is None or rows or not previous[0]:
                        export_answers[name] = (rows, issues)
                    logger.info("TOPOLOGY2 NFS exports acquired host=%s method=%s rows=%s issues=%s", name, export_tasks[data["task"]], len(rows), issues)
                elif event.get("event") != "runner_on_skipped":
                    logger.debug("TOPOLOGY2 NFS exports unavailable host=%s rc=%s", name, result.get("rc"))
                return True
            if data.get("task") in nvidia_tasks:
                if event.get("event") == "runner_on_skipped" or result.get("skipped"):
                    return True
                if event.get("event") == "runner_on_ok" and result.get("rc") == 0:
                    from nerdush.discovery.nvidia_smi import nvidia_inventory
                    inventory = nvidia_inventory(result.get("stdout", ""))
                    nvidia_answers[name] = inventory.rows
                    if inventory.issues:
                        logger.warning("TOPOLOGY2 NVIDIA inventory partial host=%s issues=%s", name, inventory.issues)
                    else:
                        logger.info("TOPOLOGY2 NVIDIA inventory acquired host=%s rows=%s", name, len(inventory.rows))
                elif result.get("rc") == 127:
                    logger.debug("TOPOLOGY2 NVIDIA inventory unavailable host=%s reason=utility_not_installed", name)
                else:
                    logger.warning("TOPOLOGY2 NVIDIA inventory unavailable host=%s rc=%s detail=%s", name,
                                   result.get("rc"), safe_detail(result.get("stderr") or result.get("msg")))
                return True
            if data.get("task") in mount_tasks:
                if event.get("event") == "runner_on_ok" and result.get("rc") == 0 and isinstance(result.get("stdout"), str):
                    from .mount_inventory import parse_mountinfo
                    rows = parse_mountinfo(result["stdout"])
                    if rows:
                        mount_answers[name] = rows
                        logger.info("TOPOLOGY2 Linux filesystems acquired host=%s rows=%s", name, len(rows))
                    else:
                        logger.warning("TOPOLOGY2 Linux mountinfo invalid host=%s reason=no_mount_rows", name)
                elif event.get("event") != "runner_on_skipped":
                    logger.warning("TOPOLOGY2 Linux mountinfo unavailable host=%s rc=%s detail=%s", name,
                                   result.get("rc"), safe_detail(result.get("stderr") or result.get("msg")))
                return True
            if data.get("task") in link_tasks:
                if (event.get("event") == "runner_on_ok" and result.get("rc") == 0
                        and isinstance(result.get("stdout"), str)):
                    from .interface_links import parse_link_inventory
                    links = parse_link_inventory(result["stdout"])
                    if links:
                        link_answers[name] = links
                        logger.info("TOPOLOGY2 Linux links acquired host=%s rows=%s format=%s", name,
                            len(links), "json" if result["stdout"].lstrip().startswith("[") else "text")
                    else:
                        logger.warning("TOPOLOGY2 Linux links invalid host=%s reason=no_link_rows", name)
                elif event.get("event") != "runner_on_skipped":
                    logger.warning("TOPOLOGY2 Linux links unavailable host=%s rc=%s detail=%s", name,
                        result.get("rc"), safe_detail(result.get("stderr") or result.get("msg")))
                return True
            if data.get("task") in fstab_tasks:
                from .dns_enrichment import fstab_references
                if (event.get("event") == "runner_on_ok" and type(result.get("rc")) is int
                        and result["rc"] == 0 and isinstance(result.get("stdout"), str)):
                    text = result["stdout"]
                    truncated = len(text) >= 131072
                    fstab_answers[name] = (fstab_references(text.rsplit("\n", 1)[0] if truncated else text),
                        ["fstab DNS reference read reached its byte limit"] if truncated else [])
                else:
                    fstab_answers[name] = ([], ["fstab DNS reference read failed or was skipped"])
                return True
            if data.get("task") in pci_tasks:
                if event.get("event") == "runner_on_skipped" or result.get("skipped"):
                    pci_skipped.add(name)
                    logger.debug("TOPOLOGY2 PCI read skipped host=%s reason=collection_policy", name)
                    return True
                if (event.get("event") == "runner_on_ok" and type(result.get("rc")) is int
                        and result["rc"] == 0 and not result.get("skipped")
                        and isinstance(result.get("stdout"), str)):
                    inventory = gpu_inventory(result["stdout"])
                    pci_answers[name] = (inventory.rows, list(inventory.issues), now())
                else:
                    reason = ("PCI display utility is not installed" if result.get("rc") == 127
                              else f"PCI display inventory read failed (rc={result.get('rc')})")
                    pci_answers[name] = ([], [reason], now())
                    logger.warning("TOPOLOGY2 PCI read failed host=%s event=%s rc=%s detail=%s", name,
                        event.get("event"), result.get("rc"), safe_detail(result.get("msg") or result.get("stderr")))
                return True
            facts = result.get("ansible_facts")
            if isinstance(facts, dict):
                # Runner backends may omit the ansible_ namespace inside facts.
                facts = {key if key.startswith("ansible_") else "ansible_" + key: value
                         for key, value in facts.items()}
                previous = answers.get(name, ({}, None, True))[0]
                answers[name] = ({**previous, **facts}, now(), event.get("event") == "runner_on_ok")
        return True

    playbook[0]["tasks"][0]["ansible.builtin.setup"]["gather_subset"] = settings.ansible_gather_subset
    playbook[0].setdefault("vars", {})["nerdush_gpu_on_virtual_machines"] = getattr(settings, "ansible_gpu_on_virtual_machines", False)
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
        started = monotonic()
        logger.info("TOPOLOGY2 Ansible started targets=%s", len(selected))
        runner = ansible_runner.run(private_data_dir=directory, project_dir=str(project_dir),
                           inventory=settings.runtime_inventory_path, playbook="facts.yml",
                           cmdline=shlex.join(cmdline), event_handler=event_handler, envvars=envvars,
                           quiet=True, json_mode=True, suppress_ansible_output=True,
                           timeout=settings.ansible_facts_timeout_seconds)
        logger.info("TOPOLOGY2 Ansible completed targets=%s returned=%s missing=%s pci_skipped=%s rc=%s status=%s elapsed_s=%.3f",
            len(selected), len(answers), len(selected) - len(answers), len(pci_skipped),
            getattr(runner, "rc", None), getattr(runner, "status", None), monotonic() - started)
    for name, (facts, captured, complete) in list(answers.items()):
        if name in link_answers:
            from .interface_links import merge_link_inventory
            merge_link_inventory(facts, link_answers[name])
        if fstab_tasks:
            references, issues = fstab_answers.get(name, ([], ["fstab DNS reference read did not return a result"]))
            facts["ansible_dns_references"] = references
            facts["ansible_dns_reference_issues"] = issues
        linux = (facts.get("ansible_system") == "Linux"
                 or "ansible_system" not in facts and platform_by_name.get(name) == "linux")
        from .mount_inventory import filesystem_rows
        facts["ansible_mounted_filesystems"] = filesystem_rows(facts.get("ansible_mounts"), mount_answers.get(name))
        if mount_tasks and linux and name not in mount_answers:
            facts.setdefault("_branch_complete", {})["storage.filesystems"] = False
            facts.setdefault("_branch_issues", {})["storage.filesystems"] = ["mountinfo unavailable; setup mount records retained"]
        if name in export_answers:
            rows, issues = export_answers[name]
            facts["ansible_nfs_exports"] = rows
            facts.setdefault("_branch_complete", {})["storage.exports"] = not issues
            facts.setdefault("_branch_issues", {})["storage.exports"] = issues
        if pci_tasks and linux:
            if name in pci_skipped:
                facts.setdefault("_branch_skipped", {})["hardware.gpus"] = "PCI read skipped by VM collection policy"
            else:
                rows, issues, _ = pci_answers.get(name, (
                    [], ["PCI display inventory read did not return a result"], captured))
                from nerdush.discovery.nvidia_smi import merge_nvidia
                facts["ansible_gpus"] = merge_nvidia(rows, nvidia_answers.get(name, []))
                facts.setdefault("_branch_complete", {})["hardware.gpus"] = not issues
                facts.setdefault("_branch_issues", {})["hardware.gpus"] = issues
        answers[name] = (facts, captured, complete)
    return answers


def collect_netconf(target: ConnectionTarget, settings, standard: dict, source="netconf") -> dict:
    """Acquire the YAML-declared read-only Junos RPC set in one SSH session."""
    connection = netconf.target_from_inventory(settings.runtime_inventory_path, target.inventory_name)
    if connection is None:
        raise RuntimeError("NETCONF target is absent from validated runtime inventory")
    if not Path(connection.private_key_file).is_file():
        raise RuntimeError("configured NETCONF key file does not exist")
    started = monotonic()
    spec = standard["sources"][source]
    requests = tuple(netconf.NetconfRequest(**item) for item in spec["requests"])
    replies = netconf.execute_netconf_requests(connection, requests,
        ssh_binary=settings.juniper_netconf_ssh_binary,
        ssh_common_args=settings.juniper_netconf_ssh_common_args,
        timeout_seconds=min(settings.juniper_netconf_timeout_seconds, settings.enrichment.host_timeout_seconds))
    facts = parse_netconf_replies(replies, spec)
    from collections import Counter

    from nerdush.discovery.netconf_inventory import PARSERS, assemble
    for operation in spec.get("followup_requests", []):
        rows = facts.get(operation["from"], [])
        counts = Counter(row.get("name") for row in rows)
        names = [row["name"] for row in rows if row.get(operation["where"]) is True and counts[row["name"]] == 1]
        requests = tuple(netconf.NetconfRequest(f"{operation['message_id']}-{index}",
            operation["body"].format(interface=netconf._xml_text(name))) for index, name in enumerate(names))
        if not requests:
            continue
        remaining = settings.enrichment.host_timeout_seconds - (monotonic() - started)
        try:
            followups = netconf.execute_netconf_requests(connection, requests,
                ssh_binary=settings.juniper_netconf_ssh_binary,
                ssh_common_args=settings.juniper_netconf_ssh_common_args,
                timeout_seconds=max(0.001, min(settings.juniper_netconf_timeout_seconds, remaining))) if remaining > 0 else {}
        except (RuntimeError, OSError):
            followups = {}
        for name, request in zip(names, requests, strict=True):
            errors = []
            reply = netconf._optional_reply(followups, request.message_id, errors)
            path = f"hardware.ports.{name}.optics"
            facts["_branch_complete"][path] = reply is not None
            if reply is None:
                facts["_branch_issues"][path] = ["NETCONF optics: " + errors[0]["error"]]
                continue
            facts["netconf_replies"][request.message_id] = netconf.xml_reply_data(reply)
            for key, value in PARSERS[operation["parser"]](reply).items():
                facts.setdefault(key, []).extend(value)
    return assemble(facts)


def parse_netconf_replies(replies: dict, spec: dict) -> dict:
    """Share the real acquisition-to-projection path with archived RPC examples."""
    from nerdush.discovery.netconf_inventory import PARSERS, assemble

    errors = []
    system = netconf._optional_reply(replies, spec["system_reply"], errors)
    facts = {key: value for key, field in spec["system_fields"].items()
             if system is not None and (value := netconf._first_text(system, field["field"]) or field.get("fallback"))}
    coverage = {"hardware.chassis": system is not None, "os": system is not None}
    raw = {spec["system_reply"]: netconf.xml_reply_data(system)} if system is not None else {}
    issues = {}
    for item in spec["reply_parsers"]:
        message, destination, branch = item["message_id"], item["destination"], item["branch"]
        parser = PARSERS.get(item["parser"]) or getattr(netconf, item["parser"])
        reply = netconf._optional_reply(replies, message, errors)
        for path in item.get("branches", [branch]):
            coverage[path] = reply is not None
            if reply is None:
                issues.setdefault(path, []).append("NETCONF " + message + ": " + errors[-1]["error"])
        if reply is not None:
            raw[message] = netconf.xml_reply_data(reply)
            value = parser(reply)
            if destination:
                facts[destination] = value
            else:
                facts.update(value)
    if not raw:
        raise RuntimeError("no successful NETCONF inventory replies")
    assemble(facts)
    facts["netconf_replies"] = raw
    facts["_complete"] = not errors
    facts["_branch_complete"] = coverage
    facts["_branch_issues"] = issues
    return facts


class BoundedSnmpService(snmp.SnmpInterfaceService):
    """Reuse the legacy transport with bounded ENTITY reads and physical evidence."""

    def __init__(self, settings, standard: dict, source="snmp") -> None:
        """Bind the fixed MIB columns declared by the enrichment standard."""
        super().__init__(settings)
        self.standard = standard["sources"][source]

    async def _collect_inventory(self, engine, target):
        """Bound ENTITY rows, including an extra row to detect truncation."""
        values = await snmp._get(engine, target, self.settings,
            [snmp.ObjectType(snmp.ObjectIdentity(oid)) for oid in self.standard["system_columns"].values()])
        identity = {key: snmp._snmp_value(value) for key, value in zip(self.standard["system_columns"], values, strict=False)}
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
        for operation in self.standard["operations"]:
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
