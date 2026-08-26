from __future__ import annotations

import shlex
import subprocess
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any


NETCONF_DELIMITER = "]]>]]>"
NETCONF_BASE_NAMESPACE = "urn:ietf:params:xml:ns:netconf:base:1.0"

CLIENT_HELLO = (
    f'<hello xmlns="{NETCONF_BASE_NAMESPACE}">'
    "<capabilities>"
    f"<capability>{NETCONF_BASE_NAMESPACE}</capability>"
    "</capabilities>"
    "</hello>"
)
SYSTEM_INFORMATION_RPC = (
    f'<rpc xmlns="{NETCONF_BASE_NAMESPACE}" message-id="nerdush-system-information">'
    "<get-system-information/>"
    "</rpc>"
)
CLOSE_SESSION_RPC = (
    f'<rpc xmlns="{NETCONF_BASE_NAMESPACE}" message-id="nerdush-close">'
    "<close-session/>"
    "</rpc>"
)


@dataclass(frozen=True)
class NetconfTarget:
    name: str
    host: str
    user: str
    port: int
    private_key_file: str


def inventory_netconf_targets(path: str | Path) -> list[NetconfTarget]:
    """Read only the generated ``juniper_netconf`` inventory group."""
    targets: list[NetconfTarget] = []
    in_group = False
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_group = line[1:-1].strip() == "juniper_netconf"
            continue
        if not in_group:
            continue
        tokens = shlex.split(line, comments=True)
        if not tokens:
            continue
        variables: dict[str, str] = {}
        for token in tokens[1:]:
            if "=" in token:
                key, value = token.split("=", 1)
                variables[key] = value
        host = variables.get("ansible_host", "").strip()
        user = variables.get("ansible_user", "").strip()
        key_file = variables.get("ansible_private_key_file", "").strip()
        if not host or not user or not key_file:
            continue
        targets.append(
            NetconfTarget(
                name=tokens[0],
                host=host,
                user=user,
                port=int(variables.get("ansible_port", "830")),
                private_key_file=key_file,
            )
        )
    return targets


def collect_juniper_facts(
    target: NetconfTarget,
    *,
    ssh_binary: str = "ssh",
    ssh_common_args: str = "-o PubkeyAcceptedAlgorithms=+ssh-rsa",
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Collect bounded, read-only Junos facts through OpenSSH NETCONF."""
    command = [
        ssh_binary,
        "-T",
        "-s",
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        *shlex.split(ssh_common_args),
        "-i",
        target.private_key_file,
        "-p",
        str(target.port),
        f"{target.user}@{target.host}",
        "netconf",
    ]
    payload = NETCONF_DELIMITER.join(
        (CLIENT_HELLO, SYSTEM_INFORMATION_RPC, CLOSE_SESSION_RPC, "")
    )
    try:
        completed = subprocess.run(
            command,
            input=payload,
            capture_output=True,
            text=True,
            check=False,
            timeout=float(timeout_seconds),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"OpenSSH NETCONF timed out after {timeout_seconds:g}s"
        ) from exc
    if completed.returncode != 0:
        message = completed.stderr.strip().splitlines()
        detail = message[-1] if message else f"ssh exited {completed.returncode}"
        raise RuntimeError(detail[:500])

    messages = _netconf_messages(completed.stdout)
    server_hello = next(
        (item for item in messages if _root_name(item) == "hello"), None
    )
    if server_hello is None:
        raise RuntimeError("NETCONF server hello was not received")
    reply = next(
        (
            item
            for item in messages
            if _root_name(item) == "rpc-reply"
            and item.attrib.get("message-id") == "nerdush-system-information"
        ),
        None,
    )
    if reply is None:
        raise RuntimeError("get-system-information reply was not received")
    rpc_error = _first_text(reply, "error-message")
    if rpc_error:
        raise RuntimeError(f"NETCONF RPC error: {rpc_error}")

    return {
        key: value
        for key, value in {
            "ansible_net_hostname": _first_text(reply, "host-name"),
            "ansible_net_model": _first_text(reply, "hardware-model"),
            "ansible_net_serialnum": _first_text(reply, "serial-number"),
            "ansible_net_system": _first_text(reply, "os-name") or "Junos",
            "ansible_net_version": _first_text(reply, "os-version"),
        }.items()
        if value
    }


def collect_inventory_juniper_facts(
    inventory_path: str | Path,
    *,
    ssh_binary: str = "ssh",
    ssh_common_args: str = "-o PubkeyAcceptedAlgorithms=+ssh-rsa",
    timeout_seconds: float = 30.0,
    forks: int = 10,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, str]]]:
    targets = inventory_netconf_targets(inventory_path)
    facts: dict[str, dict[str, Any]] = {}
    failures: list[dict[str, str]] = []
    if not targets:
        return facts, failures
    with ThreadPoolExecutor(max_workers=max(1, min(int(forks), len(targets)))) as pool:
        futures = {
            pool.submit(
                collect_juniper_facts,
                target,
                ssh_binary=ssh_binary,
                ssh_common_args=ssh_common_args,
                timeout_seconds=timeout_seconds,
            ): target
            for target in targets
        }
        for future in as_completed(futures):
            target = futures[future]
            try:
                facts[target.name] = future.result()
            except Exception as exc:
                failures.append(
                    {
                        "host": target.name,
                        "event": "openssh_netconf_failed",
                        "message": str(exc)[:500],
                    }
                )
    return facts, sorted(failures, key=lambda item: item["host"])


def _netconf_messages(output: str) -> list[ET.Element]:
    messages: list[ET.Element] = []
    for frame in output.split(NETCONF_DELIMITER):
        fragment = frame.strip()
        starts = [
            position
            for position in (
                fragment.find("<hello"),
                fragment.find("<rpc-reply"),
            )
            if position >= 0
        ]
        if not starts:
            continue
        try:
            messages.append(ET.fromstring(fragment[min(starts) :]))
        except ET.ParseError as exc:
            raise RuntimeError("invalid XML received from NETCONF") from exc
    return messages


def _root_name(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _first_text(element: ET.Element, local_name: str) -> str | None:
    for candidate in element.iter():
        if _root_name(candidate) == local_name and candidate.text:
            value = candidate.text.strip()
            if value:
                return value
    return None
