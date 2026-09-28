"""Build one complete host card: a value, a way to fetch it, or a stated gap.

The card is the broker's view of a machine, not the model's. Nothing is
summarised away, because a branch that quietly disappears cannot be told apart
from a branch that has no data, and that distinction is the whole point.

Every branch carries a state:

``value``            the fact is stored, with the source and when it was confirmed
``fetch``            the value is volatile; the branch names who can answer
``not_applicable``   the branch is meaningless on this platform, with the reason
``not_implemented``  the branch is meaningful and the data exists, but we have
                     no collector for it

An empty value is not allowed. Whatever is missing says why it is missing, so
completeness becomes a number instead of an impression.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

# The persisted wire format keeps its historical name during migration.
# "Host passport" is the product term: it is the complete broker-side record.
HOST_PASSPORT_SCHEMA = "host-card/v1"
CARD_SCHEMA = HOST_PASSPORT_SCHEMA

#: The collector prefix is dropped: provenance lives in each branch's `source`.
_FACT_PREFIX = "ansible_"

#: Properties of the account that ran the collection, and Ansible's own
#: bookkeeping. They describe the collection, not the machine.
_ACCOUNT_FACTS = frozenset(
    {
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
)

#: Facts that describe how the collection reached the machine.
_COLLECTION_FACTS = frozenset(
    {
        "ansible_env",
        "ansible_date_time",
        "gather_subset",
        "discovered_interpreter_python",
    }
)

#: Identity anchors and the weaker signals kept beside them for diagnosis.
_IDENTITY_FACTS = (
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
)

#: Platforms that are not reached by ansible_setup at all.
_NON_ANSIBLE_PLATFORMS = frozenset({"junos", "snmp", "windows", "pfsense"})

#: Platforms reached over an interactive shell, where the linux probes apply.
_SHELL_PLATFORMS = frozenset({"linux"})

#: Volatile branch -> the Check_MK service description that answers it.
_VOLATILE_BY_SERVICE: tuple[tuple[str, str], ...] = (
    ("cpu_utilization", "CPU utilization"),
    ("cpu_load", "CPU load"),
    ("memory_usage", "Memory"),
    ("filesystem_usage", "Filesystem"),
    ("disk_io", "Disk IO"),
    ("interface_traffic", "Interface"),
    ("zfs_pools", "zpool status"),
    ("zfs_arc", "ZFS arc cache"),
    ("proxmox_storage", "Proxmox VE Storage"),
    ("raid", "RAID"),
    ("temperature", "Temperature"),
    ("ipmi", "IPMI"),
    ("uptime", "Uptime"),
    ("ntp", "NTP Time"),
    ("nfs_mounts", "NFS mount"),
)

#: Volatile branch -> the linux diagnostic that answers it live.
_VOLATILE_BY_DIAGNOSTIC: Mapping[str, str] = {
    "cpu_utilization": "cpu",
    "cpu_load": "cpu",
    "memory_usage": "memory",
}

_LINUX_DIAGNOSTICS = (
    "cpu",
    "memory",
    "pressure",
    "cgroups",
    "network_stack",
    "sockets",
    "firewall",
    "conntrack",
    "services",
    "timers",
    "virtualization",
    "lldp",
    "checkmk_agent",
)

_ZFS_VIEWS = (
    "summary",
    "datasets",
    "properties",
    "pool_properties",
    "snapshots",
    "performance",
)

_JUNOS_DIAGNOSTICS = (
    "alarms",
    "environment",
    "routing_engine",
    "storage",
    "interface_optics",
    "lldp",
    "lacp",
    "bgp_summary",
    "bgp_neighbor",
    "ospf_neighbors",
    "isis_adjacencies",
    "route",
    "route_summary",
    "arp",
    "mac_table",
    "vlans",
    "uptime",
    "fpc",
    "bfd_sessions",
    "ospf_interfaces",
    "ospf_overview",
    "ipv6_neighbors",
    "ldp_neighbors",
    "security_zones",
    "operational_rpc",
)

_JUNOS_CONFIG_HIERARCHIES = (
    "chassis",
    "ethernet-switching-options",
    "interfaces",
    "policy-options",
    "protocols",
    "routing-instances",
    "routing-options",
    "snmp",
    "switch-options",
    "system",
    "vlans",
)

_PFSENSE_CONFIG_SECTIONS = (
    "summary",
    "system",
    "interfaces",
    "gateways",
    "static_routes",
    "virtual_ips",
    "high_availability",
    "dns",
    "ntp",
    "haproxy",
    "firewall",
    "nat",
    "aliases",
    "packages",
    "certificates",
    "dependencies",
)

# Model-facing sections are derived from passport data paths here, beside the
# collector contracts that define those paths. Higher-level tools translate a
# requested section into a data path; they never maintain a second
# platform-to-collector table.
_INSPECTION_SECTION_PREFIXES: tuple[tuple[str, str], ...] = (
    ("system.summary", "os"),
    ("system.snmp", "os"),
    ("hardware.live", "hardware"),
    ("hardware.snmp", "hardware"),
    ("network.snmp_interfaces", "interfaces"),
    ("network.snmp_neighbors", "topology"),
    ("storage.snmp", "storage"),
    ("diagnostics.snmp_sensors", "diagnostics"),
    ("diagnostics.snmp_", "diagnostics"),
    ("network.interfaces", "interfaces"),
    ("storage.summary", "storage"),
    ("logs.system.", "logs"),
    ("diagnostics.virtualization", "virtualization"),
    ("diagnostics.", "diagnostics"),
    ("zfs.", "zfs"),
    ("junos.diagnostics.storage", "storage"),
    ("junos.diagnostics.", "diagnostics"),
    ("junos.configuration.", "configuration"),
    ("pfsense.configuration.", "configuration"),
)


def fact_name(key: str) -> str:
    """Drop the collector prefix from one fact key."""
    text = str(key)
    return text.removeprefix(_FACT_PREFIX)


# Produce value branch for versioned topology queries.
def value_branch(
    item: Any, *, source: str, observed_at: str, note: str = ""
) -> dict[str, Any]:
    branch: dict[str, Any] = {
        "state": "value",
        "value": item,
        "type": _type_name(item),
        "source": source,
        "confirmed_at": observed_at,
    }
    if note:
        branch["note"] = note
    return branch


def fetch_branch(
    candidates: list[dict[str, Any]],
    *,
    reason: str = "",
    data_path: str = "",
) -> dict[str, Any]:
    """Declare how the runtime must obtain one volatile passport branch.

    A fetch branch is a collection contract, not a suggestion for the model.
    When its data path is requested, the runtime must invoke one of the named
    read-only candidates or return the collector's terminal failure.
    """
    branch: dict[str, Any] = {"state": "fetch", "candidates": candidates}
    if data_path:
        branch["data_path"] = data_path
        branch["collection_policy"] = "mandatory_when_requested"
    if reason:
        branch["reason"] = reason
    return branch


# Produce not applicable branch for versioned topology queries.
def not_applicable_branch(reason: str) -> dict[str, Any]:
    return {"state": "not_applicable", "reason": reason}


# Produce not implemented branch for versioned topology queries.
def not_implemented_branch(reason: str) -> dict[str, Any]:
    return {"state": "not_implemented", "reason": reason}


def passport_fetch_contracts(
    passport: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Return every live data-path contract declared by one host passport."""

    contracts: dict[str, dict[str, Any]] = {}

    # Produce walk for versioned topology queries.
    def walk(node: Any) -> None:
        if not isinstance(node, Mapping):
            return
        if node.get("state") == "fetch" and node.get("data_path"):
            contracts[str(node["data_path"])] = dict(node)
            return
        for value in node.values():
            walk(value)

    walk(passport)
    return contracts


