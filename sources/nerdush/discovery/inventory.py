from __future__ import annotations

import fcntl
import os
import re
import shlex
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from nerdush.topology.access import (
    UNCLASSIFIED,
    derive_access_method,
    method_groups,
)

RUNTIME_INVENTORY_PATH = Path("/opt/nerdush/ansible-hosts")
INVENTORY_LOCK_PATH = Path("/opt/nerdush/.ansible-hosts.lock")

SECRET_RE = re.compile(
    r"(?:pass(?:word)?|secret|token|private[_-]?key|api[_-]?key|vault|credential)",
    re.IGNORECASE,
)
SAFE_VARIABLES = {
    "ansible_host",
    "ansible_port",
    "ansible_user",
    "ansible_connection",
    "ansible_network_os",
    "ansible_private_key_file",
    "ansible_python_interpreter",
    "ansible_ssh_common_args",
    "ansible_become",
    "ansible_become_method",
    "ansible_become_user",
    "nerdush_platform",
}

OPENSHIFT_PROD_RE = re.compile(r"^worker[0-9]+-prod$", re.IGNORECASE)


def _apply_connection_overrides(
    host_name: str, variables: dict[str, str]
) -> dict[str, str]:
    """Apply known connection policy for OpenShift production workers."""
    if OPENSHIFT_PROD_RE.fullmatch(host_name):
        variables["ansible_user"] = "core"
        variables["ansible_become"] = "true"
        variables["ansible_become_method"] = "sudo"
        variables["ansible_become_user"] = "root"
    return variables


# Check whether safe variable.
def _is_safe_variable(key: str, value: Any) -> bool:
    if key not in SAFE_VARIABLES:
        return False
    if key == "ansible_private_key_file":
        text = str(value).strip()
        return text.startswith("/") and "\n" not in text and "\r" not in text
    return not SECRET_RE.search(key)


def parse_inventory_baseline(
    path: str | Path,
) -> tuple[dict[str, dict[str, str]], set[str]]:
    """Parse active host lines and remember explicitly disabled hosts.

    The Git file remains authoritative for connection variables and comments.
    Secrets are never copied to the generated runtime inventory.
    """
    source = Path(path)
    if not source.exists():
        return {}, set()
    hosts: dict[str, dict[str, str]] = {}
    disabled: set[str] = set()
    group = ""
    for raw in source.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            group = stripped[1:-1].strip()
            continue
        commented = stripped.startswith(("#", ";"))
        candidate = stripped[1:].strip() if commented else stripped
        if not candidate or candidate.startswith("["):
            continue
        try:
            tokens = shlex.split(candidate, comments=True)
        except ValueError:
            continue
        if not tokens or "=" in tokens[0] or group.endswith(":vars"):
            continue
        name = tokens[0]
        variables: dict[str, str] = {}
        for token in tokens[1:]:
            if "=" not in token:
                continue
            key, value = token.split("=", 1)
            if _is_safe_variable(key, value):
                variables[key] = value
        if group.strip().lower() == "pfsense":
            variables["nerdush_platform"] = "pfsense"
        if commented:
            disabled.add(name)
            continue
        hosts[name] = variables
    return hosts, disabled


# Produce safe host name for discovery observations.
def _safe_host_name(value: str) -> str:
    result = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip()).strip("-")
    return result or "unknown-host"


# Check whether connectable target.
def _is_connectable_target(value: str) -> bool:
    return str(value).strip() not in {"", "0.0.0.0", "::"}


# Check contains linux for discovery observations.
def _contains_linux(value: Any) -> bool:
    normalized = str(value or "").strip().lower()
    return bool(re.search(r"(^|[^a-z0-9])linux([^a-z0-9]|$)", normalized))


