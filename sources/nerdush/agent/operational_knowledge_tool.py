"""The search_operational_knowledge tool -- one of the eight tools the model
can actually choose (see INTERNAL_RUNTIME_TOOL_NAMES in agent/tools.py and
tests/test_agent_tool_visibility.py, the safety net this split must keep
passing).

First of the eight model-visible tools moved out of build_agent_tools,
smallest first. Depends on invoke_internal_tool (tool_execution.py) and the
fully assembled internal_tools dict -- both already exist by the time
build_agent_tools calls this factory, since every internal cluster is
extracted and concatenated before any model-visible tool is registered.

Verbatim move, diffed line for line against the original.
"""

from __future__ import annotations

from typing import Any

from langchain_core.tools import tool

from nerdush.config import ToolLoggingSettings, ToolResultEncoding

from .tool_execution import execute_tool, invoke_internal_tool


# Register operational knowledge tools.
def register_operational_knowledge_tools(
    internal_tools: dict[str, Any],
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
) -> list:
    @tool
    async def search_operational_knowledge(
        query: str,
        target: str = "",
        service: str = "",
        limit: int = 5,
    ) -> str:
        """Search confirmed incident knowledge, optionally scoped to one target or service.

        This is historical supporting evidence only. It never substitutes for
        current live monitoring or infrastructure evidence.
        """
        bounded_limit = max(1, min(int(limit), 10))
        arguments = {
            "query": query,
            "target": target,
            "service": service,
            "limit": bounded_limit,
        }

        # Produce operation impl for the agent's evidence workflow.
        async def operation_impl() -> object:
            return await invoke_internal_tool(
                internal_tools,
                "search_confirmed_incidents",
                {
                    "query": query,
                    "host": target,
                    "service": service,
                    "limit": bounded_limit,
                },
            )

        return await execute_tool(
            "search_operational_knowledge",
            arguments,
            operation_impl,
            tool_logging,
            tool_result_encoding,
        )

    return [search_operational_knowledge]
