from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from fnmatch import fnmatchcase
from typing import Any

HARDWARE_SCHEMA_VERSION = 1
_SECRET_KEY_RE = re.compile(
    r"password|passphrase|secret|token|private[_-]?key|api[_-]?key|vault|credential",
    re.IGNORECASE,
)

_SECTION_PREFIXES = {
    "identity": (
        "ansible_bios_",
        "ansible_board_",
        "ansible_chassis_",
        "ansible_form_factor",
        "ansible_machine",
        "ansible_product_",
        "ansible_system_vendor",
    ),
    "cpu": (
        "ansible_architecture",
        "ansible_machine",
        "ansible_processor",
        "ansible_processor_",
        "ansible_userspace_",
    ),
    "memory": (
        "ansible_mem",
        "ansible_memory_",
        "ansible_swap",
    ),
    "storage": (
        "ansible_device_links",
        "ansible_devices",
        "ansible_lvm",
        "ansible_mounts",
    ),
    "network": (
        "ansible_all_ipv4_addresses",
        "ansible_all_ipv6_addresses",
        "ansible_default_ipv",
        "ansible_dns",
        "ansible_domain",
        "ansible_fqdn",
        "ansible_hostname",
        "ansible_interfaces",
    ),
    "os": (
        "ansible_apparmor",
        "ansible_cmdline",
        "ansible_distribution",
        "ansible_fips",
        "ansible_kernel",
        "ansible_os_family",
        "ansible_pkg_mgr",
        "ansible_selinux",
        "ansible_service_mgr",
        "ansible_system",
        "ansible_uptime_seconds",
    ),
    "virtualization": ("ansible_virtualization_",),
}


