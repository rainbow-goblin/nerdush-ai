"""The network-probe tool.

Internal-only (see INTERNAL_RUNTIME_TOOL_NAMES in agent/tools.py and
tests/test_agent_tool_visibility.py, the safety net this split must keep
passing). Smallest possible cluster: one tool, one dependency, no shared
helper of its own. Verbatim move, diffed line for line against the
original.
"""

from __future__ import annotations

from typing import Literal

from langchain_core.tools import tool

from nerdush.config import ToolCacheSettings, ToolLoggingSettings, ToolResultEncoding
from nerdush.discovery.network_probe_tools import NetworkProbeService

from .tool_execution import execute_tool


# Register network probe tools.
def register_network_probe_tools(
    network_probes: NetworkProbeService,
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
    tool_cache: ToolCacheSettings,
) -> list:
    @tool
    async def run_network_probe(
        target: str,
        probe: Literal["ping", "mtr", "tracepath", "tcp", "http", "tls", "dns"],
        source: str = "monitoring",
        port: int = 0,
        path: str = "/",
        scheme: Literal["http", "https"] = "https",
        count: int = 4,
        force_refresh: bool = False,
    ) -> str:
        """Run one cached bounded network-path probe from monitoring or an exact Linux inventory host. Targets must remain inside configured discovery networks/DNS suffixes and TCP ports are allow-listed. Rate limits apply even with force_refresh."""
        arguments = {
            "target": target,
            "probe": probe,
            "source": source,
            "port": port,
            "path": path,
            "scheme": scheme,
            "count": count,
        }
        return await execute_tool(
            "run_network_probe",
            arguments,
            lambda: network_probes.query(
                target,
                probe,
                source=source,
                port=port,
                path=path,
                scheme=scheme,
                count=count,
                force_refresh=force_refresh,
            ),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    return [run_network_probe]
