"""register_network_discovery_tools no longer needs the whole tool factory
built just to exercise it.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.network_discovery_tools import register_network_discovery_tools
from nerdush.config import ToolLoggingSettings


def _tools():
    network_discovery = SimpleNamespace(discover=AsyncMock(return_value={"ok": True}))
    tools = register_network_discovery_tools(
        network_discovery,
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="compact",
    )
    return {tool.name: tool for tool in tools}, network_discovery


def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


def test_registers_the_one_tool() -> None:
    tools, _ = _tools()
    assert set(tools) == {"discover_network_hosts"}


def test_forwards_network_id_and_force_refresh() -> None:
    tools, network_discovery = _tools()
    result = _invoke(
        tools["discover_network_hosts"], network_id="lab", force_refresh=True
    )
    assert result["ok"] is True
    network_discovery.discover.assert_awaited_once_with(
        network_id="lab", force_refresh=True
    )
