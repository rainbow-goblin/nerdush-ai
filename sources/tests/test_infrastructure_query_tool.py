"""register_infrastructure_query_tools no longer needs the whole tool
factory built just to exercise it. tests/test_agent_tools.py already covers
the evidence/fleet_evidence projection paths end to end through the full
container; these tests cover the simpler dispatch operations directly.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.infrastructure_query_tool import register_infrastructure_query_tools
from nerdush.config import ToolLoggingSettings


# Set up the test scenario for tools.
def _tools(*, topology=None, **internal_tools):
    topology = topology or SimpleNamespace(
        group_hosts_by_monitoring_selector=AsyncMock(return_value={"ok": True})
    )
    tools = register_infrastructure_query_tools(
        topology,
        internal_tools,
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="compact",
    )
    return {tool.name: tool for tool in tools}, topology


# Invoke the requested value.
def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


# Regression case: registers the one tool.
def test_registers_the_one_tool() -> None:
    tools, _ = _tools()
    assert set(tools) == {"query_infrastructure"}


# Regression case: group dispatches directly to topology not internal tools.
def test_group_dispatches_directly_to_topology_not_internal_tools() -> None:
    tools, topology = _tools()

    result = _invoke(tools["query_infrastructure"], operation="group", query="linux")

    assert result == {"ok": True}
    topology.group_hosts_by_monitoring_selector.assert_awaited_once_with("linux")


# Regression case: targets list is joined into comma separated text.