def sanitize_hardware_facts(value: Any, *, key: str = "") -> Any:
    """Keep the complete collector payload while redacting secret-bearing fields."""

    if key and _SECRET_KEY_RE.search(key):
        return "<redacted>"
    if isinstance(value, Mapping):
        return {
            str(item_key): sanitize_hardware_facts(item, key=str(item_key))
            for item_key, item in value.items()
        }
    if isinstance(value, list):
        return [sanitize_hardware_facts(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize_hardware_facts(item) for item in value]
    return value


# Produce hardware summary for versioned topology queries.
def hardware_summary(facts: Mapping[str, Any]) -> dict[str, Any]:
    devices = facts.get("ansible_devices")
    devices = devices if isinstance(devices, Mapping) else {}
    processors = facts.get("ansible_processor")
    processors = processors if isinstance(processors, list) else []
    processor_models = []
    for item in processors:
        text = str(item).strip()
        if text and text not in processor_models and not text.isdigit():
            processor_models.append(text)
    return {
        "system_vendor": facts.get("ansible_system_vendor"),
        "product_name": facts.get("ansible_product_name")
        or facts.get("ansible_net_model"),
        "product_version": facts.get("ansible_product_version"),
        "product_serial": facts.get("ansible_product_serial")
        or facts.get("ansible_net_serialnum"),
        "product_uuid": facts.get("ansible_product_uuid"),
        "board_vendor": facts.get("ansible_board_vendor"),
        "board_name": facts.get("ansible_board_name"),
        "board_serial": facts.get("ansible_board_serial"),
        "bios_vendor": facts.get("ansible_bios_vendor"),
        "bios_version": facts.get("ansible_bios_version"),
        "bios_date": facts.get("ansible_bios_date"),
        "chassis_vendor": facts.get("ansible_chassis_vendor"),
        "chassis_serial": facts.get("ansible_chassis_serial"),
        "form_factor": facts.get("ansible_form_factor"),
        "architecture": facts.get("ansible_architecture"),
        "processor_models": processor_models,
        "processor_count": facts.get("ansible_processor_count"),
        "processor_cores": facts.get("ansible_processor_cores"),
        "processor_threads_per_core": facts.get(
            "ansible_processor_threads_per_core"
        ),
        "processor_vcpus": facts.get("ansible_processor_vcpus"),
        "memory_mb": facts.get("ansible_memtotal_mb"),
        "storage_devices": len(devices),
        "fact_count": len(facts),
    }


def _hardware_candidate_rank(
    node: Mapping[str, Any],
    fact_name: str,
    raw_facts: Mapping[str, Any],
    match_kind: str,
) -> tuple[int, int, str]:
    """Rank duplicate collectors deterministically for one canonical host."""

    selected = str(fact_name).strip()
    normalized = selected.lower()
    canonical_name = str(node.get("name") or "").strip().lower()
    attributes = node.get("attributes", {})
    attributes = attributes if isinstance(attributes, Mapping) else {}
    inventory_name = str(
        attributes.get("ansible_inventory_name") or ""
    ).strip().lower()
    try:
        ipaddress.ip_address(selected)
        is_ip_address = True
    except ValueError:
        is_ip_address = False

    if normalized == canonical_name:
        priority = 0
    elif inventory_name and normalized == inventory_name:
        priority = 1
    elif match_kind == "identity" and not is_ip_address:
        priority = 2
    elif match_kind == "identity":
        priority = 3
    else:
        priority = 4
    return priority, -len(raw_facts), normalized


def matched_hardware_collectors(
    documents: Mapping[str, Mapping[str, Any]],
) -> set[str]:
    """Return every collector input successfully joined to a canonical host."""

    matched: set[str] = set()
    for document in documents.values():
        collectors = document.get("collector_hosts")
        if isinstance(collectors, (list, tuple, set)):
            matched.update(
                str(item) for item in collectors if str(item).strip()
            )
            continue
        collector = str(document.get("collector_host") or "").strip()
        if collector:
            matched.add(collector)
    return matched


# Build hardware documents.
def build_hardware_documents(
    graph: Mapping[str, Any],
    facts_by_host: Mapping[str, Mapping[str, Any]],
    *,
    observed_at: str,
) -> dict[str, dict[str, Any]]:
    hosts = [
        item for item in graph.get("nodes", []) if item.get("type") == "host"
    ]
    identities: dict[str, dict[str, Mapping[str, Any]]] = {}
    for node in hosts:
        attributes = node.get("attributes", {})
        values = [node.get("name"), node.get("id"), *node.get("aliases", [])]
        if isinstance(attributes, Mapping):
            values.extend(
                [attributes.get("address"), attributes.get("ansible_host")]
            )
        for value in values:
            selected = str(value or "").strip().lower()
            if selected:
                identities.setdefault(selected, {})[str(node["id"])] = node

    candidates_by_node: dict[
        str,
        list[tuple[str, Mapping[str, Any], Mapping[str, Any], str]],
    ] = {}
    for fact_name, raw_facts in facts_by_host.items():
        selected_fact_name = str(fact_name)
        default_ipv4 = raw_facts.get("ansible_default_ipv4", {})
        address = (
            str(default_ipv4.get("address") or "").strip()
            if isinstance(default_ipv4, Mapping)
            else ""
        )
        matches = list(
            identities.get(selected_fact_name.strip().lower(), {}).values()
        )
        match_kind = "identity"
        if len(matches) != 1 and address:
            matches = list(identities.get(address.lower(), {}).values())
            match_kind = "default_ipv4"
        if len(matches) != 1:
            continue
        node = matches[0]
        candidates_by_node.setdefault(str(node["id"]), []).append(
            (selected_fact_name, raw_facts, node, match_kind)
        )

    documents: dict[str, dict[str, Any]] = {}
    for node_id, candidates in candidates_by_node.items():
        fact_name, raw_facts, node, _match_kind = min(
            candidates,
            key=lambda item: _hardware_candidate_rank(
                item[2], item[0], item[1], item[3]
            ),
        )
        collector_hosts = sorted(
            {item[0] for item in candidates},
            key=str.casefold,
        )
        sanitized = sanitize_hardware_facts(raw_facts)
        source = (
            "openssh_netconf"
            if raw_facts.get("ansible_net_system")
            else "ansible_setup"
        )
        documents[node_id] = {
            "schema": f"hardware-inventory/v{HARDWARE_SCHEMA_VERSION}",
            "generation": graph.get("generation"),
            "observed_at": observed_at,
            "source": source,
            "collector_host": fact_name,
            "collector_hosts": collector_hosts,
            "host": {
                "id": node_id,
                "name": node.get("name"),
                "aliases": list(node.get("aliases", [])),
                "address": (
                    node.get("attributes", {}).get("address")
                    if isinstance(node.get("attributes"), Mapping)
                    else None
                ),
            },
            "summary": hardware_summary(raw_facts),
            "facts": sanitized,
        }
    return documents


# Select hardware section.
def select_hardware_section(
    document: Mapping[str, Any], section: str
) -> dict[str, Any]:
    selected = str(section or "summary").strip().lower()
    if selected == "all":
        return dict(document)
    base = {key: value for key, value in document.items() if key != "facts"}
    if selected == "summary":
        return base
    prefixes = _SECTION_PREFIXES.get(selected)
    if prefixes is None:
        return {
            "error": "unsupported_hardware_section",
            "section": selected,
            "available_sections": ["summary", *_SECTION_PREFIXES, "all"],
        }
    facts = document.get("facts", {})
    facts = facts if isinstance(facts, Mapping) else {}
    interface_keys = {
        f"ansible_{str(item).replace('-', '_')}"
        for item in facts.get("ansible_interfaces", [])
    }
    base["section"] = selected
    base["facts"] = {
        key: value
        for key, value in facts.items()
        if any(key == prefix or key.startswith(prefix) for prefix in prefixes)
        or (selected == "network" and key in interface_keys)
    }
    return base


def select_fact_paths(
    facts: Mapping[str, Any], patterns: list[str]
) -> dict[str, Any]:
    """Select arbitrary fact paths with shell-style wildcards."""

    selected: dict[str, Any] = {}

    # Produce walk for versioned topology queries.
    def walk(value: Any, path: str) -> None:
        if path and any(fnmatchcase(path, pattern) for pattern in patterns):
            selected[path] = value
            return
        if isinstance(value, Mapping):
            for key, item in value.items():
                walk(item, f"{path}.{key}" if path else str(key))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                walk(item, f"{path}.{index}" if path else str(index))

    walk(facts, "")
    return selected


def search_inventory_value(
    value: Any,
    query: str,
    *,
    path: str = "",
    limit: int = 100,
) -> tuple[list[dict[str, Any]], bool]:
    """Search keys and scalar values recursively without returning whole payloads."""

    needle = str(query).strip().lower()
    compact_needle = re.sub(r"[^0-9a-f]", "", needle)
    mac_search = len(compact_needle) == 12
    matches: list[dict[str, Any]] = []
    truncated = False

    # Check matched for versioned topology queries.
    def matched(selected_path: str, item: Any) -> bool:
        haystack = f"{selected_path} {item}".lower()
        if needle in haystack:
            return True
        if mac_search:
            compact_haystack = re.sub(r"[^0-9a-f]", "", haystack)
            return compact_needle in compact_haystack
        return False

    # Produce walk for versioned topology queries.
    def walk(item: Any, selected_path: str) -> None:
        nonlocal truncated
        if len(matches) >= limit:
            truncated = True
            return
        if isinstance(item, Mapping):
            for key, nested in item.items():
                child = f"{selected_path}.{key}" if selected_path else str(key)
                walk(nested, child)
                if truncated:
                    return
        elif isinstance(item, list):
            for index, nested in enumerate(item):
                child = f"{selected_path}.{index}" if selected_path else str(index)
                walk(nested, child)
                if truncated:
                    return
        elif matched(selected_path, item):
            matches.append({"path": selected_path, "value": item})

    walk(value, path)
    return matches, truncated
