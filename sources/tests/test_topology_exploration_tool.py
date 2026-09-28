"""register_topology_exploration_tools no longer needs the whole tool
factory built just to exercise it.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

from nerdush.agent.topology_exploration_tool import (
    register_topology_exploration_tools,
)
from nerdush.config import ToolLoggingSettings


# Set up the test scenario for tools.
def _tools(**internal_tools):
    return {
        tool.name: tool
        for tool in register_topology_exploration_tools(
            internal_tools,
            tool_logging=ToolLoggingSettings(enabled=False),
            tool_result_encoding="compact",
        )
    }


# Invoke the requested value.
def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


# Regression case: registers the one tool.
def test_registers_the_one_tool() -> None:
    tools = _tools()
    assert set(tools) == {"explore_topology"}


# Regression case: resolve requires a target or query.
def test_resolve_requires_a_target_or_query() -> None:
    tools = _tools()
    result = _invoke(tools["explore_topology"], operation="resolve")
    assert result == {"error": "target_required"}


# Regression case: resolve prefers target over query.
def test_resolve_prefers_target_over_query() -> None:
    resolve = AsyncMock()
    resolve.ainvoke = AsyncMock(return_value='{"ok": true}')
    tools = _tools(resolve_host_identity=resolve)

    result = _invoke(
        tools["explore_topology"], operation="resolve", target="node2", query="ignored"
    )

    assert result == {"source_tool": "resolve_host_identity", "result": {"ok": True}}
    resolve.ainvoke.assert_awaited_once_with({"query": "node2"})


# Regression case: search requires a query.
def test_search_requires_a_query() -> None:
    tools = _tools()
    result = _invoke(tools["explore_topology"], operation="search")
    assert result == {"error": "search_query_required"}


# Regression case: neighborhood dispatches to topology subgraph.
def test_neighborhood_dispatches_to_topology_subgraph() -> None:
    subgraph = AsyncMock()
    subgraph.ainvoke = AsyncMock(return_value='{"ok": true}')
    tools = _tools(get_topology_subgraph=subgraph)

    result = _invoke(
        tools["explore_topology"],
        operation="neighborhood",
        target="node2",
        depth=2,
        relations="lldp",
    )

    assert result["source_tool"] == "get_topology_subgraph"
    subgraph.ainvoke.assert_awaited_once_with(
        {"asset": "node2", "depth": 2, "relations": "lldp"}
    )


# Regression case: unaccounted needs no target or query.
def test_unaccounted_needs_no_target_or_query() -> None:
    unaccounted = AsyncMock()
    unaccounted.ainvoke = AsyncMock(return_value="[]")
    tools = _tools(get_unaccounted_hosts=unaccounted)

    result = _invoke(tools["explore_topology"], operation="unaccounted", limit=50)

    assert result == {"source_tool": "get_unaccounted_hosts", "result": []}
    unaccounted.ainvoke.assert_awaited_once_with({"limit": 50})