# Produce inspection section for versioned topology queries.
def _inspection_section(data_path: str) -> str:
    for prefix, section in _INSPECTION_SECTION_PREFIXES:
        if data_path == prefix or data_path.startswith(prefix):
            return section
    return ""


# Produce contract selector for versioned topology queries.
def _contract_selector(
    section: str, data_path: str, contract: Mapping[str, Any]
) -> str:
    candidate = next(
        (
            item
            for item in contract.get("candidates") or []
            if isinstance(item, Mapping)
        ),
        {},
    )
    arguments = _mapping(candidate.get("arguments"))
    if section == "zfs":
        return str(arguments.get("view") or data_path.rsplit(".", 1)[-1])
    if section == "diagnostics":
        return str(arguments.get("diagnostic") or data_path.rsplit(".", 1)[-1])
    if section == "configuration":
        return str(
            arguments.get("hierarchy")
            or arguments.get("section")
            or data_path.rsplit(".", 1)[-1]
        )
    if section == "logs":
        return "all" if data_path == "logs.system.lines" else "anomalies"
    return ""


def passport_model_interfaces(passport: Mapping[str, Any]) -> dict[str, Any]:
    """Project passport contracts onto tools the answering model can call.

    Internal collector names deliberately stay in the broker-side passport.
    This projection exposes only stable data paths and the public facades that
    can request them.
    """

    host = str(passport.get("host") or "")
    inspection_sections: dict[str, dict[str, Any]] = {}
    topology_paths: list[str] = []
    probe_paths: list[str] = []
    for data_path, contract in passport_fetch_contracts(passport).items():
        if data_path == "topology.subgraph":
            topology_paths.append(data_path)
            continue
        if data_path == "network.path_probe":
            probe_paths.append(data_path)
            continue
        section = _inspection_section(data_path)
        if not section:
            continue
        entry = inspection_sections.setdefault(
            section, {"data_paths": [], "selectors": []}
        )
        entry["data_paths"].append(data_path)
        selector = _contract_selector(section, data_path, contract)
        if selector and selector not in entry["selectors"]:
            entry["selectors"].append(selector)

    management = _mapping(passport.get("management"))
    monitored = _mapping(management.get("monitored"))
    if monitored.get("state") == "value" and monitored.get("value") is True:
        for section in ("status", "problems", "changes", "downtime"):
            inspection_sections.setdefault(section, {"data_paths": [], "selectors": []})
    facts = _mapping(passport.get("facts"))
    if facts and not facts.get("state"):
        for section in ("hardware", "interfaces", "storage", "os", "virtualization"):
            inspection_sections.setdefault(section, {"data_paths": [], "selectors": []})

    interfaces: dict[str, Any] = {}
    if inspection_sections:
        interfaces["inspection"] = {
            "tool": "inspect_infrastructure",
            "arguments": {"targets": host},
            "sections": {
                name: {
                    "data_paths": sorted(value["data_paths"]),
                    **(
                        {"selectors": sorted(value["selectors"])}
                        if value["selectors"]
                        else {}
                    ),
                }
                for name, value in sorted(inspection_sections.items())
            },
        }
    if topology_paths:
        interfaces["topology"] = {
            "tool": "explore_topology",
            "arguments": {"operation": "neighborhood", "target": host},
            "data_paths": topology_paths,
        }
    if probe_paths:
        interfaces["network_probe"] = {
            "tool": "run_network_diagnostics",
            "arguments": {"operation": "probe", "target": host},
            "data_paths": probe_paths,
        }
    return interfaces


