"""register_network_diagnostics_tools no longer needs the whole tool factory
built just to exercise it.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

from nerdush.agent.network_diagnostics_tool import register_network_diagnostics_tools
from nerdush.config import ToolCacheSettings, ToolLoggingSettings


# Set up the test scenario for tools.
def _tools(**internal_tools):
    return {
        tool.name: tool
        for tool in register_network_diagnostics_tools(
            internal_tools,
            tool_logging=ToolLoggingSettings(enabled=False),
            tool_result_encoding="compact",
            tool_cache=ToolCacheSettings(),
        )
    }


# Invoke the requested value.
def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


# Regression case: registers the one tool.
def test_registers_the_one_tool() -> None:
    tools = _tools()
    assert set(tools) == {"run_network_diagnostics"}


# Regression case: discover dispatches to discover network hosts.
def test_discover_dispatches_to_discover_network_hosts() -> None:
    discover = AsyncMock()
    discover.ainvoke = AsyncMock(return_value='{"ok": true}')
    tools = _tools(discover_network_hosts=discover)

    result = _invoke(
        tools["run_network_diagnostics"], operation="discover", network_id="lab"
    )

    assert result == {"source_tool": "discover_network_hosts", "result": {"ok": True}}
    discover.ainvoke.assert_awaited_once_with({"network_id": "lab"})


# Regression case: probe requires a target.
def test_probe_requires_a_target() -> None:
    probe = AsyncMock()
    tools = _tools(run_network_probe=probe)

    result = _invoke(tools["run_network_diagnostics"], operation="probe")

    assert result == {"error": "target_required"}
    probe.ainvoke.assert_not_awaited()


# Regression case: probe dispatches to run network probe with its arguments.
def test_probe_dispatches_to_run_network_probe_with_its_arguments() -> None:
    probe = AsyncMock()
    probe.ainvoke = AsyncMock(return_value='{"ok": true}')
    tools = _tools(run_network_probe=probe)

    result = _invoke(
        tools["run_network_diagnostics"],
        operation="probe",
        target="node2",
        probe="mtr",
    )

    assert result == {"source_tool": "run_network_probe", "result": {"ok": True}}
    probe.ainvoke.assert_awaited_once_with(
        {
            "target": "node2",
            "probe": "mtr",
            "source": "monitoring",
            "port": 0,
            "path": "/",
        }
    )