def is_linux_host(node: Mapping[str, Any]) -> bool:
    """Return true only when a topology source explicitly identifies Linux."""
    attrs = node.get("attributes", {})
    if not isinstance(attrs, Mapping):
        return False

    labels = attrs.get("checkmk_labels", {})
    if isinstance(labels, Mapping):
        for key, value in labels.items():
            normalized_key = str(key).strip().lower()
            if normalized_key in {
                "cmk/os_type",
                "cmk/os_family",
                "cmk/os_platform",
                "cmk/os_name",
                "cmk/agent_os",
            } and _contains_linux(value):
                return True

    groups = attrs.get("checkmk_groups", [])
    if isinstance(groups, list) and any(_contains_linux(item) for item in groups):
        return True

    nmap = attrs.get("nmap", {})
    if isinstance(nmap, Mapping):
        os_data = nmap.get("os", {})
        if isinstance(os_data, Mapping):
            if _contains_linux(os_data.get("name")):
                return True
            classes = os_data.get("classes", [])
            if isinstance(classes, list):
                for item in classes:
                    if isinstance(item, Mapping) and _contains_linux(
                        item.get("osfamily")
                    ):
                        return True

    probes = attrs.get("probes", {})
    if isinstance(probes, Mapping):
        agent = probes.get("checkmk_agent", {})
        if isinstance(agent, Mapping) and _contains_linux(agent.get("agent_os")):
            return True

    facts = attrs.get("facts", {})
    return isinstance(facts, Mapping) and _contains_linux(facts.get("system"))


def is_juniper_host(node: Mapping[str, Any]) -> bool:
    """Return true only when discovery evidence identifies Juniper/Junos."""
    attrs = node.get("attributes", {})
    if not isinstance(attrs, Mapping):
        return False

    evidence: list[str] = []
    labels = attrs.get("checkmk_labels", {})
    if isinstance(labels, Mapping):
        evidence.extend(f"{key}={value}" for key, value in labels.items())

    nmap = attrs.get("nmap", {})
    if isinstance(nmap, Mapping):
        evidence.append(str(nmap.get("os") or ""))

    probes = attrs.get("probes", {})
    if isinstance(probes, Mapping):
        snmp = probes.get("snmp", {})
        if isinstance(snmp, Mapping):
            evidence.extend(
                [
                    str(snmp.get("sys_description") or ""),
                    str(snmp.get("sys_object_id") or ""),
                ]
            )

    normalized = " ".join(evidence).lower()
    return (
        "juniper" in normalized
        or "junos" in normalized
        or "1.3.6.1.4.1.2636" in normalized
    )


# Produce netconf host ids for discovery observations.
def _netconf_host_ids(graph: Mapping[str, Any], port: int) -> set[str]:
    endpoint_ids = {
        str(node.get("id"))
        for node in graph.get("nodes", [])
        if node.get("type") == "service"
        and isinstance(node.get("attributes"), Mapping)
        and node["attributes"].get("service_kind") == "network_endpoint"
        and str(node["attributes"].get("protocol") or "tcp").lower() == "tcp"
        and int(node["attributes"].get("port") or 0) == int(port)
    }
    return {
        str(edge.get("to") or edge.get("target"))
        for edge in graph.get("edges", [])
        if edge.get("relation") == "runs_on"
        and str(edge.get("from") or edge.get("source")) in endpoint_ids
    }


def inventory_hosts_from_graph(
    graph: Mapping[str, Any],
    baseline: Mapping[str, Mapping[str, str]],
    disabled: set[str],
) -> dict[str, dict[str, str]]:
    """Return connection variables for every machine Nerdush may reach."""
    return classify_inventory_hosts(graph, baseline, disabled)[0]


def classify_inventory_hosts(
    graph: Mapping[str, Any],
    baseline: Mapping[str, Mapping[str, str]],
    disabled: set[str],
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, Any]]]:
    """Return connection variables and, separately, how each host is classified.

    Criticality and access method describe the machine, not the connection, so
    they are expressed as inventory groups. Keeping them out of the host line
    leaves the file readable at a glance.
    """
    result: dict[str, dict[str, str]] = {}
    classified: dict[str, dict[str, Any]] = {}
    baseline_by_ip = {
        str(values.get("ansible_host")): (name, dict(values))
        for name, values in baseline.items()
        if values.get("ansible_host")
    }
    for node in graph.get("nodes", []):
        if node.get("type") != "host":
            continue
        sources = {str(source) for source in node.get("sources", [])}
        attrs = node.get("attributes", {})
        name = _safe_host_name(str(node.get("name") or node.get("id")))
        address = str(attrs.get("address") or attrs.get("ansible_host") or "")
        # Explicit operator inventory also grants permission when the graph
        # currently knows this asset only through a scan. An unrelated scan
        # remains untrusted and must not become a managed host.
        if (
            not sources.intersection({"checkmk_livestatus", "ansible_inventory"})
            and name not in baseline
            and address not in baseline_by_ip
        ):
            continue
        if name in disabled:
            continue
        baseline_name = name if name in baseline else None
        if not baseline_name and address in baseline_by_ip:
            baseline_name = baseline_by_ip[address][0]
        output_name = baseline_name or name
        if output_name in disabled:
            continue
        variables = dict(baseline.get(output_name, {}))
        connection_target = str(variables.get("ansible_host") or address).strip()
        if not _is_connectable_target(connection_target):
            continue
        if "ansible_host" not in variables:
            variables["ansible_host"] = connection_target
        _apply_connection_overrides(output_name, variables)
        if not _is_permitted(node, sources, output_name, baseline):
            continue
        # ``access.status`` answers whether the machine was merely observed or
        # authenticated. It is intentionally independent from the connection
        # method. A truthy status-only mapping must not suppress method
        # derivation, otherwise every probed host falls out of [linux],
        # [freebsd], [windows], and [snmp].
        existing_access = attrs.get("access")
        access = (
            dict(existing_access) if isinstance(existing_access, Mapping) else {}
        )
        if not str(access.get("method") or "").strip():
            access.update(derive_access_method(node))
        classified[output_name] = {
            "method": str(access.get("method") or UNCLASSIFIED),
            "criticality": str(attrs.get("criticality") or "unmonitored"),
            "access_status": str(access.get("status") or "unknown"),
            "decided_by": access.get("decided_by"),
            "considered": list(access.get("considered") or ()),
        }
        result[output_name] = variables
    return result, classified