def passport_inspection_data_paths(
    passport: Mapping[str, Any], section: str, *, selector: str = ""
) -> list[str]:
    """Resolve one public inspection section to passport-owned data paths."""

    inspection = _mapping(passport_model_interfaces(passport).get("inspection"))
    sections = _mapping(inspection.get("sections"))
    capability = _mapping(sections.get(str(section).strip().lower()))
    paths = [str(item) for item in capability.get("data_paths") or []]
    if str(section).strip().lower() == "hardware" and "hardware.live" in paths:
        # Primary live chassis collector already retries through SNMP on Junos.
        # An explicitly requested hardware.snmp still resolves separately.
        return ["hardware.live"]
    if str(section).strip().lower() == "interfaces" and "network.interfaces" in paths:
        return ["network.interfaces"]
    if str(section).strip().lower() == "os" and "system.summary" in paths:
        return ["system.summary"]
    if str(section).strip().lower() == "storage" and "storage.summary" in paths:
        return ["storage.summary"]
    if str(section).strip().lower() == "storage" and "junos.diagnostics.storage" in paths:
        return ["junos.diagnostics.storage"]
    selected = str(selector or "").strip().casefold()
    variable_sections = {"configuration", "diagnostics", "logs", "zfs"}
    normalized_section = str(section).strip().lower()
    if normalized_section not in variable_sections or len(paths) <= 1:
        return paths
    contracts = passport_fetch_contracts(passport)
    if not selected:
        preferences = {
            "configuration": ("system", "summary"),
            "diagnostics": ("pressure", "environment"),
            "logs": ("anomalies",),
            "zfs": ("summary",),
        }
        selectors = {
            path: _contract_selector(normalized_section, path, contracts.get(path, {}))
            .strip()
            .casefold()
            for path in paths
        }
        for preferred in preferences[normalized_section]:
            if matched := [
                path for path, value in selectors.items() if value == preferred
            ]:
                return matched
        return paths[:1]
    exact = [
        path
        for path in paths
        if _contract_selector(
            normalized_section, path, contracts.get(path, {})
        ).casefold()
        == selected
    ]
    return exact


# Produce type name for versioned topology queries.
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


