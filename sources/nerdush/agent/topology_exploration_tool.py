"""The explore_topology tool -- one of the eight tools the model can
actually choose (see INTERNAL_RUNTIME_TOOL_NAMES in agent/tools.py and
tests/test_agent_tool_visibility.py, the safety net this split must keep
passing).

Fourth of the eight model-visible tools moved out of build_agent_tools.
Dispatches to five different topology tools by name through
invoke_internal_tool, depending on `operation`. Like the topology cluster
itself (topology_tools.py, 0.9.64), this one does not thread tool_cache
through at all -- that is original behavior, preserved as-is.

Verbatim move, diffed line for line against the original.
"""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.tools import tool

from nerdush.config import ToolLoggingSettings, ToolResultEncoding

from .tool_execution import execute_tool, invoke_internal_tool


# Register topology exploration tools.
# The public tool closures are bound here; calls cross the shared execution boundary for
# cache, evidence, and logging behavior.
def register_topology_exploration_tools(
    internal_tools: dict[str, Any],
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
) -> list:
    @tool
    async def explore_topology(
        operation: Literal[
            "resolve", "search", "neighborhood", "impact", "unaccounted"
        ],
        target: str = "",
        query: str = "",
        relations: str = "",
        depth: int = 1,
        limit: int = 100,
    ) -> str:
        """Resolve identities and explore canonical topology without source-specific tools.

        Resolve accepts a name, DNS alias, IP or MAC and returns the canonical host.
        Search finds assets, neighborhood follows bounded relations, impact follows
        only causal dependencies, and unaccounted reports counts of unresolved
        raw observations that were withheld from canonical topology.
        """
        bounded_depth = max(1, min(int(depth), 3))
        bounded_limit = max(1, min(int(limit), 500))
        arguments = {
            "operation": operation,
            "target": target,
            "query": query,
            "relations": relations,
            "depth": bounded_depth,
            "limit": bounded_limit,
        }

        # Produce operation impl for the agent's evidence workflow.
        async def operation_impl() -> object:
            if operation == "resolve":
                value = target or query
                if not value:
                    return {"error": "target_required"}
                return await invoke_internal_tool(
                    internal_tools, "resolve_host_identity", {"query": value}
                )
            if operation == "search":
                if not query:
                    return {"error": "search_query_required"}
                return await invoke_internal_tool(
                    internal_tools,
                    "search_topology_assets",
                    {"query": query, "limit": bounded_limit},
                )
            if operation == "neighborhood":
                if not target:
                    return {"error": "target_required"}
                return await invoke_internal_tool(
                    internal_tools,
                    "get_topology_subgraph",
                    {
                        "asset": target,
                        "depth": bounded_depth,
                        "relations": relations,
                    },
                )
            if operation == "impact":
                if not target:
                    return {"error": "target_required"}
                return await invoke_internal_tool(
                    internal_tools,
                    "get_topology_blast_radius",
                    {"asset": target, "depth": bounded_depth},
                )
            if operation == "unaccounted":
                return await invoke_internal_tool(
                    internal_tools, "get_unaccounted_hosts", {"limit": bounded_limit}
                )
            return {"error": "unsupported_topology_operation"}

        return await execute_tool(
            "explore_topology",
            arguments,
            operation_impl,
            tool_logging,
            tool_result_encoding,
        )

    return [explore_topology]
