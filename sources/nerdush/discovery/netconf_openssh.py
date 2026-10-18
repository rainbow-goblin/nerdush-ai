from __future__ import annotations

import re
import logging
import shlex
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .acquisition_errors import AcquisitionError, safe_detail, transport_reason

logger = logging.getLogger(__name__)

NETCONF_DELIMITER = "]]>]]>"
NETCONF_BASE_NAMESPACE = "urn:ietf:params:xml:ns:netconf:base:1.0"

CLIENT_HELLO = (
    f'<hello xmlns="{NETCONF_BASE_NAMESPACE}">'
    "<capabilities>"
    f"<capability>{NETCONF_BASE_NAMESPACE}</capability>"
    "</capabilities>"
    "</hello>"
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


@dataclass(frozen=True)
class NetconfRequest:
    message_id: str
    body: str


class NetconfRpcError(RuntimeError):
    """A device returned a standards-based ``rpc-error`` reply."""

    # Initialize NetconfRpcError from the supplied settings and collaborators.
    def __init__(self, details: dict[str, Any]) -> None:
        self.details = details
        message = str(details.get("message") or details.get("tag") or "unknown error")
        super().__init__(f"NETCONF RPC error: {message}")


DISCOVERY_REQUESTS = (
    NetconfRequest("nerdush-system-information", "<get-system-information/>"),
    NetconfRequest("nerdush-chassis-inventory", "<get-chassis-inventory/>"),
    NetconfRequest(
        "nerdush-interface-information",
        "<get-interface-information><terse/></get-interface-information>",
    ),
    NetconfRequest(
        "nerdush-lldp-neighbors",
        "<get-lldp-neighbors-information/>",
    ),
    NetconfRequest(
        "nerdush-system-uptime",
        "<get-system-uptime-information/>",
    ),
)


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


# Produce target from inventory for discovery observations.
def target_from_inventory(path: str | Path, host: str) -> NetconfTarget | None:
    needle = str(host).strip().lower()
    matches = [
        target
        for target in inventory_netconf_targets(path)
        if needle in {target.name.lower(), target.host.lower()}
    ]
    return matches[0] if len(matches) == 1 else None


def execute_netconf_requests(
    target: NetconfTarget,
    requests: Iterable[NetconfRequest],
    *,
    ssh_binary: str = "ssh",
    ssh_common_args: str = "-o PubkeyAcceptedAlgorithms=+ssh-rsa",
    timeout_seconds: float = 30.0,
) -> dict[str, ET.Element]:
    """Execute a bounded set of caller-built read-only RPCs in one session."""
    selected = tuple(requests)
    if not selected:
        raise ValueError("at least one NETCONF request is required")
    if len({item.message_id for item in selected}) != len(selected):
        raise ValueError("NETCONF message IDs must be unique")
    command = _ssh_command(
        target,
        ssh_binary=ssh_binary,
        ssh_common_args=ssh_common_args,
    )
    rpc_frames = [
        (
            f'<rpc xmlns="{NETCONF_BASE_NAMESPACE}" '
            f'message-id="{_xml_text(item.message_id)}">{item.body}</rpc>'
        )
        for item in selected
    ]
    payload = NETCONF_DELIMITER.join((CLIENT_HELLO, *rpc_frames, CLOSE_SESSION_RPC, ""))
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
        output = exc.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        # Only complete, delimiter-terminated messages survive a timeout.
        output = output.rsplit(NETCONF_DELIMITER, 1)[0] + NETCONF_DELIMITER if NETCONF_DELIMITER in output else ""
        messages = _netconf_messages(output)
        replies = {str(item.attrib.get("message-id")): item for item in messages
                   if _root_name(item) == "rpc-reply" and item.attrib.get("message-id")}
        if replies and any(_root_name(item) == "hello" for item in messages):
            return replies
        raise AcquisitionError("netconf_ssh_timeout", f"OpenSSH NETCONF timed out after {timeout_seconds:g}s") from exc
    if completed.returncode != 0:
        message = completed.stderr.strip().splitlines()
        detail = message[-1] if message else f"ssh exited {completed.returncode}"
        diagnosis = safe_detail(completed.stderr)
        reason = "netconf_ssh_" + transport_reason(completed.stderr)
        logger.warning("NETCONF SSH failed host=%s user=%s port=%s returncode=%s reason=%s detail=%s",
            target.host, target.user, target.port, completed.returncode, reason, diagnosis)
        raise AcquisitionError(reason, diagnosis or detail[:500])

    messages = _netconf_messages(completed.stdout)
    if not any(_root_name(item) == "hello" for item in messages):
        raise AcquisitionError("netconf_server_hello_missing", "NETCONF server hello was not received")
    return {
        str(item.attrib.get("message-id")): item
        for item in messages
        if _root_name(item) == "rpc-reply" and item.attrib.get("message-id")
    }


def collect_juniper_facts(
    target: NetconfTarget,
    *,
    ssh_binary: str = "ssh",
    ssh_common_args: str = "-o PubkeyAcceptedAlgorithms=+ssh-rsa",
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Collect stable, bounded Junos discovery facts in one NETCONF session."""
    replies = execute_netconf_requests(
        target,
        DISCOVERY_REQUESTS,
        ssh_binary=ssh_binary,
        ssh_common_args=ssh_common_args,
        timeout_seconds=timeout_seconds,
    )
    system = _required_reply(replies, "nerdush-system-information")
    facts: dict[str, Any] = {
        key: value
        for key, value in {
            "ansible_net_hostname": _first_text(system, "host-name"),
            "ansible_net_model": _first_text(system, "hardware-model"),
            "ansible_net_serialnum": _first_text(system, "serial-number"),
            "ansible_net_system": _first_text(system, "os-name") or "Junos",
            "ansible_net_version": _first_text(system, "os-version"),
        }.items()
        if value
    }
    errors: list[dict[str, str]] = []

    chassis = _optional_reply(replies, "nerdush-chassis-inventory", errors)
    if chassis is not None:
        components = _parse_chassis_inventory(chassis)
        if components:
            facts["ansible_net_chassis_inventory"] = components

    interfaces_reply = _optional_reply(replies, "nerdush-interface-information", errors)
    if interfaces_reply is not None:
        facts.update(_parse_interfaces(interfaces_reply))

    lldp = _optional_reply(replies, "nerdush-lldp-neighbors", errors)
    if lldp is not None:
        neighbors = _parse_lldp_neighbors(lldp)
        if neighbors:
            facts["ansible_net_neighbors"] = neighbors

    uptime = _optional_reply(replies, "nerdush-system-uptime", errors)
    if uptime is not None:
        uptime_facts = {
            key: value
            for key, value in {
                "current_time": _first_text(uptime, "current-time"),
                "system_booted_time": _first_text(uptime, "system-booted-time"),
                "uptime": _first_text(uptime, "up-time"),
            }.items()
            if value
        }
        if uptime_facts:
            facts["ansible_net_uptime"] = uptime_facts

    if errors:
        facts["ansible_net_discovery_warnings"] = errors
    return facts


# Collect inventory juniper facts.
def collect_inventory_juniper_facts(
    inventory_path: str | Path,
    *,
    ssh_binary: str = "ssh",
    ssh_common_args: str = "-o PubkeyAcceptedAlgorithms=+ssh-rsa",
    timeout_seconds: float = 30.0,
    forks: int = 4,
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
            except Exception as exc:  # noqa: BLE001 - isolate one failed target
                failures.append(
                    {
                        "host": target.name,
                        "event": "openssh_netconf_failed",
                        "message": str(exc)[:500],
                    }
                )
    return facts, sorted(failures, key=lambda item: item["host"])


def xml_reply_data(reply: ET.Element) -> Any:
    """Convert the complete payload of an RPC reply to JSON-compatible data."""
    error = _rpc_error_details(reply)
    if error is not None:
        raise NetconfRpcError(error)
    children = [child for child in reply if _root_name(child) != "rpc-error"]
    if not children:
        return {}
    if len(children) == 1:
        return {_root_name(children[0]): _element_data(children[0], depth=0)}
    grouped: dict[str, list[Any]] = {}
    for child in children:
        grouped.setdefault(_root_name(child), []).append(_element_data(child, depth=0))
    result = {key: items[0] if len(items) == 1 else items for key, items in grouped.items()}
    return result


# Handle the Telegram /_ssh command.
def _ssh_command(
    target: NetconfTarget,
    *,
    ssh_binary: str,
    ssh_common_args: str,
) -> list[str]:
    return [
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


# Produce required reply for discovery observations.
def _required_reply(replies: Mapping[str, ET.Element], message_id: str) -> ET.Element:
    reply = replies.get(message_id)
    if reply is None:
        raise RuntimeError(f"{message_id} reply was not received")
    error = _rpc_error(reply)
    if error:
        raise RuntimeError(f"NETCONF RPC error: {error}")
    return reply


# Produce optional reply for discovery observations.
def _optional_reply(
    replies: Mapping[str, ET.Element],
    message_id: str,
    errors: list[dict[str, str]],
) -> ET.Element | None:
    reply = replies.get(message_id)
    if reply is None:
        errors.append({"rpc": message_id, "error": "reply_not_received"})
        return None
    error = _rpc_error(reply)
    if error:
        errors.append({"rpc": message_id, "error": error[:300]})
        return None
    return reply


# Parse chassis inventory.
def _parse_chassis_inventory(reply: ET.Element) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []

    # Produce visit for discovery observations.
    def visit(item: ET.Element, parents: tuple[str, ...]) -> None:
        tag = _root_name(item)
        component = tag == "chassis" or re.fullmatch(
            r"chassis-(?:sub-)*module", tag
        ) is not None
        name = _direct_text(item, "name") if component else None
        path = (*parents, name) if name else parents
        if component:
            selected = {
                key: value
                for key, value in {
                    "name": name,
                    "path": " / ".join(path) if path else None,
                    "description": _direct_text(item, "description"),
                    "serial_number": _direct_text(item, "serial-number"),
                    "part_number": _direct_text(item, "part-number"),
                    "model_number": _direct_text(item, "model-number"),
                    "version": _direct_text(item, "version"),
                    "clei": _direct_text(item, "clei-code"),
                }.items()
                if value
            }
            if selected:
                result.append(selected)
        for child in item:
            visit(child, path)

    visit(reply, ())
    return result


# Parse interfaces.
def _parse_interfaces(reply: ET.Element) -> dict[str, Any]:
    from .netconf_inventory import interface_rows

    names: list[str] = []
    facts: dict[str, Any] = {}
    for physical in _elements(reply, "physical-interface"):
        _add_interface_fact(names, facts, physical)
        for logical in _direct_children(physical, "logical-interface"):
            _add_interface_fact(names, facts, logical, parent=physical)
    if names:
        facts["ansible_interfaces"] = names
    facts["netconf_interfaces"] = interface_rows(reply)
    return facts


# Add interface fact.
def _add_interface_fact(
    names: list[str],
    facts: dict[str, Any],
    item: ET.Element,
    *,
    parent: ET.Element | None = None,
) -> None:
    name = _direct_text(item, "name")
    if not name or name in names:
        return
    oper_status = _direct_text(item, "oper-status")
    admin_status = _direct_text(item, "admin-status")
    source = parent if parent is not None else item
    data: dict[str, Any] = {
        "active": oper_status == "up",
        "admin_status": admin_status,
        "oper_status": oper_status,
        "description": _direct_text(item, "description")
        or _direct_text(source, "description"),
        "macaddress": _direct_text(source, "current-physical-address")
        or _direct_text(source, "hardware-physical-address"),
        "mtu": _integer(_direct_text(source, "mtu")),
        "speed": _direct_text(source, "speed"),
        "link_type": _direct_text(source, "link-level-type"),
        "parent": _direct_text(parent, "name") if parent is not None else None,
    }
    addresses: list[dict[str, Any]] = []
    def local_addresses(node):
        for child in node:
            if _root_name(child) == "logical-interface":
                continue
            if _root_name(child) == "ifa-local":
                yield child
            else:
                yield from local_addresses(child)

    for candidate in local_addresses(item):
        raw = (candidate.text or "").strip()
        if not raw:
            continue
        address, _, prefix = raw.partition("/")
        family = "ipv6" if ":" in address else "ipv4"
        entry: dict[str, Any] = {"address": address, "family": family}
        if prefix.isdigit():
            entry["prefix_length"] = int(prefix)
        if entry not in addresses:
            addresses.append(entry)
    if addresses:
        data["addresses"] = addresses
        for family in ("ipv4", "ipv6"):
            first = next(
                (entry for entry in addresses if entry["family"] == family),
                None,
            )
            if first is not None:
                data[family] = {
                    key: value for key, value in first.items() if key != "family"
                }
    names.append(name)
    facts[f"ansible_{name.replace('-', '_')}"] = {
        key: value for key, value in data.items() if value is not None
    }


# Parse lldp neighbors.
def _parse_lldp_neighbors(reply: ET.Element) -> list[dict[str, str]]:
    from .netconf_inventory import contexts

    result: list[dict[str, str]] = []
    scope = contexts(reply)
    for item in _elements(reply, "lldp-neighbor-information"):
        selected = {
            key: value
            for key, value in {
                "local_interface": _first_text(item, "lldp-local-interface")
                or _first_text(item, "lldp-local-port-id"),
                "parent_interface": _first_text(
                    item, "lldp-local-parent-interface-name"
                ),
                "remote_system": _first_text(item, "lldp-remote-system-name"),
                "remote_chassis_id": _first_text(item, "lldp-remote-chassis-id"),
                "remote_port_id": _first_text(item, "lldp-remote-port-id"),
                "remote_port_description": _first_text(
                    item, "lldp-remote-port-description"
                ),
                "remote_system_description": _first_text(item, "lldp-remote-system-description"),
                "remote_chassis_subtype": _first_text(item, "lldp-remote-chassis-id-subtype"),
                "remote_port_subtype": _first_text(item, "lldp-remote-port-id-subtype"),
                "source_context": scope[item],
                "remote_management_address": ",".join(
                    (node.text or "").strip() for node in _elements(item, "lldp-remote-management-address")
                    if (node.text or "").strip()),
            }.items()
            if value
        }
        if selected:
            result.append(selected)
    return result


# Produce netconf messages for discovery observations.
def _netconf_messages(output: str) -> list[ET.Element]:
    messages: list[ET.Element] = []
    for frame in output.split(NETCONF_DELIMITER):
        fragment = frame.strip()
        starts = [
            position
            for position in (fragment.find("<hello"), fragment.find("<rpc-reply"))
            if position >= 0
        ]
        if not starts:
            continue
        try:
            messages.append(ET.fromstring(fragment[min(starts) :]))
        except ET.ParseError as exc:
            raise RuntimeError("invalid XML received from NETCONF") from exc
    return messages


# Produce element data for discovery observations.
def _element_data(element: ET.Element, *, depth: int) -> Any:
    children = list(element)
    text = (element.text or "").strip()
    if not children and not element.attrib:
        return text
    grouped: dict[str, list[Any]] = {}
    for child in children:
        grouped.setdefault(_root_name(child), []).append(
            _element_data(child, depth=depth + 1)
        )
    result: dict[str, Any] = {
        key: values[0] if len(values) == 1 else values
        for key, values in grouped.items()
    }
    if text:
        result["_text"] = text
    if element.attrib:
        result["_attributes"] = dict(element.attrib)
    return result


# Produce rpc error for discovery observations.
def _rpc_error(reply: ET.Element) -> str | None:
    details = _rpc_error_details(reply)
    if details is None:
        return None
    return str(details.get("message") or details.get("tag") or "unknown error")


# Produce rpc error details for discovery observations.
def _rpc_error_details(reply: ET.Element) -> dict[str, Any] | None:
    error = next(_elements(reply, "rpc-error"), None)
    if error is None:
        return None
    details: dict[str, Any] = {}
    for xml_name, result_name in (
        ("error-type", "type"),
        ("error-tag", "tag"),
        ("error-severity", "severity"),
        ("error-path", "path"),
        ("error-message", "message"),
    ):
        value = _direct_text(error, xml_name)
        if value:
            details[result_name] = value[:500]
    info = next(
        (child for child in error if _root_name(child) == "error-info"),
        None,
    )
    if info is not None:
        details["info"] = _element_data(info, depth=0)
    return details or {"message": "unspecified NETCONF RPC error"}


# Produce root name for discovery observations.
def _root_name(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


# Produce elements for discovery observations.
def _elements(element: ET.Element, *local_names: str) -> Iterable[ET.Element]:
    allowed = set(local_names)
    return (item for item in element.iter() if _root_name(item) in allowed)


# Produce direct children for discovery observations.
def _direct_children(element: ET.Element, local_name: str) -> list[ET.Element]:
    return [child for child in element if _root_name(child) == local_name]


# Format the direct text from element and local_name.
def _direct_text(element: ET.Element | None, local_name: str) -> str | None:
    if element is None:
        return None
    for child in element:
        if _root_name(child) == local_name and child.text:
            value = child.text.strip()
            if value:
                return value
    return None


# Format the first text from element and local_name.
def _first_text(element: ET.Element, local_name: str) -> str | None:
    for candidate in element.iter():
        if _root_name(candidate) == local_name and candidate.text:
            value = candidate.text.strip()
            if value:
                return value
    return None


# Produce integer for discovery observations.
def _integer(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


# Format the xml text from value.
def _xml_text(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )
