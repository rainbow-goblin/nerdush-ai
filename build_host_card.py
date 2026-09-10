"""Build one complete host card from every source, expanding every branch.

Nothing is summarised away. A branch is a value, a way to fetch it, a statement
that it does not apply here, or a statement that we have not implemented it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

# Properties of the account that ran the collection and Ansible's own bookkeeping.
# They describe the collection, not the machine.
_NOT_ABOUT_THE_MACHINE = {
    "ansible_effective_group_id",
    "ansible_effective_user_id",
    "ansible_real_group_id",
    "ansible_real_user_id",
    "ansible_user_dir",
    "ansible_user_gecos",
    "ansible_user_gid",
    "ansible_user_id",
    "ansible_user_shell",
    "ansible_user_uid",
    "ansible_distribution_file_parsed",
    "ansible_distribution_file_path",
    "ansible_distribution_file_search_string",
    "ansible_distribution_file_variety",
    "module_setup",
}

# Facts that describe how the collection reached the machine.
_ABOUT_THE_COLLECTION = {
    "ansible_env",
    "gather_subset",
    "discovered_interpreter_python",
    "ansible_date_time",
}

_VOLATILE_SERVICES = {
    "cpu_utilization": "CPU utilization",
    "cpu_load": "CPU load",
    "memory_usage": "Memory",
    "filesystem_usage": "Filesystem",
    "disk_io": "Disk IO",
    "interface_traffic": "Interface",
    "zfs_pools": "zpool status",
    "zfs_arc": "ZFS arc cache",
    "raid": "RAID pysical disk",
    "temperature": "Temperature Zone",
    "ipmi": "IPMI Sensor Summary",
    "uptime": "Uptime",
    "ntp": "NTP Time",
}


def value(item: Any, source: str, observed_at: str) -> dict[str, Any]:
    return {
        "state": "value",
        "value": item,
        "type": _type_name(item),
        "source": source,
        "observed_at": observed_at,
    }


def fetch(candidates: list[dict[str, Any]], reason: str = "") -> dict[str, Any]:
    branch: dict[str, Any] = {"state": "fetch", "candidates": candidates}
    if reason:
        branch["reason"] = reason
    return branch


def not_applicable(reason: str) -> dict[str, Any]:
    return {"state": "not_applicable", "reason": reason}


def not_implemented(reason: str) -> dict[str, Any]:
    return {"state": "not_implemented", "reason": reason}


def fact_name(key: str) -> str:
    """Drop the collector prefix: provenance is recorded in the branch itself."""
    return key[len("ansible_") :] if key.startswith("ansible_") else key


def _type_name(item: Any) -> str:
    if isinstance(item, bool):
        return "bool"
    if isinstance(item, Mapping):
        return "dict"
    if isinstance(item, list):
        return "list"
    if item is None:
        return "null"
    return type(item).__name__


def build_card(
    host: str,
    *,
    facts: Mapping[str, Any],
    node: Mapping[str, Any],
    services: list[Mapping[str, Any]],
    probe: Mapping[str, Any],
    generation: str,
    observed_at: str,
) -> dict[str, Any]:
    attributes = node.get("attributes") or {}
    platform_family = _platform_family(attributes, facts)
    linux_like = platform_family in {"linux", "freebsd", "truenas"}

    card: dict[str, Any] = {
        "schema": "host-card/v3",
        "host": host,
        "generation": generation,
        "platform_family": platform_family,
    }

    # Every collected fact, expanded, nothing dropped.
    collected: dict[str, Any] = {}
    collection_facts: dict[str, Any] = {}
    excluded: dict[str, Any] = {}
    for key in sorted(facts):
        if key in _NOT_ABOUT_THE_MACHINE:
            excluded[fact_name(key)] = {
                "state": "not_applicable",
                "reason": "property of the collecting account or an Ansible bookkeeping field",
            }
        elif key in _ABOUT_THE_COLLECTION:
            collection_facts[fact_name(key)] = value(
                facts[key], "ansible_setup", observed_at
            )
        else:
            collected[fact_name(key)] = value(facts[key], "ansible_setup", observed_at)
    card["facts"] = collected

    # Identity, named after the source that provides it.
    card["identity"] = _identity(attributes, facts, observed_at, platform_family)

    # Every Check_MK service on this host, expanded, with its state.
    card["services"] = _services(services, observed_at)

    # Volatile values: which service or tool answers, and how fresh each is.
    card["volatile"] = _volatile(host, services, platform_family, linux_like)

    card["capabilities"] = _capabilities(probe, observed_at)
    card["management"] = _management(attributes, observed_at)
    card["collection"] = {
        "facts": collection_facts,
        "excluded": excluded,
        "sources": attributes.get("collection", {}) or {"observed_at": observed_at},
    }
    card["completeness"] = _completeness(card)
    return card


def _platform_family(attributes: Mapping[str, Any], facts: Mapping[str, Any]) -> str:
    labels = attributes.get("checkmk_labels") or {}
    for key in ("cmk/os_family", "cmk/os_type"):
        if family := str(labels.get(key) or "").strip().lower():
            return family
    return str(facts.get("ansible_system") or "unknown").lower()


def _identity(
    attributes: Mapping[str, Any],
    facts: Mapping[str, Any],
    observed_at: str,
    family: str,
) -> dict[str, Any]:
    identity: dict[str, Any] = {
        "canonical_name": value(attributes.get("canonical_name"), "checkmk", observed_at)
    }
    for key in (
        "ansible_product_uuid",
        "ansible_product_serial",
        "ansible_board_serial",
        "ansible_chassis_serial",
        "ansible_machine_id",
        "ansible_ssh_host_key_rsa_public",
        "ansible_ssh_host_key_ecdsa_public",
        "ansible_ssh_host_key_ed25519_public",
        "ansible_fqdn",
        "ansible_hostname",
        "ansible_nodename",
    ):
        name = fact_name(key)
        if key in facts:
            identity[name] = value(facts[key], "ansible_setup", observed_at)
        elif family in {"junos", "snmp", "windows", "pfsense"}:
            identity[name] = not_applicable(
                f"{name} comes from ansible_setup; this platform is not reached that way"
            )
        else:
            identity[name] = not_implemented(
                f"{name} is collectable here but was absent from the observation"
            )
    identity["net_serialnum"] = (
        value(facts["ansible_net_serialnum"], "openssh_netconf", observed_at)
        if "ansible_net_serialnum" in facts
        else not_applicable("netconf device fact; this host is not a netconf device")
    )
    identity["aliases"] = {
        "state": "value",
        "type": "list",
        "source": "graph",
        "observed_at": observed_at,
        "value": [
            {"name": alias, "valid": "ocp4.internal" not in str(alias)}
            for alias in (attributes.get("aliases") or [])
        ],
    }
    return identity


def _services(services: list[Mapping[str, Any]], observed_at: str) -> dict[str, Any]:
    entries = []
    for service in sorted(services, key=lambda item: str(item.get("description"))):
        entry = {
            "description": service.get("description"),
            "state": service.get("state"),
            "hard_state": service.get("hard_state"),
            "groups": service.get("groups") or [],
            "labels": service.get("labels") or {},
            "plugin_output": not_implemented(
                "inventory_snapshot does not request the plugin_output column"
            ),
        }
        entries.append(entry)
    counts: dict[str, int] = {}
    for entry in entries:
        counts[str(entry["state"])] = counts.get(str(entry["state"]), 0) + 1
    return {
        "state": "value",
        "source": "checkmk_livestatus",
        "observed_at": observed_at,
        "count": len(entries),
        "by_state": counts,
        "value": entries,
    }


def _volatile(
    host: str,
    services: list[Mapping[str, Any]],
    family: str,
    linux_like: bool,
) -> dict[str, Any]:
    present = {str(item.get("description")) for item in services}
    branches: dict[str, Any] = {}
    for name, service_prefix in _VOLATILE_SERVICES.items():
        candidates = []
        matched = sorted(item for item in present if item.startswith(service_prefix))
        if matched:
            candidates.append(
                {
                    "source": "checkmk",
                    "services": matched,
                    "tool": "get_host_context",
                    "arguments": {"host": host},
                    "freshness_seconds": 60,
                }
            )
        if linux_like and name in {"cpu_utilization", "memory_usage", "cpu_load"}:
            candidates.append(
                {
                    "source": "linux_ssh",
                    "tool": "get_linux_diagnostics",
                    "arguments": {"host": host, "diagnostic": name.split("_")[0]},
                    "freshness_seconds": 0,
                }
            )
        branches[name] = (
            fetch(candidates)
            if candidates
            else not_applicable(
                f"no {service_prefix} service on this host and no collector for {family}"
            )
        )

    branches["logs"] = (
        fetch(
            [
                {
                    "source": "linux_ssh",
                    "tool": "search_linux_log_anomalies",
                    "arguments": {"host": host, "since_minutes": 360},
                    "modes": ["anomalies", "all"],
                    "freshness_seconds": 0,
                }
            ]
        )
        if family == "linux"
        else not_implemented(
            f"journals exist on {family} but no collector reaches them; "
            "search_linux_log_anomalies is linux only"
        )
    )
    branches["diagnostics"] = (
        fetch(
            [
                {
                    "source": "linux_ssh",
                    "tool": "get_linux_diagnostics",
                    "arguments": {"host": host, "diagnostic": "pressure"},
                    "allowed": [
                        "cpu", "memory", "pressure", "cgroups", "network_stack",
                        "sockets", "firewall", "conntrack", "services", "timers",
                        "virtualization", "lldp", "checkmk_agent",
                    ],
                    "freshness_seconds": 0,
                }
            ]
        )
        if family == "linux"
        else not_implemented(f"no diagnostic collector for {family}")
    )
    branches["zfs_datasets"] = not_implemented(
        "no source lists zfs datasets: absent from ansible facts, "
        "and Check_MK reports pools rather than datasets"
    )
    branches["topology"] = fetch(
        [
            {
                "source": "graph",
                "tool": "get_topology_subgraph",
                "arguments": {"asset": host, "depth": 1},
                "freshness_seconds": 0,
            }
        ]
    )
    branches["path_probe"] = fetch(
        [
            {
                "source": "network_probe",
                "tool": "run_network_probe",
                "arguments": {"source": "monitoring", "target": host, "probe": "ping"},
                "freshness_seconds": 0,
            }
        ]
    )
    return branches


def _capabilities(probe: Mapping[str, Any], observed_at: str) -> dict[str, Any]:
    capabilities = {}
    for name in ("snmp", "checkmk_agent", "netconf"):
        entry = probe.get(name)
        capabilities[name] = (
            value(entry, "service_probes", observed_at)
            if isinstance(entry, Mapping)
            else not_implemented(f"{name} probe result missing from the observation")
        )
    capabilities["ssh"] = not_implemented(
        "ssh reachability is not probed, although it is the primary access method "
        "for linux and freebsd"
    )
    return capabilities


def _management(attributes: Mapping[str, Any], observed_at: str) -> dict[str, Any]:
    return {
        "criticality": value(attributes.get("criticality"), "checkmk", observed_at),
        "monitored": value(
            "checkmk_livestatus" in (attributes.get("sources") or []),
            "graph",
            observed_at,
        ),
        "unaccounted": value(
            bool(attributes.get("unaccounted")), "graph", observed_at
        ),
        "checkmk_groups": value(
            attributes.get("checkmk_groups") or [], "checkmk", observed_at
        ),
    }


def _completeness(card: Mapping[str, Any]) -> dict[str, Any]:
    counts = {"value": 0, "fetch": 0, "not_applicable": 0, "not_implemented": 0}
    missing: list[str] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            state = node.get("state")
            if state in counts:
                counts[state] += 1
                if state == "not_implemented":
                    missing.append(path)
                # A branch may still carry nested branches inside its value.
                inner = node.get("value")
                if isinstance(inner, list):
                    for index, item in enumerate(inner):
                        walk(item, f"{path}[{index}]")
                return
            for key, item in node.items():
                walk(item, f"{path}.{key}" if path else str(key))
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{path}[{index}]")

    for section in ("facts", "identity", "services", "volatile", "capabilities", "management"):
        walk(card.get(section), section)
    return {**counts, "unimplemented_branches": sorted(set(missing))}


if __name__ == "__main__":
    import sys

    host = sys.argv[1] if len(sys.argv) > 1 else "node1"
    base = sys.argv[2] if len(sys.argv) > 2 else "/home/claude"
    facts = json.load(open(f"{base}/full/obs-ansible_facts-full.json"))["hosts"]
    checkmk = json.load(open(f"{base}/new/obs-checkmk.json"))
    probes = json.load(open(f"{base}/new/obs-service_probes.json"))["hosts"]
    graph = json.load(open(f"{base}/cards/cards/graph.json"))
    node = next(
        item
        for item in graph["nodes"]
        if item.get("type") == "host" and item.get("name") == host
    )
    card = build_card(
        host,
        facts=facts.get(host) or {},
        node=node,
        services=[s for s in checkmk["services"] if s.get("host_name") == host],
        probe=probes.get(host) or {},
        generation=graph.get("generation", ""),
        observed_at=graph.get("generated_at", ""),
    )
    print(json.dumps(card, ensure_ascii=False, indent=1))
