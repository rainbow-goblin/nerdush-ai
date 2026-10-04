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
from .evidence_parts import read_parts


def graph_scope() -> str:
    """Bind results to the current request, including concurrent request isolation."""
    return f"{current_request_id()}:{id(current_tool_state())}"


def register_topology2_tools(
    repository: Topology2Repository,
    *,
    limits: Topology2QuerySettings,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
    service: GraphQueryService | None = None,
) -> list:
    """Create one LLM-visible tool, with cursors isolated to the active turn."""
    service = service or GraphQueryService(repository, limits)

    @tool(description=service.schema.description())
    async def query_topology2(request: dict[str, Any]) -> str:
        """Read schema, execute a graph query or continue its materialized result."""
        scope = graph_scope()

        async def operation() -> dict:
            """Apply existing source switches before reading resident or Live evidence."""
            if request.get("operation") == "read_result":
                if set(request) - {"operation", "evidence_refs", "start_part", "max_parts"}:
                    return {"error": "invalid_read_result_fields"}
                return await read_parts(
                    str(request.get("evidence_refs", "")),
                    request.get("max_parts", 4),
                    request.get("start_part", 1),
                    allowed_tools={"query_topology2"},
                )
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
