"""The run_network_diagnostics tool -- one of the eight tools the model can
actually choose (see INTERNAL_RUNTIME_TOOL_NAMES in agent/tools.py and
tests/test_agent_tool_visibility.py, the safety net this split must keep
passing).

Third of the eight model-visible tools moved out of build_agent_tools.
Dispatches to discover_network_hosts/run_network_probe by name through
invoke_internal_tool, exactly as search_operational_knowledge dispatches to
search_confirmed_incidents.

Verbatim move, diffed line for line against the original.
"""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.tools import tool

from nerdush.config import ToolCacheSettings, ToolLoggingSettings, ToolResultEncoding

from .tool_execution import execute_tool, invoke_internal_tool


# Register network diagnostics tools.
# The public tool closures are bound here; calls cross the shared execution boundary for
# cache, evidence, and logging behavior.
def register_network_diagnostics_tools(
    internal_tools: dict[str, Any],
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
    tool_cache: ToolCacheSettings,
) -> list:
    @tool
    async def run_network_diagnostics(
        operation: Literal["probe", "discover"],
        target: str = "",
        probe: Literal[
            "ping", "mtr", "tracepath", "tcp", "http", "tls", "dns"
        ] = "ping",
        source: str = "monitoring",
        network_id: str = "",
        port: int = 0,
        path: str = "/",
        force_refresh: bool = False,
    ) -> str:
        """Run a bounded read-only network probe or discovery operation.

        Probe uses allow-listed ping, path, TCP, HTTP, TLS or DNS checks. Discover
        runs only in configured allow-listed networks. No arbitrary command,
        address range, port, credential or configuration change is accepted.
        """
        arguments = {
            "operation": operation,
            "target": target,
            "probe": probe,
            "source": source,
            "network_id": network_id,
            "port": port,
            "path": path,
        }

        # Produce operation impl for the agent's evidence workflow.
        async def operation_impl() -> object:
            if operation == "discover":
                return await invoke_internal_tool(
                    internal_tools,
                    "discover_network_hosts",
                    {"network_id": network_id},
                    force_refresh=force_refresh,
                )
            if operation == "probe":
                if not target:
                    return {"error": "target_required"}
                return await invoke_internal_tool(
                    internal_tools,
                    "run_network_probe",
                    {
                        "target": target,
                        "probe": probe,
                        "source": source,
                        "port": port,
                        "path": path,
                    },
                    force_refresh=force_refresh,
                )
            return {"error": "unsupported_network_operation"}

        return await execute_tool(
            "run_network_diagnostics",
            arguments,
            operation_impl,
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    return [run_network_diagnostics]
