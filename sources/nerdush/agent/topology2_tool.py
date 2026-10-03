"""Expose the unified topology2 graph with its complete generated description."""

from __future__ import annotations

from typing import Any

from langchain_core.tools import tool

from nerdush.config import (
    ToolLoggingSettings,
    ToolResultEncoding,
    Topology2QuerySettings,
)
from nerdush.observability import current_request_id
from nerdush.tool_runtime import collector_source_enabled, current_tool_state
from nerdush.topology2.query import GraphQueryService
from nerdush.topology2.repository import Topology2Repository

from .tool_execution import execute_tool


def register_topology2_tools(
    repository: Topology2Repository,
    *,
    limits: Topology2QuerySettings,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
) -> list:
    """Create one LLM-visible tool, with cursors isolated to the active turn."""
    service = GraphQueryService(repository, limits)

    @tool(description=service.schema.description())
    async def query_topology2(request: dict[str, Any]) -> str:
        """Read schema, execute a graph query or continue its materialized result."""
        state = current_tool_state()
        scope = f"{current_request_id()}:{id(state)}"

        async def operation() -> dict:
            """Apply existing source switches before reading resident or Live evidence."""
            return await service.query(
                request,
                scope=scope,
                static_enabled=collector_source_enabled("cache"),
                live_enabled=collector_source_enabled("checkmk"),
            )

        return await execute_tool(
            "query_topology2",
            {"request": request},
            operation,
            tool_logging,
            tool_result_encoding,
            cache_enabled=False,
        )

    return [query_topology2]
