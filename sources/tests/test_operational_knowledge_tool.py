"""register_operational_knowledge_tools no longer needs the whole tool
factory built just to exercise it. This is the first of the eight
model-visible tools extracted from build_agent_tools, so it also
demonstrates the pattern the remaining seven will follow: a fake
internal_tools dict standing in for the 39 already-extracted internal
collectors, exercised through invoke_internal_tool exactly as the real
container would.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

from nerdush.agent.operational_knowledge_tool import (
    register_operational_knowledge_tools,
)
from nerdush.config import ToolLoggingSettings


# Set up the test scenario for tools.
def _tools(*, search_confirmed_incidents=None):
    internal_tools = {}
    if search_confirmed_incidents is not None:
        internal_tools["search_confirmed_incidents"] = search_confirmed_incidents
    tools = register_operational_knowledge_tools(
        internal_tools,
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="compact",
    )
    return {tool.name: tool for tool in tools}, internal_tools


# Invoke the requested value.
def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


# Regression case: registers the one tool.
def test_registers_the_one_tool() -> None:
    tools, _ = _tools(search_confirmed_incidents=AsyncMock())
    assert set(tools) == {"search_operational_knowledge"}


# Regression case: delegates to search confirmed incidents by name.
def test_delegates_to_search_confirmed_incidents_by_name() -> None:
    incidents_tool = AsyncMock()
    incidents_tool.ainvoke = AsyncMock(return_value='{"ok": true}')
    tools, _ = _tools(search_confirmed_incidents=incidents_tool)

    result = _invoke(
        tools["search_operational_knowledge"],
        query="disk full",
        target="node2",
        service="storage",
        limit=3,
    )

    assert result == {
        "source_tool": "search_confirmed_incidents",
        "result": {"ok": True},
    }
    incidents_tool.ainvoke.assert_awaited_once_with(
        {"query": "disk full", "host": "node2", "service": "storage", "limit": 3}
    )


# Regression case: bounds the limit to ten.
def test_bounds_the_limit_to_ten() -> None:
    incidents_tool = AsyncMock()
    incidents_tool.ainvoke = AsyncMock(return_value="[]")
    tools, _ = _tools(search_confirmed_incidents=incidents_tool)

    _invoke(tools["search_operational_knowledge"], query="anything", limit=999)

    call_args = incidents_tool.ainvoke.await_args.args[0]
    assert call_args["limit"] == 10


# Regression case: missing source tool reports source not available.
def test_missing_source_tool_reports_source_not_available() -> None:
    tools, _ = _tools(search_confirmed_incidents=None)

    result = _invoke(tools["search_operational_knowledge"], query="anything")

    assert result == {
        "source_tool": "search_confirmed_incidents",
        "error": "source_not_available",
    }
