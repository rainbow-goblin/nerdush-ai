"""register_pfsense_tools no longer needs the whole tool factory built just
to exercise it. tests/test_agent_tools.py already covers get_pfsense_config
end to end through the full factory; these cover it directly, plus the
identity-error path that requires a topology_repository stub.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.pfsense_tools import register_pfsense_tools
from nerdush.config import ToolCacheSettings, ToolLoggingSettings


# Set up the test scenario for tools.
def _tools(*, topology_repository=None):
    pfsense_config = SimpleNamespace(query=AsyncMock(return_value={"ok": True}))
    tools = register_pfsense_tools(
        pfsense_config,
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="compact",
        tool_cache=ToolCacheSettings(),
        topology_repository=topology_repository,
    )
    return {tool.name: tool for tool in tools}, pfsense_config


# Invoke the requested value.
def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


# Regression case: registers the one tool.
def test_registers_the_one_tool() -> None:
    tools, _ = _tools()
    assert set(tools) == {"get_pfsense_config"}


# Regression case: queries the pfsense service for the requested section.
def test_queries_the_pfsense_service_for_the_requested_section() -> None:
    tools, pfsense_config = _tools()
    result = _invoke(tools["get_pfsense_config"], host="fw01", section="firewall")
    assert result["ok"] is True
    pfsense_config.query.assert_awaited_once_with(
        "fw01", "firewall", selector="", force_refresh=False
    )


# Regression case: unverified host reports the identity error without querying.
def test_unverified_host_reports_the_identity_error_without_querying() -> None:
    topology_repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={"status": "ambiguous", "error": "multiple_candidates"}
        )
    )
    tools, pfsense_config = _tools(topology_repository=topology_repository)
    result = _invoke(tools["get_pfsense_config"], host="fw01", section="summary")
    assert result == {"error": "multiple_candidates", "query": "fw01"}
    pfsense_config.query.assert_not_awaited()
