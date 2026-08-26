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
    "ansible_python_interpreter",
    "ansible_ssh_common_args",
    "ansible_become",
    "ansible_become_method",
}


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
            if key in SAFE_VARIABLES and not SECRET_RE.search(key):
                variables[key] = value
        if commented:
            disabled.add(name)
            continue
        hosts[name] = variables
    return hosts, disabled


def _safe_host_name(value: str) -> str:
    result = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip()).strip("-")
    return result or "unknown-host"


def _is_connectable_target(value: str) -> bool:
    return str(value).strip() not in {"", "0.0.0.0", "::"}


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


def inventory_hosts_from_graph(
    graph: Mapping[str, Any],
    baseline: Mapping[str, Mapping[str, str]],
    disabled: set[str],
) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    baseline_by_ip = {
        str(values.get("ansible_host")): (name, dict(values))
        for name, values in baseline.items()
        if values.get("ansible_host")
    }
    for node in graph.get("nodes", []):
        if node.get("type") != "host":
            continue
        sources = {str(source) for source in node.get("sources", [])}
        if not sources.intersection({"checkmk_livestatus", "nmap"}):
            continue
        if not is_linux_host(node):
            continue
        attrs = node.get("attributes", {})
        name = _safe_host_name(str(node.get("name") or node.get("id")))
        address = str(attrs.get("address") or attrs.get("ansible_host") or "")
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
        variables["nerdush_criticality"] = str(
            attrs.get("criticality") or "unmonitored"
        )
        variables["nerdush_unaccounted"] = (
            "true" if attrs.get("unaccounted") else "false"
        )
        result[output_name] = variables
    return result


def render_inventory(
    graph: Mapping[str, Any],
    baseline: Mapping[str, Mapping[str, str]],
    disabled: set[str],
) -> str:
    hosts = inventory_hosts_from_graph(graph, baseline, disabled)
    groups: dict[str, list[tuple[str, dict[str, str]]]] = {
        "production": [],
        "unmonitored": [],
    }
    for name, variables in hosts.items():
        group = (
            "production"
            if variables.get("nerdush_criticality") == "production"
            else "unmonitored"
        )
        groups[group].append((name, variables))
    lines = [
        "# Generated by Nerdush AI. DO NOT EDIT.",
        f"# topology_generation={graph.get('generation', 'unknown')}",
        "# Source of truth for connection overrides: Git inventory baseline.",
        "",
    ]
    for group in ("production", "unmonitored"):
        lines.append(f"[{group}]")
        for name, variables in sorted(groups[group]):
            rendered = " ".join(
                f"{key}={shlex.quote(str(value))}"
                for key, value in sorted(variables.items())
                if key in SAFE_VARIABLES and not SECRET_RE.search(key)
            )
            lines.append(f"{name} {rendered}".rstrip())
        lines.append("")
    lines.extend(
        [
            "[all:children]",
            "production",
            "unmonitored",
            "",
        ]
    )
    return "\n".join(lines)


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


def write_validated_inventory(
    content: str,
    *,
    output_path: str | Path = "/tmp/ansible-hosts",
    lock_path: str | Path = "/tmp/.ansible-hosts.lock",
    ansible_inventory_binary: str = "ansible-inventory",
) -> Path:
    target = Path(output_path)
    if target != Path("/tmp/ansible-hosts"):
        raise ValueError("runtime inventory target must be /tmp/ansible-hosts")
    temporary = Path("/tmp/.ansible-hosts.new")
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


def inventory_is_current(path: str | Path, generation: str) -> bool:
    target = Path(path)
    if not target.is_file():
        return False
    try:
        first_lines = target.read_text(encoding="utf-8").splitlines()[:5]
    except OSError:
        return False
    return f"# topology_generation={generation}" in first_lines
