"""Transport adapters for repository-declared, read-only acquisition operations.

Source identity/applicability belongs to YAML. These classes only implement
transport capabilities and return payloads to the existing projection contract.
"""
from __future__ import annotations

import asyncio
import json
import re
import shlex


class Adapter:
    """Bind one source declaration without retaining an acquired payload."""

    batch = False

    def __init__(self, source, spec):
        """Keep the source identity separate from its transport implementation."""
        self.source, self.spec = source, spec

    @classmethod
    def validate(cls, spec):
        """Require explicit projections, including an intentionally empty mapping."""
        if not isinstance(spec.get("projections"), dict):
            raise ValueError("collector projections must be a mapping")


class CheckmkAdapter(Adapter):
    """Use the existing collection/query catalogue as the static graph backbone."""

    async def acquire(self, reader, settings, standard):
        """Read the already validated queries; no second query catalogue is created."""
        from .build import collect
        return await collect(reader)


class KubernetesAdapter(Adapter):
    """Read native Kubernetes inventory into its existing canonical domain."""

    @classmethod
    def validate(cls, spec):
        super().validate(spec)
        from .kubernetes import validate
        validate(spec)

    async def acquire(self, snapshot, settings, standard, *, previous=None):
        from .kubernetes import acquire
        return await acquire(snapshot, settings, standard, previous=previous)


class SetupAdapter(Adapter):
    """Batch read-only Ansible facts from the staged inventory."""

    batch = True

    @classmethod
    def validate(cls, spec):
        """Allow setup and fixed PCI/fstab reads, never arbitrary commands."""
        super().validate(spec)
        playbook = spec.get("playbook", [])
        if len(playbook) != 1 or not playbook[0].get("tasks"):
            raise ValueError("graph facts playbook requires setup tasks")
        tasks = playbook[0]["tasks"]
        pci_read = {
            "ansible.builtin.command": {"argv": ["lspci", "-D", "-nn", "-vmm"]},
            "register": "lspci_gpu", "check_mode": False,
            "changed_when": False, "failed_when": False,
            "environment": {"LC_ALL": "C"},
        }
        nvidia_read = {**{key: value for key, value in pci_read.items() if key != "ansible.builtin.command"},
            "ansible.builtin.shell": "command -v nvidia-smi >/dev/null 2>&1 || exit 127; exec nvidia-smi -q -x",
            "register": "nvidia_gpu", "timeout": 15}
        export_read = {**nvidia_read, "ansible.builtin.shell": "command -v exportfs >/dev/null 2>&1 || exit 127; exec exportfs -v",
            "register": "nfs_exports", "when": "ansible_facts.get('system', ansible_facts.get('ansible_system', '')) == 'Linux'"}
        advertised_read = {**export_read,
            "ansible.builtin.shell": "command -v showmount >/dev/null 2>&1 || exit 127; exec showmount -e localhost",
            "register": "nfs_export_list", "when": [
                "ansible_facts.get('system', ansible_facts.get('ansible_system', '')) in ['Linux', 'FreeBSD']",
                "nfs_exports is not defined or nfs_exports.get('skipped', false) or nfs_exports.get('rc', 1) != 0 or not (nfs_exports.get('stdout', '') | trim)"]}
        fstab_read = {
            "ansible.builtin.command": {"argv": ["head", "-c", "131072", "/etc/fstab"]},
            "register": "fstab_dns", "check_mode": False,
            "changed_when": False, "failed_when": False, "environment": {"LC_ALL": "C"},
        }
        link_read = {
            "ansible.builtin.command": {"argv": ["ip", "-j", "-d", "link", "show"]},
            "register": "linux_links", "check_mode": False,
            "changed_when": False, "failed_when": False,
            "environment": {"LC_ALL": "C"},
            "when": "ansible_facts.get('system', ansible_facts.get('ansible_system', '')) == 'Linux'",
        }
        link_fallback = {key: value for key, value in link_read.items() if key != "ansible.builtin.command"}
        link_fallback["ansible.builtin.shell"] = "ip -j -d link show 2>/dev/null || ip -d link show"
        mount_read = {**link_read, "ansible.builtin.command": {"argv": ["cat", "/proc/self/mountinfo"]},
                      "register": "linux_mounts"}
        if (set(tasks[0]) - {"name", "ansible.builtin.setup"}
                or "ansible.builtin.setup" not in tasks[0]
                or len(tasks) > 8
                or len({task.get("register") for task in tasks[1:]}) != len(tasks[1:])
                or any({key: value for key, value in task.items()
                        if key != "name" and not (task.get("register") in {"lspci_gpu", "nvidia_gpu"} and key == "when")}
                       not in (pci_read, nvidia_read, export_read, advertised_read, fstab_read, link_read, link_fallback, mount_read)
                       for task in tasks[1:])):
            raise ValueError("graph facts playbook only allows setup, the fixed PCI display read, NVIDIA, fstab, link and mountinfo reads")

    async def acquire(self, targets, settings, standard):
        """Return per-target capture times through the retained setup transport."""
        from . import enrichment
        return await asyncio.to_thread(enrichment.collect_setup, targets, settings, standard, self.source)