# Produce mapping for versioned topology queries.
def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def build_host_passport(
    node: Mapping[str, Any],
    *,
    facts: Mapping[str, Any] | None = None,
    services: Mapping[str, Any] | None = None,
    retired_zones: Iterable[str] = (),
) -> dict[str, Any]:
    """Assemble the complete card for one host node.

    ``facts`` is the stored hardware document's fact set, ``services`` the
    stored Check_MK service document. Both are optional: their absence becomes a
    stated gap rather than a silently thinner card.
    """
    attributes = _mapping(node.get("attributes"))
    # Source ownership lives on the canonical node. Copy it into the local
    # assembly view so management/collection branches describe the real host
    # instead of silently treating every host as unmonitored.
    attributes.setdefault("sources", list(node.get("sources") or []))
    observed_at = str(
        _mapping(attributes.get("collection")).get("observed_at")
        or attributes.get("observed_at")
        or ""
    )
    family = _platform_family(attributes, facts or {})
    host = str(node.get("name") or "")

    card: dict[str, Any] = {
        "schema": HOST_PASSPORT_SCHEMA,
        "host": host,
        "id": node.get("id"),
        "platform_family": family,
        "identity": _identity(
            node, attributes, facts or {}, family, observed_at, retired_zones
        ),
        "facts": _facts(facts, family, observed_at),
        "services": _services(services, family),
        "volatile": _volatile(host, services, family, attributes),
        "capabilities": _capabilities(attributes, family, observed_at),
        "management": _management(attributes, observed_at),
        "collection": _collection(attributes, facts or {}, observed_at),
    }
    card["completeness"] = completeness(card)
    return card


def build_host_card(
    node: Mapping[str, Any],
    *,
    facts: Mapping[str, Any] | None = None,
    services: Mapping[str, Any] | None = None,
    retired_zones: Iterable[str] = (),
) -> dict[str, Any]:
    """Backward-compatible alias for ``build_host_passport``."""
    return build_host_passport(
        node,
        facts=facts,
        services=services,
        retired_zones=retired_zones,
    )


# Produce platform family for versioned topology queries.
def _platform_family(attributes: Mapping[str, Any], facts: Mapping[str, Any]) -> str:
    labels = _mapping(attributes.get("checkmk_labels"))
    if platform := str(
        _mapping(attributes.get("nerdush")).get("platform") or ""
    ).strip():
        return platform.lower()
    summary = _mapping(attributes.get("facts"))
    evidence = " ".join(
        str(value or "")
        for value in (
            *labels.values(),
            facts.get("ansible_distribution"),
            facts.get("ansible_system"),
            facts.get("ansible_os_family"),
            summary.get("system"),
            summary.get("distribution"),
            summary.get("model"),
        )
    ).lower()
    if attributes.get("pfsense") or "pfsense" in evidence:
        return "pfsense"
    if "junos" in evidence or "juniper" in evidence:
        return "junos"
    if "freebsd" in evidence:
        return "freebsd"
    if "windows" in evidence:
        return "windows"
    if "linux" in evidence or summary.get("distribution"):
        return "linux"
    if summary.get("net_serial") or summary.get("chassis_inventory"):
        return "junos"
    if str(labels.get("cmk/device_type") or "").strip().lower() == "switch":
        return "snmp"
    return "unclassified"


# Produce identity for versioned topology queries.
def _identity(
    node: Mapping[str, Any],
    attributes: Mapping[str, Any],
    facts: Mapping[str, Any],
    family: str,
    observed_at: str,
    retired_zones: Iterable[str],
) -> dict[str, Any]:
    graph_identity = _mapping(attributes.get("identity"))
    identity: dict[str, Any] = {
        "asset_id": value_branch(
            attributes.get("asset_id") or node.get("id"),
            source="graph_normalizer",
            observed_at=observed_at,
        ),
        "canonical_name": value_branch(
            attributes.get("canonical_name") or attributes.get("display_name"),
            source="checkmk",
            observed_at=observed_at,
        ),
    }
    fingerprint = _mapping(graph_identity.get("fingerprint"))
    if fingerprint.get("status") == "verified" and fingerprint.get("value"):
        identity["fingerprint"] = value_branch(
            fingerprint,
            source="graph_normalizer",
            observed_at=observed_at,
        )
    else:
        identity["fingerprint"] = not_implemented_branch(
            str(fingerprint.get("reason") or "no physical NIC identity was collected")
        )
    for key in _IDENTITY_FACTS:
        name = fact_name(key)
        if key in facts:
            identity[name] = value_branch(
                facts[key], source="ansible_setup", observed_at=observed_at
            )
        elif family in _NON_ANSIBLE_PLATFORMS:
            identity[name] = not_applicable_branch(
                f"{name} comes from ansible_setup; {family} is not reached that way"
            )
        else:
            identity[name] = not_implemented_branch(
                f"{name} is collectable on {family} but was absent from the stored facts"
            )

    net_serial = facts.get("ansible_net_serialnum")
    identity["net_serialnum"] = (
        value_branch(net_serial, source="openssh_netconf", observed_at=observed_at)
        if net_serial
        else not_applicable_branch(
            "netconf device serial; this host is not a netconf device"
        )
    )
    identity["aliases"] = _aliases(node, attributes, observed_at, retired_zones)
    return identity


