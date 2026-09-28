"""The network-discovery tool.

Internal-only (see INTERNAL_RUNTIME_TOOL_NAMES in agent/tools.py and
tests/test_agent_tool_visibility.py, the safety net this split must keep
passing). Smallest possible cluster: one tool, one dependency, no shared
helper of its own. Verbatim move, diffed line for line against the
original.
"""

from __future__ import annotations

from langchain_core.tools import tool

from nerdush.config import ToolLoggingSettings, ToolResultEncoding
from nerdush.network import NetworkDiscoveryService

from .tool_execution import execute_tool


# Register network discovery tools.
def register_network_discovery_tools(
    network_discovery: NetworkDiscoveryService,
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
) -> list:
    @tool
    async def discover_network_hosts(
        network_id: str = "", force_refresh: bool = False
    ) -> str:
        """Discover ICMP-reachable IPv4 hosts with fping in configured allow-listed networks. Use the Redis-cached result until its discovery TTL expires; an expired or missing cache is rescanned automatically. network_id must be a configured network id; empty or 'all' means all configured networks. Set force_refresh=true only for an explicit deliberate rescan."""
        arguments = {"network_id": network_id}
        return await execute_tool(
            "discover_network_hosts",
            arguments,
            lambda: network_discovery.discover(
                network_id=network_id, force_refresh=force_refresh
            ),
            tool_logging,
            tool_result_encoding,
            cache_enabled=False,
            force_refresh=force_refresh,
        )

    return [discover_network_hosts]