class NetconfAdapter(Adapter):
    """Execute declared NETCONF reads and retained Junos response parsers."""

    @classmethod
    def validate(cls, spec):
        """Reject declarations without an explicit fixed RPC operation list."""
        super().validate(spec)
        if not isinstance(spec.get("requests"), list) or not spec["requests"]:
            raise ValueError("NETCONF collector requires requests")
        from nerdush.discovery.netconf_inventory import PARSERS
        for item in spec.get("reply_parsers", []):
            if item.get("parser") not in {*PARSERS, "_parse_chassis_inventory", "_parse_interfaces", "_parse_lldp_neighbors"}:
                raise ValueError("undeclared NETCONF parser capability")
        for item in spec.get("followup_requests", []):
            if item.get("parser") not in PARSERS or item.get("from") != "netconf_interfaces" or item.get("where") != "physical_evidence":
                raise ValueError("undeclared NETCONF follow-up capability")

    async def acquire(self, target, settings, standard):
        """Return explicit partial coverage instead of cancelling other sources."""
        from . import enrichment
        payload = await asyncio.to_thread(enrichment.collect_netconf, target, settings, standard, self.source)
        return payload, payload.pop("_complete", False), []


class SnmpAdapter(Adapter):
    """Reuse the existing SNMP inventory, interface and LLDP capabilities."""

    @classmethod
    def validate(cls, spec):
        """Validate declared operations independently of the source's name."""
        super().validate(spec)
        if not spec.get("operations") or set(spec["operations"]) - {"inventory", "interfaces", "neighbors"}:
            raise ValueError("unknown SNMP inventory operation")

    async def acquire(self, target, settings, standard):
        """Construct the protocol service only when this source is selected."""
        from . import enrichment
        return await enrichment.BoundedSnmpService(settings, standard, self.source).collect(target)


def ssh_target(target, settings, spec):
    """Reuse inventory credentials and the same resolver for SSH and SCP."""
    from nerdush.discovery.linux_openssh import resolve_inventory_ssh_target
    connection = resolve_inventory_ssh_target(settings.runtime_inventory_path, target.inventory_name,
        settings=settings, group_names=set(spec["groups"]),
        default_user=getattr(settings, spec["default_user_setting"]))
    if connection is None:
        raise RuntimeError("SSH target absent from validated runtime inventory")
    return connection


class SshInventoryAdapter(Adapter):
    """Batch platform-specific read operations into one OpenSSH connection."""

    @classmethod
    def validate(cls, spec):
        """Validate framing names and parsers before executing trusted YAML reads."""
        super().validate(spec)
        operations = spec.get("operations", {})
        if not isinstance(operations, dict) or not operations:
            raise ValueError("SSH inventory requires platform operation declarations")
        for items in operations.values():
            for item in items:
                if (not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", item.get("key", ""))
                        or not isinstance(item.get("command"), str)
                        or item.get("parser") not in {"text", "integer", "kib_to_mb", "json_interfaces", "interface_names", "bytes_to_mb", "ifconfig", "fstab_dns"}):
                    raise ValueError("invalid SSH inventory operation")

    async def acquire(self, target, settings, standard):
        """Acquire all declared reads and report each failed operation explicitly."""
        return await asyncio.to_thread(self._collect, target, settings)

    def _collect(self, target, settings):
        """Frame command results without retaining unrestricted command output."""
        from nerdush.discovery.linux_openssh import execute_ssh_command
        connection = ssh_target(target, settings, self.spec)
        operations = self.spec["operations"].get(target.platform, [])
        if not operations:
            raise RuntimeError("SSH platform has no declared read operations")
        script = []
        for index, operation in enumerate(operations):
            script.append("printf '\\n__NERDUSH_BEGIN_%s__\\n' " + str(index))
            script.append("(" + operation["command"] + ") 2>/dev/null")
            script.append("printf '\\n__NERDUSH_END_%s__:%s\\n' " + str(index) + ' "$?"')
        response = execute_ssh_command(connection, "sh -c " + shlex.quote("\n".join(script)),
            settings=settings, timeout_seconds=settings.enrichment.host_timeout_seconds,
            max_output_bytes=settings.linux_ssh_max_output_bytes)
        if response.returncode or response.truncated:
            raise RuntimeError("SSH inventory transport failed or response was truncated")
        payload, issues = {}, []
        for index, operation in enumerate(operations):
            match = re.search(r"__NERDUSH_BEGIN_" + str(index) + r"__\n(.*?)\n__NERDUSH_END_" + str(index) + r"__:(\d+)", response.stdout, re.S)
            if not match or match[2] != "0":
                issues.append("SSH read failed: " + operation["key"])
                if operation["parser"] == "fstab_dns":
                    payload["ansible_dns_reference_issues"] = ["fstab DNS reference read failed"]
                continue
            text = match[1].strip()
            try:
                parser = operation["parser"]
                if parser == "fstab_dns":
                    from .dns_enrichment import fstab_references
                    payload["ansible_dns_reference_issues"] = []
                    payload[operation["key"]] = fstab_references(text.rsplit("\n", 1)[0] if len(text) >= 131072 else text)
                    if len(text) >= 131072:
                        issues.append("fstab DNS reference read reached its byte limit")
                        payload["ansible_dns_reference_issues"].append("fstab DNS reference read reached its byte limit")
                elif parser == "interface_names":
                    payload["_physical_interfaces"] = text.splitlines()
                elif parser == "ifconfig":
                    rows, current = {}, None
                    for line in text.splitlines():
                        header = re.match(r"^([A-Za-z][\w.:-]*): .*?mtu (\d+)", line)
                        if header:
                            current = {"name": header[1], "mtu": int(header[2]), "addresses": []}
                            rows[header[1]] = current
                        elif current is not None:
                            mac = re.search(r"\bether ([0-9a-fA-F:]{17})", line)
                            ipv4 = re.search(r"\binet (\S+) netmask (\S+)", line)
                            ipv6 = re.search(r"\binet6 ([^% ]+)(?:%\S+)? prefixlen (\d+)", line)
                            if mac:
                                current["macaddress"] = mac[1]
                            if ipv4:
                                import ipaddress
                                mask = str(ipaddress.IPv4Address(int(ipv4[2], 16))) if ipv4[2].startswith("0x") else ipv4[2]
                                prefix = ipaddress.IPv4Network("0.0.0.0/" + mask).prefixlen
                                current["addresses"].append({"address": ipv4[1], "prefix": prefix})
                            if ipv6:
                                current["addresses"].append({"address": ipv6[1], "prefix": int(ipv6[2])})
                    payload["ansible_interfaces"] = list(rows)
                    for name, row in rows.items():
                        payload["ansible_" + name.replace("-", "_")] = row
                elif parser == "json_interfaces":
                    rows = json.loads(text)
                    payload["ansible_interfaces"] = [row["ifname"] for row in rows]
                    for row in rows:
                        name = row["ifname"]
                        payload["ansible_" + name.replace("-", "_")] = {
                            "name": name, "macaddress": row.get("address"), "mtu": row.get("mtu"),
                            "physical_evidence": name in payload.get("_physical_interfaces", []),
                            "addresses": [{"address": item["local"], "prefix": item["prefixlen"]}
                                          for item in row.get("addr_info", [])]}
                    from .interface_links import merge_link_inventory
                    merge_link_inventory(payload, rows)
                elif text:
                    payload[operation["key"]] = (int(text) // 1024 if parser == "kib_to_mb"
                                                else int(text) // 1048576 if parser == "bytes_to_mb"
                                                else int(text) if parser == "integer" else text)
                else:
                    issues.append("SSH read empty: " + operation["key"])
            except (ValueError, KeyError, TypeError):
                issues.append("SSH response invalid: " + operation["key"])
        return payload, not issues, issues