# Produce aliases for versioned topology queries.
def _aliases(
    node: Mapping[str, Any],
    attributes: Mapping[str, Any],
    observed_at: str,
    retired_zones: Iterable[str],
) -> dict[str, Any]:
    zones = tuple(
        str(zone).strip().lower() for zone in retired_zones if str(zone).strip()
    )
    entries: list[dict[str, Any]] = []
    for alias in node.get("aliases") or attributes.get("aliases") or []:
        text = str(alias)
        retired = next((zone for zone in zones if text.lower().endswith(zone)), "")
        entry: dict[str, Any] = {"name": text, "valid": not retired}
        if retired:
            entry["reason"] = f"belongs to the retired zone {retired}"
        entries.append(entry)
    return {
        "state": "value",
        "value": entries,
        "type": "list",
        "source": "graph",
        "confirmed_at": observed_at,
    }


# Produce facts for versioned topology queries.
def _facts(
    facts: Mapping[str, Any] | None, family: str, observed_at: str
) -> dict[str, Any]:
    if facts is None:
        reason = (
            f"ansible_setup does not reach {family}"
            if family in _NON_ANSIBLE_PLATFORMS
            else "no stored hardware document for this host"
        )
        return {
            "state": (
                "not_applicable"
                if family in _NON_ANSIBLE_PLATFORMS
                else "not_implemented"
            ),
            "reason": reason,
        }
    branches: dict[str, Any] = {}
    for key in sorted(facts):
        if key in _ACCOUNT_FACTS or key in _COLLECTION_FACTS:
            continue
        branches[fact_name(key)] = value_branch(
            facts[key], source="ansible_setup", observed_at=observed_at
        )
    return branches


# Produce services for versioned topology queries.
def _services(services: Mapping[str, Any] | None, family: str) -> dict[str, Any]:
    if not services:
        return not_implemented_branch(
            "no stored Check_MK service document for this host; run discovery to collect it"
        )
    entries: list[dict[str, Any]] = []
    for service in services.get("services") or []:
        if not isinstance(service, Mapping):
            continue
        entry: dict[str, Any] = {
            "description": service.get("description"),
            "state": service.get("state"),
            "hard_state": service.get("hard_state"),
            "check_command": service.get("check_command"),
            "groups": list(service.get("groups") or []),
            "labels": _mapping(service.get("labels")),
        }
        text = service.get("plugin_output")
        entry["plugin_output"] = (
            {"state": "value", "value": text, "type": "str", "source": "checkmk"}
            if text
            else not_implemented_branch(
                "the stored snapshot predates the plugin_output column; rerun discovery"
            )
        )
        changed = service.get("last_state_change")
        entry["last_state_change"] = (
            {"state": "value", "value": changed, "type": "int", "source": "checkmk"}
            if changed
            else not_implemented_branch(
                "last_state_change absent from the stored snapshot"
            )
        )
        entries.append(entry)
    entries.sort(key=lambda item: str(item.get("description")))
    return {
        "state": "value",
        "value": entries,
        "type": "list",
        "source": "checkmk_livestatus",
        "confirmed_at": services.get("observed_at"),
        "count": len(entries),
        "by_state": dict(services.get("by_state") or {}),
    }


