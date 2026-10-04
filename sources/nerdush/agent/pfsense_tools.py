"""The pfSense configuration tool.

Internal-only (see INTERNAL_RUNTIME_TOOL_NAMES in agent/tools.py and
tests/test_agent_tool_visibility.py, the safety net this split must keep
passing): the model never picks it directly, only
inspect_infrastructure/query_infrastructure do, by name.

Third cluster moved out of build_agent_tools, after Junos (0.9.60) and Linux
(0.9.61). Smallest remaining cluster: one tool, two shared dependencies
already extracted (host_locator.py, tool_execution.py). Verbatim move,
diffed line for line against the original.
"""

from __future__ import annotations

from typing import Literal

from langchain_core.tools import tool

from nerdush.config import ToolCacheSettings, ToolLoggingSettings, ToolResultEncoding
from nerdush.discovery.pfsense_config import PfSenseConfigService
from nerdush.topology2.repository import Topology2Repository

from .host_locator import resolve_host_locator
from .tool_execution import execute_tool


# Register pfsense tools.
# The public tool closures are bound here; calls cross the shared execution boundary for
# cache, evidence, and logging behavior.
def register_pfsense_tools(
    pfsense_config: PfSenseConfigService,
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
    tool_cache: ToolCacheSettings,
    topology_repository: Topology2Repository | None = None,
) -> list:
    @tool
    async def get_pfsense_config(
        host: str,
        section: Literal[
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
        ],
        selector: str = "",
        force_refresh: bool = False,
    ) -> str:
        """Get one normalized secret-free section of the cached pfSense configuration. Hosts must be in the generated [pfsense] inventory group. The collector reads only /cf/conf/config.xml over direct OpenSSH, stores no raw XML, and reuses the parsed snapshot until an explicit refresh or discovery detects a changed SHA-256 digest. selector applies a bounded textual filter inside the selected section."""
        canonical, inventory_host, identity_error = await resolve_host_locator(
            topology_repository, host, backend="inventory"
        )
        arguments = {
            "host": canonical or host,
            "section": section,
            "selector": selector,
        }
        return await execute_tool(
            "get_pfsense_config",
            arguments,
            lambda: (
                identity_error
                or pfsense_config.query(
                    inventory_host,
                    section,
                    selector=selector,
                    force_refresh=force_refresh,
                )
            ),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    return [get_pfsense_config]