class PfSenseConfigAdapter(Adapter):
    """Fetch config.xml via the existing SCP transport and parse a safe subset."""

    @classmethod
    def validate(cls, spec):
        """Require explicit retained sections; XML and credentials never enter graph state."""
        super().validate(spec)
        if not re.fullmatch(r"/[A-Za-z0-9_./-]+", spec.get("remote_path", "")):
            raise ValueError("pfSense collector requires an absolute remote config path")
        if not spec.get("retain_sections"):
            raise ValueError("pfSense collector requires retained sections")

    async def acquire(self, target, settings, standard):
        """Share connection resolution with SSH while retaining separate source identity."""
        from nerdush.discovery.pfsense_config import _read_config_via_scp, parse_pfsense_config
        connection = await asyncio.to_thread(ssh_target, target, settings, self.spec)
        raw = await asyncio.to_thread(_read_config_via_scp, connection, settings=settings,
            timeout_seconds=min(settings.pfsense_config_timeout_seconds, settings.enrichment.host_timeout_seconds),
            max_output_bytes=settings.pfsense_config_max_bytes, remote_path=self.spec["remote_path"])
        parsed = await asyncio.to_thread(parse_pfsense_config, raw, source_host=target.name)
        payload = {section: parsed[section] for section in self.spec["retain_sections"] if section in parsed}
        # Convert only actual, statically configured address/prefix evidence.
        interfaces = []
        for row in payload.get("interfaces", []):
            addresses = []
            for address_key, prefix_key in (("address", "prefix"), ("ipv6_address", "ipv6_prefix")):
                if not row.get(address_key) or row.get(prefix_key) in (None, ""):
                    continue
                try:
                    import ipaddress
                    address = ipaddress.ip_interface(f"{row[address_key]}/{row[prefix_key]}")
                    addresses.append({"address": str(address.ip), "prefix": address.network.prefixlen})
                except ValueError:
                    pass
            interfaces.append({"name": row.get("device") or row["key"],
                               "description": row.get("description"), "addresses": addresses})
        payload["projected_interfaces"] = interfaces
        system = payload.get("system", {})
        payload["ansible_hostname"] = system.get("hostname", "")
        payload["ansible_fqdn"] = ".".join(value for value in (system.get("hostname"), system.get("domain")) if value)
        from .pfsense_projection import project_config
        payload = project_config(payload)
        return payload, True, []