# Project changing host fields separately from the stable card content.
# This lets consumers reuse resident facts while checking freshness where needed.
def _volatile(
    host: str, services: Mapping[str, Any] | None, family: str,
    attributes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    present = {
        str(item.get("description"))
        for item in (services or {}).get("services") or []
        if isinstance(item, Mapping)
    }
    shell = family in _SHELL_PLATFORMS
    branches: dict[str, Any] = {}

    for name, prefix in _VOLATILE_BY_SERVICE:
        candidates: list[dict[str, Any]] = []
        matched = sorted(item for item in present if item.startswith(prefix))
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
        if shell and name in _VOLATILE_BY_DIAGNOSTIC:
            candidates.append(
                {
                    "source": "linux_ssh",
                    "tool": "get_linux_diagnostics",
                    "arguments": {
                        "host": host,
                        "diagnostic": _VOLATILE_BY_DIAGNOSTIC[name],
                    },
                    "freshness_seconds": 0,
                }
            )
        branches[name] = (
            fetch_branch(candidates, data_path=f"host.volatile.{name}")
            if candidates
            else not_applicable_branch(
                f"no {prefix} service on this host and no collector for {family}"
            )
        )

    branches["logs"] = (
        fetch_branch(
            [
                {
                    "source": "linux_ssh",
                    "tool": "search_linux_log_anomalies",
                    "arguments": {"host": host, "since_minutes": 360},
                    "modes": ["anomalies", "all"],
                    "freshness_seconds": 0,
                }
            ],
            data_path="logs.system.anomalies",
        )
        if shell
        else not_implemented_branch(
            f"journals exist on {family} but search_linux_log_anomalies is linux only"
        )
    )
    branches["diagnostics"] = (
        fetch_branch(
            [
                {
                    "source": "linux_ssh",
                    "tool": "get_linux_diagnostics",
                    "arguments": {"host": host, "diagnostic": "pressure"},
                    "allowed": list(_LINUX_DIAGNOSTICS),
                    "freshness_seconds": 0,
                }
            ],
            data_path="diagnostics.pressure",
        )
        if shell
        else not_implemented_branch(f"no diagnostic collector for {family}")
    )
    branches["zfs_datasets"] = (
        fetch_branch(
            [
                {
                    "source": "linux_ssh",
                    "tool": "get_linux_zfs",
                    "arguments": {"host": host, "view": "datasets"},
                    "freshness_seconds": 0,
                }
            ],
            data_path="zfs.datasets",
        )
        if shell
        else (
            not_applicable_branch(f"OpenZFS datasets cannot apply to {family}")
            if family in _NON_ANSIBLE_PLATFORMS
            else not_implemented_branch(
                f"no OpenZFS dataset collector is implemented for {family}"
            )
        )
    )
    branches["topology"] = fetch_branch(
        [
            {
                "source": "graph",
                "tool": "get_topology_subgraph",
                "arguments": {"asset": host, "depth": 1},
                "freshness_seconds": 0,
            }
        ],
        data_path="topology.subgraph",
    )
    branches["path_probe"] = fetch_branch(
        [
            {
                "source": "network_probe",
                "tool": "run_network_probe",
                "arguments": {"source": "monitoring", "target": host, "probe": "ping"},
                "freshness_seconds": 0,
            }
        ],
        data_path="network.path_probe",
    )
    branches.update(_platform_live_branches(host, family, attributes))
    return branches


def _platform_live_branches(
    host: str, family: str, attributes: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Declare every installed platform collector in the host passport."""

    branches: dict[str, Any] = {}

    # Add the requested value.
    def add(
        branch: str,
        data_path: str,
        source: str,
        tool: str,
        arguments: Mapping[str, Any],
    ) -> None:
        branches[branch] = fetch_branch(
            [
                {
                    "source": source,
                    "tool": tool,
                    "arguments": dict(arguments),
                    "freshness_seconds": 0,
                }
            ],
            data_path=data_path,
        )

    if family == "linux":
        add(
            "system_summary",
            "system.summary",
            "linux_ssh",
            "get_linux_system",
            {"host": host},
        )
        add(
            "hardware_live",
            "hardware.live",
            "linux_ssh",
            "get_linux_hardware",
            {"host": host},
        )
        add(
            "network_interfaces",
            "network.interfaces",
            "linux_ssh",
            "get_linux_interfaces",
            {"host": host},
        )
        add(
            "storage_summary",
            "storage.summary",
            "linux_ssh",
            "get_linux_storage",
            {"host": host},
        )
        add(
            "logs_system_lines",
            "logs.system.lines",
            "linux_ssh",
            "search_linux_log_anomalies",
            {
                "host": host,
                "since_minutes": 360,
                "include_all": True,
                "max_events": 100,
            },
        )
        for diagnostic in _LINUX_DIAGNOSTICS:
            add(
                f"linux_diagnostic_{diagnostic}",
                f"diagnostics.{diagnostic}",
                "linux_ssh",
                "get_linux_diagnostics",
                {"host": host, "diagnostic": diagnostic},
            )
        for view in _ZFS_VIEWS:
            add(
                f"zfs_{view}",
                f"zfs.{view}",
                "linux_ssh",
                "get_linux_zfs",
                {"host": host, "view": view},
            )
        # SNMP may be available even when the primary Linux collector exists.
        # Common fallback registration lives below the platform cases.

    if family == "freebsd":
        # FreeBSD's OpenZFS shares the same zfs/zpool CLI, column flags, and
        # output format as Linux's -- _zfs_probe_script and _normalise_zfs in
        # linux_proc_tools.py are already cross-platform for these five views,
        # verified by inspection: summary/datasets/properties/pool_properties/
        # snapshots all shell out to plain `zfs`/`zpool` commands with no
        # Linux-only path or tool.
        #
        # "performance" is the one exception: it reads ARC stats from
        # /proc/spl/kstat/zfs/arcstats, a Linux SPL kstat procfs path that
        # does not exist on FreeBSD. FreeBSD exposes the same counters via
        # `sysctl kstat.zfs.misc.arcstats.*` in a different text format that
        # _normalise_zfs does not parse. Left not_implemented, not silently
        # wrong or empty, until that source and its parser exist.
        for view in _ZFS_VIEWS:
            if view == "performance":
                branches["zfs_performance"] = not_implemented_branch(
                    "ARC performance stats need a FreeBSD sysctl source; "
                    "/proc/spl/kstat/zfs/arcstats is linux-only"
                )
                continue
            add(
                f"zfs_{view}",
                f"zfs.{view}",
                "linux_ssh",
                "get_linux_zfs",
                {"host": host, "view": view},
            )
        # Common SNMP fallback is conditional on the observed probe.

    if family == "junos":
        add(
            "system_summary",
            "system.summary",
            "junos_netconf",
            "get_junos_system",
            {"host": host},
        )
        add(
            "junos_diagnostic_system", "junos.diagnostics.system",
            "junos_netconf", "get_junos_system", {"host": host},
        )
        add(
            "hardware_live",
            "hardware.live",
            "junos_netconf",
            "get_junos_chassis",
            {"host": host},
        )
        add(
            "junos_diagnostic_chassis", "junos.diagnostics.chassis",
            "junos_netconf", "get_junos_chassis", {"host": host},
        )
        add(
            "network_interfaces",
            "network.interfaces",
            "junos_netconf",
            "get_junos_interfaces",
            {"host": host},
        )
        add(
            "junos_diagnostic_interfaces", "junos.diagnostics.interfaces",
            "junos_netconf", "get_junos_interfaces", {"host": host},
        )
        add(
            "junos_diagnostic_interface_detail",
            "junos.diagnostics.interface_detail",
            "junos_netconf", "get_junos_interfaces",
            {"host": host, "detail": True},
        )
        for diagnostic in _JUNOS_DIAGNOSTICS:
            add(
                f"junos_diagnostic_{diagnostic}",
                f"junos.diagnostics.{diagnostic}",
                "junos_netconf",
                "get_junos_diagnostics",
                {"host": host, "diagnostic": diagnostic},
            )
        for hierarchy in _JUNOS_CONFIG_HIERARCHIES:
            add(
                f"junos_config_{hierarchy.replace('-', '_')}",
                f"junos.configuration.{hierarchy}",
                "junos_netconf",
                "get_junos_committed_config",
                {"host": host, "hierarchy": hierarchy},
            )
        # Common SNMP fallback is conditional on the observed probe.

    if family == "pfsense":
        for section in _PFSENSE_CONFIG_SECTIONS:
            add(
                f"pfsense_config_{section}",
                f"pfsense.configuration.{section}",
                "pfsense_ssh",
                "get_pfsense_config",
                {"host": host, "section": section},
            )
    probes = _mapping(_mapping(attributes or {}).get("probes"))
    snmp = _mapping(probes.get("snmp"))
    if family == "snmp" or snmp.get("available") is True:
        # Preserve stable information paths across platform families. A user
        # asks for hardware or interfaces, never for a collection protocol.
        for branch, path, collector, operation in (
            ("system_summary", "system.summary", "get_snmp_standard", "system"),
            ("hardware_live", "hardware.live", "get_snmp_inventory", ""),
            ("network_interfaces", "network.interfaces", "get_snmp_interfaces", ""),
            ("storage_summary", "storage.summary", "get_snmp_standard", "storage"),
        ):
            if branch not in branches:
                arguments = {"host": host}
                if operation:
                    arguments["operation"] = operation
                add(branch, path, "snmp", collector, arguments)
        add(
            "system_snmp", "system.snmp", "snmp",
            "get_snmp_standard", {"host": host, "operation": "system"},
        )
        add(
            "hardware_snmp", "hardware.snmp", "snmp",
            "get_snmp_inventory", {"host": host},
        )
        add(
            "network_snmp_interfaces", "network.snmp_interfaces", "snmp",
            "get_snmp_interfaces", {"host": host},
        )
        add(
            "storage_snmp", "storage.snmp", "snmp",
            "get_snmp_standard", {"host": host, "operation": "storage"},
        )
        add(
            "snmp_sensors", "diagnostics.snmp_sensors", "snmp",
            "get_snmp_standard", {"host": host, "operation": "sensors"},
        )
        if family not in {"linux", "junos"}:
            add(
                "snmp_environment", "diagnostics.environment", "snmp",
                "get_snmp_standard", {"host": host, "operation": "sensors"},
            )
        add(
            "snmp_neighbors", "network.snmp_neighbors", "snmp",
            "get_snmp_standard", {"host": host, "operation": "neighbors"},
        )
        add(
            "snmp_vlan_names", "diagnostics.snmp_vlan_names", "snmp",
            "get_snmp_standard", {"host": host, "operation": "vlan_names"},
        )
        add(
            "snmp_mac_table", "diagnostics.snmp_mac_table", "snmp",
            "get_snmp_standard", {"host": host, "operation": "mac_table"},
        )
        # These paths expose optional standard/vendor MIB data by page. A
        # device returning no rows reports unsupported rather than an empty fact.
        for profile in (
            "ip", "icmp", "tcp", "udp", "bridge", "host_system",
            "host_devices", "host_software", "entity", "sensors",
            "unix", "juniper", "lldp", "vendor", "interfaces",
            "interface_extensions", "routing", "ospf", "bgp",
        ):
            add(
                f"snmp_subtree_{profile}", f"diagnostics.snmp_mib_{profile}", "snmp",
                "get_snmp_subtree", {"host": host, "profile": profile},
            )
        add(
            "snmp_subtree_numeric", "diagnostics.snmp_subtree", "snmp",
            "get_snmp_subtree", {"host": host},
        )
        if family not in {"linux", "junos"}:
            add(
                "snmp_vlan_names_generic", "diagnostics.vlan_names", "snmp",
                "get_snmp_standard", {"host": host, "operation": "vlan_names"},
            )
            add(
                "snmp_mac_table_generic", "diagnostics.mac_table", "snmp",
                "get_snmp_standard", {"host": host, "operation": "mac_table"},
            )
    return branches


# Produce capabilities for versioned topology queries.
def _capabilities(
    attributes: Mapping[str, Any], family: str, observed_at: str
) -> dict[str, Any]:
    probes = _mapping(attributes.get("probes"))
    capabilities: dict[str, Any] = {}
    for name in ("snmp", "checkmk_agent", "netconf"):
        probe = probes.get(name)
        capabilities[name] = (
            value_branch(dict(probe), source="service_probes", observed_at=observed_at)
            if isinstance(probe, Mapping)
            else not_implemented_branch(f"{name} was not probed for this host")
        )
    capabilities["ssh"] = not_implemented_branch(
        "ssh reachability is not probed, although it is the primary access method "
        "for linux and freebsd"
    )
    return capabilities


# Produce management for versioned topology queries.
def _management(attributes: Mapping[str, Any], observed_at: str) -> dict[str, Any]:
    sources = [str(item) for item in attributes.get("sources") or []]
    monitoring_status = str(
        _mapping(attributes.get("monitoring")).get("status")
        or ("active" if "checkmk_livestatus" in sources else "not_configured")
    )
    return {
        "criticality": value_branch(
            attributes.get("criticality") or "unmonitored",
            source="checkmk",
            observed_at=observed_at,
        ),
        "monitored": value_branch(
            monitoring_status == "active", source="graph", observed_at=observed_at
        ),
        "monitoring_status": value_branch(
            monitoring_status, source="graph", observed_at=observed_at
        ),
        "identity_status": value_branch(
            _mapping(attributes.get("identity")).get("status") or "unknown",
            source="graph",
            observed_at=observed_at,
        ),
        "access_status": value_branch(
            _mapping(attributes.get("access")).get("status") or "unknown",
            source="graph",
            observed_at=observed_at,
        ),
        "inventory_status": value_branch(
            _mapping(attributes.get("inventory")).get("status") or "partial",
            source="graph",
            observed_at=observed_at,
        ),
        "checkmk_groups": value_branch(
            list(attributes.get("checkmk_groups") or []),
            source="checkmk",
            observed_at=observed_at,
        ),
    }


# Produce collection for versioned topology queries.
def _collection(
    attributes: Mapping[str, Any], facts: Mapping[str, Any], observed_at: str
) -> dict[str, Any]:
    collection = _mapping(attributes.get("collection"))
    branches: dict[str, Any] = {}
    for key in sorted(_COLLECTION_FACTS):
        if key in facts:
            branches[fact_name(key)] = value_branch(
                facts[key], source="ansible_setup", observed_at=observed_at
            )
    return {
        "sources": list(collection.get("sources") or attributes.get("sources") or []),
        "confirmed_at": observed_at,
        "collector_warnings": collection.get("collector_warnings", 0),
        "about_the_collection": branches,
        "excluded": {
            fact_name(key): not_applicable_branch(
                "property of the collecting account or an Ansible bookkeeping field"
            )
            for key in sorted(_ACCOUNT_FACTS)
            if key in facts
        },
    }


def completeness(card: Mapping[str, Any]) -> dict[str, Any]:
    """Count branches by state, and name the ones nothing collects yet."""
    counts = {"value": 0, "fetch": 0, "not_applicable": 0, "not_implemented": 0}
    missing: list[str] = []

    # Produce walk for versioned topology queries.
    def walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            state = node.get("state")
            if state in counts:
                counts[state] += 1
                if state == "not_implemented":
                    missing.append(path)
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

    for section in (
        "identity",
        "facts",
        "services",
        "volatile",
        "capabilities",
        "management",
        "collection",
    ):
        walk(card.get(section), section)
    return {**counts, "unimplemented_branches": sorted(set(missing))}