def _is_permitted(
    node: Mapping[str, Any],
    sources: set[str],
    output_name: str,
    baseline: Mapping[str, Mapping[str, str]],
) -> bool:
    """Decide whether Nerdush may connect to one machine at all.

    Confirmation is a human act: the machine is configured in Check_MK, or it is
    written explicitly in the Git inventory baseline. Being answered by a
    network scan is an observation, not a permission.
    """
    if output_name in baseline:
        return True
    return "checkmk_livestatus" in sources


def unclassified_hosts_from_graph(
    graph: Mapping[str, Any],
    baseline: Mapping[str, Mapping[str, str]],
    disabled: set[str],
) -> list[dict[str, Any]]:
    """List permitted machines whose access method could not be derived."""
    hosts, classified = classify_inventory_hosts(graph, baseline, disabled)
    return [
        {
            "host": name,
            "address": hosts[name].get("ansible_host", ""),
            "considered": classified[name].get("considered", []),
        }
        for name in sorted(hosts)
        if classified.get(name, {}).get("method") == UNCLASSIFIED
    ]


# Produce juniper netconf hosts from graph for discovery observations.
def juniper_netconf_hosts_from_graph(
    graph: Mapping[str, Any],
    baseline: Mapping[str, Mapping[str, str]],
    disabled: set[str],
    *,
    user: str,
    port: int,
    private_key_file: str,
) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    enabled_host_ids = _netconf_host_ids(graph, port)
    baseline_by_ip = {
        str(values.get("ansible_host")): (name, dict(values))
        for name, values in baseline.items()
        if values.get("ansible_host")
    }
    for node in graph.get("nodes", []):
        node_id = str(node.get("id") or "")
        if node.get("type") != "host" or node_id not in enabled_host_ids:
            continue
        if not is_juniper_host(node):
            continue
        sources = {str(source) for source in node.get("sources", [])}
        if not sources.intersection({"checkmk_livestatus", "nmap"}):
            continue
        attrs = node.get("attributes", {})
        if not isinstance(attrs, Mapping):
            continue
        name = _safe_host_name(str(node.get("name") or node_id))
        address = str(attrs.get("address") or attrs.get("ansible_host") or "")
        baseline_name = name if name in baseline else None
        if not baseline_name and address in baseline_by_ip:
            baseline_name = baseline_by_ip[address][0]
        output_name = baseline_name or name
        if name in disabled or output_name in disabled:
            continue
        connection_target = str(
            baseline.get(output_name, {}).get("ansible_host") or address
        ).strip()
        if not _is_connectable_target(connection_target):
            continue
        result[output_name] = {
            "ansible_host": connection_target,
            "ansible_user": user,
            "ansible_port": str(int(port)),
            "ansible_private_key_file": private_key_file,
        }
    return result


_DEDICATED_SECTIONS = ("pfsense",)


