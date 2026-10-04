"""The five Junos (Juniper NETCONF) collector tools.

All five are internal-only (see INTERNAL_RUNTIME_TOOL_NAMES in
agent/tools.py and tests/test_agent_tool_visibility.py, the safety net this
split must keep passing): the model never picks any of them directly, only
inspect_infrastructure/query_infrastructure do, by name.

This is the first real cluster moved out of build_agent_tools (2645 lines),
after the two prerequisite moves that made it possible without a circular
import: host_locator.py (0.9.58) and tool_execution.py (0.9.59). Every
function body below is a verbatim move, diffed line for line against the
original -- see 0.9.59's release note for the transcription mistakes that
diffing (rather than trusting the rewrite) caught last time.
"""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.tools import tool

from nerdush.config import ToolCacheSettings, ToolLoggingSettings, ToolResultEncoding
from nerdush.discovery.netconf_tools import JuniperNetconfService
from nerdush.discovery.snmp_tools import SnmpInterfaceService
from nerdush.topology2.repository import Topology2Repository

from .host_locator import resolve_host_locator
from .tool_execution import _json, execute_tool


# Register junos tools.
# The public tool closures are bound here; calls cross the shared execution boundary for
# cache, evidence, and logging behavior.
def register_junos_tools(
    juniper_netconf: JuniperNetconfService,
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
    tool_cache: ToolCacheSettings,
    topology_repository: Topology2Repository | None = None,
    snmp_interfaces: SnmpInterfaceService | None = None,
) -> list:
    @tool
    async def get_junos_system(host: str, force_refresh: bool = False) -> str:
        """Get read-only live Junos system identity/version information for one exact generated-inventory host. Results are Redis-cached across requests. force_refresh bypasses data cache but never the per-device safety cooldown."""
        canonical, inventory_host, identity_error = await resolve_host_locator(
            topology_repository, host, backend="inventory"
        )
        arguments = {"host": canonical or host, "operation": "system"}
        return await execute_tool(
            "get_junos_system",
            arguments,
            lambda: (
                identity_error
                or juniper_netconf.query(
                    inventory_host, "system", force_refresh=force_refresh
                )
            ),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_junos_chassis(host: str, force_refresh: bool = False) -> str:
        """Get read-only Junos chassis hardware inventory, including installed components and serial numbers. Uses a long-lived Redis cache; force_refresh cannot bypass the device cooldown."""
        canonical, inventory_host, identity_error = await resolve_host_locator(
            topology_repository, host, backend="inventory"
        )
        arguments = {"host": canonical or host, "operation": "chassis"}
        # Collect chassis.
        async def collect_chassis() -> dict[str, Any]:
            if identity_error:
                return identity_error
            result = await juniper_netconf.query(
                inventory_host, "chassis", force_refresh=force_refresh
            )
            if (
                result.get("error") in {"netconf_host_busy", "netconf_transport_error"}
                and snmp_interfaces is not None
                and topology_repository is not None
            ):
                identity = await topology_repository.resolve_host_identity(canonical or host)
                locators = identity.get("locators") if isinstance(identity, dict) else {}
                address = locators.get("address") if isinstance(locators, dict) else None
                if address:
                    fallback = await snmp_interfaces.query_inventory(
                        host=canonical or host, address=str(address)
                    )
                    if (
                        not fallback.get("error")
                        and fallback.get("coverage", {}).get("entity_mib_supported") is True
                    ):
                        fallback["fallback_from"] = result["error"]
                        return fallback
            return result

        return await execute_tool(
            "get_junos_chassis",
            arguments,
            collect_chassis,
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_junos_interfaces(
        host: str,
        interface: str = "",
        detail: bool = False,
        force_refresh: bool = False,
    ) -> str:
        """Get read-only Junos interface state. Empty interface returns a bounded terse overview. detail=true requires one exact interface and returns its detailed state. Results are cached and rate-limited per device."""
        if detail and not interface.strip():
            return _json({"error": "detail_requires_exact_interface", "host": host})
        operation = "interface_detail" if detail else "interfaces"
        canonical, inventory_host, identity_error = await resolve_host_locator(
            topology_repository, host, backend="inventory"
        )
        arguments = {
            "host": canonical or host,
            "operation": operation,
            "selector": interface,
        }

        # Produce query interfaces for the agent's evidence workflow.
        async def query_interfaces() -> dict[str, Any]:
            if identity_error:
                return identity_error
            result = await juniper_netconf.query(
                inventory_host, operation, selector=interface, force_refresh=force_refresh
            )
            if (
                operation == "interfaces"
                and snmp_interfaces is not None
                and result.get("error") in {"netconf_host_busy", "netconf_transport_error"}
                and topology_repository is not None
            ):
                identity = await topology_repository.resolve_host_identity(canonical or host)
                locators = identity.get("locators") if isinstance(identity, dict) else {}
                address = locators.get("address") if isinstance(locators, dict) else None
                if address:
                    return await snmp_interfaces.query_interfaces(
                        host=canonical or host, address=str(address),
                        fallback_from=str(result["error"]),
                    )
            return result

        return await execute_tool(
            "get_junos_interfaces",
            arguments,
            query_interfaces,
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_junos_diagnostics(
        host: str,
        diagnostic: Literal[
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
        ],
        selector: str = "",
        table: str = "inet.0",
        force_refresh: bool = False,
    ) -> str:
        """Run one allow-listed read-only Junos diagnostic. Health operations cover alarms, chassis environment, routing-engine load/memory and storage. Protocol operations cover LLDP, LACP, BGP, OSPF, IS-IS, route summary and VLANs. selector is an exact interface for optics/LACP/optional LLDP, neighbor IP for BGP, destination prefix for route, IP for ARP, or exact MAC for mac_table. Large unfiltered route, ARP and MAC tables are prohibited. Redis cache, single-flight and per-device cooldown always apply."""
        canonical, inventory_host, identity_error = await resolve_host_locator(
            topology_repository, host, backend="inventory"
        )
        arguments = {
            "host": canonical or host,
            "operation": diagnostic,
            "selector": selector,
            "table": table,
        }

        # Collect diagnostic.
        async def collect_diagnostic() -> dict[str, Any]:
            if identity_error:
                return identity_error
            result = await juniper_netconf.query(
                inventory_host, diagnostic, selector=selector,
                table=table, force_refresh=force_refresh,
            )
            alternatives = {
                "environment": "sensors",
                "storage": "storage",
                "lldp": "neighbors",
                "vlans": "vlan_names",
            }
            if (
                result.get("error") in {"netconf_host_busy", "netconf_transport_error"}
                and diagnostic in alternatives
                and not selector
                and snmp_interfaces is not None
                and topology_repository is not None
            ):
                identity = await topology_repository.resolve_host_identity(canonical or host)
                locators = identity.get("locators") if isinstance(identity, dict) else {}
                address = locators.get("address") if isinstance(locators, dict) else None
                if address:
                    fallback = await snmp_interfaces.query_standard(
                        host=canonical or host, address=str(address),
                        operation=alternatives[diagnostic],
                    )
                    supported = fallback.get("coverage", {}).get("supported")
                    if not fallback.get("error") and supported:
                        fallback["fallback_from"] = result["error"]
                        fallback["requested_operation"] = diagnostic
                        fallback["coverage"] = {
                            **fallback["coverage"],
                            "complete": False,
                            "reduced_from_netconf": True,
                        }
                        return fallback
            return result

        return await execute_tool(
            "get_junos_diagnostics",
            arguments,
            collect_diagnostic,
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_junos_committed_config(
        host: str,
        hierarchy: Literal[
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
        ],
        force_refresh: bool = False,
    ) -> str:
        """Get one allow-listed hierarchy from the committed Junos configuration in display-set form. Candidate configuration and write operations are inaccessible. Credentials, communities and key material are redacted before caching or model exposure."""
        canonical, inventory_host, identity_error = await resolve_host_locator(
            topology_repository, host, backend="inventory"
        )
        arguments = {
            "host": canonical or host,
            "operation": "config",
            "selector": hierarchy,
        }
        return await execute_tool(
            "get_junos_committed_config",
            arguments,
            lambda: (
                identity_error
                or juniper_netconf.query(
                    inventory_host,
                    "config",
                    selector=hierarchy,
                    force_refresh=force_refresh,
                )
            ),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    return [
        get_junos_system,
        get_junos_chassis,
        get_junos_interfaces,
        get_junos_diagnostics,
        get_junos_committed_config,
    ]
