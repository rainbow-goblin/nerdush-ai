"""register_network_probe_tools no longer needs the whole tool factory built
just to exercise it.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.network_probe_tool import register_network_probe_tools
from nerdush.config import ToolCacheSettings, ToolLoggingSettings


# Set up the test scenario for tools.
def _tools():
    network_probes = SimpleNamespace(query=AsyncMock(return_value={"ok": True}))
    tools = register_network_probe_tools(
        network_probes,
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="compact",
        tool_cache=ToolCacheSettings(),
    )
    return {tool.name: tool for tool in tools}, network_probes


# Invoke the requested value.
def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


# Regression case: registers the one tool.
def test_registers_the_one_tool() -> None:
    tools, _ = _tools()
    assert set(tools) == {"run_network_probe"}


# Regression case: forwards all probe parameters.
def test_forwards_all_probe_parameters() -> None:
    tools, network_probes = _tools()
    result = _invoke(
        tools["run_network_probe"],
        target="node2",
        probe="mtr",
        source="node3",
        port=443,
        path="/health",
        scheme="https",
        count=10,
    )
    assert result["ok"] is True
    network_probes.query.assert_awaited_once_with(
        "node2",
        "mtr",
        source="node3",
        port=443,
        path="/health",
        scheme="https",
        count=10,
        force_refresh=False,
    )
