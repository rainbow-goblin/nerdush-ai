"""Internal read-only SNMP hardware collector for verified inventory hosts."""

from __future__ import annotations

from typing import Literal

from langchain_core.tools import tool

from nerdush.config import ToolCacheSettings, ToolLoggingSettings, ToolResultEncoding
from nerdush.discovery.snmp_tools import SnmpInterfaceService
from nerdush.topology2.repository import Topology2Repository

from .tool_execution import execute_tool


# Register snmp tools.
# The public tool closures are bound here; calls cross the shared execution boundary for
# cache, evidence, and logging behavior.
def register_snmp_tools(
    snmp: SnmpInterfaceService,
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
    tool_cache: ToolCacheSettings,
    topology_repository: Topology2Repository | None,
) -> list:
    # Produce resolved address for the agent's evidence workflow.
    async def resolved_address(host: str):
        if topology_repository is None:
            return "", "", {"error": "host_identity_unavailable", "host": host}
        identity = await topology_repository.resolve_host_identity(host)
        if identity.get("status") != "verified":
            return "", "", {
                "error": str(identity.get("error") or "host_identity_not_found"),
                "query": host,
            }
        locators = identity.get("locators") or {}
        address = locators.get("address") if isinstance(locators, dict) else None
        if not address:
            return "", "", {"error": "snmp_address_unavailable", "host": host}
        return str(identity.get("canonical_name") or host), str(address), None

    @tool
    async def get_snmp_inventory(host: str, force_refresh: bool = False) -> str:
        """Read standard SNMP system identity and ENTITY-MIB physical components for one verified inventory host."""
        # Collect the requested value.
        async def collect():
            canonical, address, error = await resolved_address(host)
            if error:
                return error
            return await snmp.query_inventory(
                host=canonical, address=address
            )

        return await execute_tool(
            "get_snmp_inventory", {"host": host}, collect,
            tool_logging, tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_snmp_interfaces(host: str, force_refresh: bool = False) -> str:
        """Read standard SNMP IF-MIB interface names and counters for one verified inventory host."""
        # Collect the requested value.
        async def collect():
            canonical, address, error = await resolved_address(host)
            if error:
                return error
            return await snmp.query_interfaces(host=canonical, address=address)

        return await execute_tool(
            "get_snmp_interfaces", {"host": host}, collect,
            tool_logging, tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_snmp_standard(
        host: str,
        operation: Literal[
            "system", "sensors", "storage", "neighbors", "vlan_names", "mac_table"
        ],
        force_refresh: bool = False,
    ) -> str:
        """Read system identity, sensors, storage, LLDP, VLAN names or bridge MAC entries via SNMP."""
        # Collect the requested value.
        async def collect():
            canonical, address, error = await resolved_address(host)
            if error:
                return error
            return await snmp.query_standard(
                host=canonical, address=address, operation=operation
            )

        return await execute_tool(
            "get_snmp_standard", {"host": host, "operation": operation}, collect,
            tool_logging, tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_snmp_subtree(
        host: str,
        profile: str = "",
        root: str = "",
        cursor: str = "",
        limit: int = 128,
        force_refresh: bool = False,
    ) -> str:
        """Page a read-only SNMP MIB subtree for a verified host. Use named standard or vendor profiles; next_cursor continues without omitting rows."""
        # Collect the requested value.
        async def collect():
            canonical, address, error = await resolved_address(host)
            if error:
                return error
            return await snmp.query_subtree(
                host=canonical, address=address, profile=profile,
                root=root, cursor=cursor, limit=limit,
            )

        return await execute_tool(
            "get_snmp_subtree",
            {"host": host, "profile": profile, "root": root, "cursor": cursor, "limit": limit},
            collect, tool_logging, tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    return [get_snmp_inventory, get_snmp_interfaces, get_snmp_standard, get_snmp_subtree]
