"""Stateless source-collector capabilities; never a host-card store."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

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




def fetch_branch(
    candidates: list[dict[str, Any]],
    *,
    reason: str = "",
    data_path: str = "",
) -> dict[str, Any]:
    """Declare how the runtime must obtain one volatile contract branch.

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


def not_implemented_branch(reason: str) -> dict[str, Any]:
    return {"state": "not_implemented", "reason": reason}


def contract_fetch_contracts(
    contract: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Return every live data-path contract declared by one host contract."""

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

    walk(contract)
    return contracts


def _inspection_section(data_path: str) -> str:
    for prefix, section in _INSPECTION_SECTION_PREFIXES:
        if data_path == prefix or data_path.startswith(prefix):
            return section
    return ""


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


def contract_model_interfaces(contract: Mapping[str, Any]) -> dict[str, Any]:
    """Project collector declarations onto public inspection sections.

    Internal collector names deliberately stay in the broker-side contract.
    This projection exposes only stable data paths and the public facades that
    can request them.
    """

    host = str(contract.get("host") or "")
    inspection_sections: dict[str, dict[str, Any]] = {}
    probe_paths: list[str] = []
    for data_path, binding in contract_fetch_contracts(contract).items():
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
        selector = _contract_selector(section, data_path, binding)
        if selector and selector not in entry["selectors"]:
            entry["selectors"].append(selector)

    management = _mapping(contract.get("management"))
    monitored = _mapping(management.get("monitored"))
    if monitored.get("state") == "value" and monitored.get("value") is True:
        for section in ("status", "problems", "changes", "downtime"):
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
    if probe_paths:
        interfaces["network_probe"] = {
            "tool": "run_network_diagnostics",
            "arguments": {"operation": "probe", "target": host},
            "data_paths": probe_paths,
        }
    return interfaces


def contract_inspection_data_paths(
    contract: Mapping[str, Any], section: str, *, selector: str = ""
) -> list[str]:
    """Resolve one public inspection section to contract-owned data paths."""

    inspection = _mapping(contract_model_interfaces(contract).get("inspection"))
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
    contracts = contract_fetch_contracts(contract)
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




def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _platform_live_branches(
    host: str, family: str, attributes: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Declare every installed platform collector in the host contract."""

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


def build_collection_contract(host: str, platform: str, *, monitored: bool = False,
                              attributes: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Declare source calls for one request without retaining infrastructure facts."""
    return {
        "schema": "nerdush-collection-contract/v1",
        "host": host,
        "platform_family": platform,
        "management": {"monitored": {"state": "value", "value": monitored}},
        "volatile": _platform_live_branches(host, platform, attributes),
    }
