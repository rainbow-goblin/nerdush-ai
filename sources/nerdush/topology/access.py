"""Derive how Nerdush must talk to one machine.

The access method answers a different question from the operating system, from
the criticality and from the purpose. Deriving it from a single label loses
hosts whose label is missing, so the sources are consulted in order of how
directly each one identifies the device.
"""

from __future__ import annotations

import binascii
import re
from collections.abc import Mapping
from typing import Any

#: Enterprise numbers under ``1.3.6.1.4.1`` that decide the access method.
_ENTERPRISE_METHODS: tuple[tuple[str, str], ...] = (
    ("1.3.6.1.4.1.2636", "junos"),
    ("1.3.6.1.4.1.12356", "snmp"),
    ("1.3.6.1.4.1.11", "snmp"),
    ("1.3.6.1.4.1.25506", "snmp"),
    ("1.3.6.1.4.1.10876", "snmp"),
)

_OS_FAMILY_METHODS: Mapping[str, str] = {
    "linux": "linux",
    "freebsd": "freebsd",
    "windows": "windows",
    "darwin": "linux",
}

_OS_LABEL_KEYS = (
    "cmk/os_family",
    "cmk/os_type",
    "cmk/os_platform",
    "cmk/os_name",
    "cmk/agent_os",
)

_HEX_PREFIX = re.compile(r"^0x([0-9a-fA-F]{2,})$")

#: Every method Nerdush can express, with its parent group where one applies.
METHOD_PARENTS: Mapping[str, str | None] = {
    "linux": None,
    "freebsd": None,
    "pfsense": "freebsd",
    "truenas": "freebsd",
    "windows": None,
    "junos": None,
    "snmp": None,
}

UNCLASSIFIED = "unclassified"


def decode_snmp_text(value: Any) -> str:
    """Return readable text for one SNMP octet string.

    ``pysnmp`` renders values containing non-printable octets as ``0x…`` when
    MIB lookup is disabled, which is how HPE Comware reports ``sysDescr``.
    """
    text = str(value or "").strip()
    if match := _HEX_PREFIX.match(text):
        try:
            decoded = binascii.unhexlify(match.group(1))
        except (binascii.Error, ValueError):
            return text
        return decoded.decode("utf-8", errors="replace").strip("\x00").strip()
    return text


# Build the method from object id from sys_object_id.
def _method_from_object_id(sys_object_id: Any) -> str | None:
    oid = str(sys_object_id or "").strip()
    if not oid:
        return None
    for prefix, method in _ENTERPRISE_METHODS:
        if oid == prefix or oid.startswith(prefix + "."):
            return method
    return None


# Produce method from description for versioned topology queries.
def _method_from_description(description: str, platform_hint: str) -> str | None:
    lowered = f"{description} {platform_hint}".lower()
    if "pfsense" in lowered:
        return "pfsense"
    if "truenas" in lowered or "freenas" in lowered:
        return "truenas"
    if "junos" in lowered:
        return "junos"
    if "freebsd" in lowered:
        return "freebsd"
    if "windows" in lowered:
        return "windows"
    if "linux" in lowered:
        return "linux"
    return None


def derive_access_method(node: Mapping[str, Any]) -> dict[str, Any]:
    """Decide the single access method for one host node.

    Returns the method, the source that decided it and what was consulted, so
    an unclassified host can be reported with a reason instead of vanishing.
    """
    attributes = node.get("attributes") or {}
    probes = attributes.get("probes") or {}
    snmp = probes.get("snmp") if isinstance(probes.get("snmp"), Mapping) else {}
    checkmk_agent = (
        probes.get("checkmk_agent")
        if isinstance(probes.get("checkmk_agent"), Mapping)
        else {}
    )
    labels = attributes.get("checkmk_labels") or {}
    facts = attributes.get("facts") or {}
    platform_hint = str(attributes.get("nerdush_platform") or "")
    considered: list[str] = []

    if platform_hint and (method := _method_from_description("", platform_hint)):
        return _result(method, "inventory_platform", considered)
    considered.append("inventory_platform")

    for key in _OS_LABEL_KEYS:
        family = str(labels.get(key) or "").strip().lower()
        if method := _OS_FAMILY_METHODS.get(family):
            return _result(method, "checkmk_os_family", considered)
    considered.append("checkmk_os_family")

    agent_os = str(checkmk_agent.get("agent_os") or "").strip()
    if method := _method_from_description(agent_os, ""):
        return _result(method, "checkmk_agent_os", considered)
    considered.append("checkmk_agent_os")

    if facts.get("net_serial"):
        return _result("junos", "netconf_facts", considered)
    considered.append("netconf_facts")

    # A Check_MK agent identifies the operating system directly. A generic
    # vendor enterprise OID may describe a server's management agent as HP,
    # Dell, etc. and must not demote that Linux server to SNMP-only access.
    if method := _method_from_object_id(snmp.get("sys_object_id")):
        return _result(method, "sys_object_id", considered)
    considered.append("sys_object_id")

    description = decode_snmp_text(snmp.get("sys_description"))
    system = str(facts.get("system") or "").strip()
    if method := _method_from_description(description, system):
        source = "ansible_facts" if system else "snmp_sys_description"
        return _result(method, source, considered)
    considered.append("ansible_facts")

    # The fingerprint names a vendor; the device type only names a role, so a
    # switch of unknown make falls back to SNMP only after the vendor is missing.
    if method := _method_from_description(_nmap_os_text(attributes), ""):
        return _result(method, "nmap_fingerprint", considered)
    considered.append("nmap_fingerprint")

    if str(labels.get("cmk/device_type") or "").strip().lower() == "switch":
        return _result("snmp", "checkmk_device_type", considered)
    considered.append("checkmk_device_type")

    return _result(UNCLASSIFIED, None, considered)


def _nmap_os_text(attributes: Mapping[str, Any]) -> str:
    """Flatten the Nmap OS fingerprint into one searchable string."""
    nmap = attributes.get("nmap")
    if not isinstance(nmap, Mapping):
        return ""
    os_block = nmap.get("os")
    if not isinstance(os_block, Mapping):
        return str(nmap.get("os_family") or "")
    parts = [str(os_block.get("name") or "")]
    for item in os_block.get("classes", []) or []:
        if isinstance(item, Mapping):
            parts.extend(str(item.get(key) or "") for key in ("osfamily", "vendor"))
    return " ".join(part for part in parts if part)


# Produce result for versioned topology queries.
def _result(method: str, source: str | None, considered: list[str]) -> dict[str, Any]:
    return {
        "method": method,
        "decided_by": source,
        "considered": list(considered),
    }


def method_groups(method: str) -> list[str]:
    """Return the method group and every parent group it belongs to."""
    if method == UNCLASSIFIED:
        return []
    groups = [method]
    parent = METHOD_PARENTS.get(method)
    while parent:
        groups.append(parent)
        parent = METHOD_PARENTS.get(parent)
    return groups