# Render inventory.
def render_inventory(
    graph: Mapping[str, Any],
    baseline: Mapping[str, Mapping[str, str]],
    disabled: set[str],
    *,
    juniper_netconf_enabled: bool = False,
    juniper_netconf_user: str = "nerdush-netconf",
    juniper_netconf_port: int = 830,
    juniper_netconf_private_key_file: str = "",
) -> str:
    hosts, classified = classify_inventory_hosts(graph, baseline, disabled)
    juniper_hosts = (
        juniper_netconf_hosts_from_graph(
            graph,
            baseline,
            disabled,
            user=juniper_netconf_user,
            port=juniper_netconf_port,
            private_key_file=juniper_netconf_private_key_file,
        )
        if juniper_netconf_enabled and juniper_netconf_private_key_file
        else {}
    )
    pfsense_hosts = {
        name: dict(variables)
        for name, variables in baseline.items()
        if name not in disabled
        and str(variables.get("nerdush_platform") or "").lower() == "pfsense"
        and _is_connectable_target(variables.get("ansible_host") or name)
    }

    # Format the rendered line from name and variables.
    def rendered_line(name: str, variables: Mapping[str, str]) -> str:
        rendered = " ".join(
            f"{key}={shlex.quote(str(value))}"
            for key, value in sorted(variables.items())
            if _is_safe_variable(key, value)
        )
        return f"{name} {rendered}".rstrip()

    lines = [
        "# Generated by Nerdush AI. DO NOT EDIT.",
        f"# topology_generation={graph.get('generation', 'unknown')}",
        "# Source of truth for connection overrides: Git inventory baseline.",
        "#",
        "# Permission: [managed] holds every machine Nerdush may reach.",
        "# Access method: [linux], [freebsd], [windows], [junos], [snmp].",
        "# Criticality: [production], [unmonitored].",
        "# No group may be declared a child of [managed].",
        "",
        "[managed]",
    ]
    for name, variables in sorted(hosts.items()):
        lines.append(rendered_line(name, variables))
    lines.append("")

    membership: dict[str, list[str]] = {}
    for name in hosts:
        facts = classified.get(name) or {}
        for group in method_groups(str(facts.get("method") or UNCLASSIFIED)):
            membership.setdefault(group, []).append(name)
        membership.setdefault(
            str(facts.get("criticality") or "unmonitored"), []
        ).append(name)
    # Dedicated sections below carry their own connection variables; emitting a
    # membership group under the same name would declare the host twice.
    for group in _DEDICATED_SECTIONS:
        membership.pop(group, None)
    for group in sorted(membership):
        lines.append(f"[{group}]")
        # Each group repeats the connection variables so the file can be read
        # and used one section at a time, without cross-referencing [managed].
        for name in sorted(membership[group]):
            lines.append(rendered_line(name, hosts[name]))
        lines.append("")

    lines.append("[juniper_netconf]")
    for name, variables in sorted(juniper_hosts.items()):
        lines.append(rendered_line(name, variables))
    lines.append("")
    lines.append("[pfsense]")
    for name, variables in sorted(pfsense_hosts.items()):
        lines.append(rendered_line(name, variables))
    lines.append("")
    lines.extend(["[all:children]", "managed", "juniper_netconf", "pfsense", ""])
    return "\n".join(lines)


# Produce inventory lock for discovery observations.
@contextmanager
def inventory_lock(path: str | Path) -> Iterator[None]:
    lock_path = Path(path)
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


# Write validated inventory.
def write_validated_inventory(
    content: str,
    *,
    output_path: str | Path = RUNTIME_INVENTORY_PATH,
    lock_path: str | Path = INVENTORY_LOCK_PATH,
    ansible_inventory_binary: str = "ansible-inventory",
) -> Path:
    target = Path(output_path)
    if target != RUNTIME_INVENTORY_PATH:
        raise ValueError("runtime inventory target must be /opt/nerdush/ansible-hosts")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.new")
    with inventory_lock(lock_path):
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            result = subprocess.run(
                [ansible_inventory_binary, "-i", str(temporary), "--list"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=60,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    "generated inventory validation failed: "
                    + result.stderr.strip()[-2000:]
                )
            os.chmod(temporary, 0o600)
            os.replace(temporary, target)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
    return target


# Check inventory is current for discovery observations.
def inventory_is_current(path: str | Path, generation: str) -> bool:
    target = Path(path)
    if not target.is_file():
        return False
    try:
        first_lines = target.read_text(encoding="utf-8").splitlines()[:5]
    except OSError:
        return False
    return f"# topology_generation={generation}" in first_lines
