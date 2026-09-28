"""register_web_search_tools no longer needs the whole tool factory built
just to exercise it.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.web_search_tool import register_web_search_tools
from nerdush.config import ToolCacheSettings, ToolLoggingSettings
from nerdush.websearch import TavilyConfigurationError, TavilySearchError


# Set up the test scenario for tools.
def _tools(web_search):
    return {
        tool.name: tool
        for tool in register_web_search_tools(
            web_search,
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
    tools = _tools(None)
    assert set(tools) == {"search_web"}


# Regression case: returns unavailable when web search is not configured.
def test_returns_unavailable_when_web_search_is_not_configured() -> None:
    tools = _tools(None)
    result = _invoke(tools["search_web"], query="anything")
    assert result == {"error": "web_search_unavailable"}


# Regression case: forwards query and bounds max results.
def test_forwards_query_and_bounds_max_results() -> None:
    web_search = SimpleNamespace(
        search=AsyncMock(return_value={"ok": True}),
        settings=SimpleNamespace(cache_freshness_seconds=60),
    )
    tools = _tools(web_search)
    result = _invoke(tools["search_web"], query="CVE-2026-1234", max_results=999)
    assert result["ok"] is True
    web_search.search.assert_awaited_once_with(
        "CVE-2026-1234",
        max_results=10,
        search_depth="basic",
        topic="general",
        include_answer=False,
    )


# Regression case: configuration error is reported not raised.
def test_configuration_error_is_reported_not_raised() -> None:
    web_search = SimpleNamespace(
        search=AsyncMock(side_effect=TavilyConfigurationError("no api key")),
        settings=SimpleNamespace(cache_freshness_seconds=60),
    )
    tools = _tools(web_search)
    result = _invoke(tools["search_web"], query="anything")
    assert result == {
        "error": "web_search_not_configured",
        "detail": "no api key",
    }


# Regression case: search error is reported not raised.
def test_search_error_is_reported_not_raised() -> None:
    web_search = SimpleNamespace(
        search=AsyncMock(side_effect=TavilySearchError("timeout")),
        settings=SimpleNamespace(cache_freshness_seconds=60),
    )
    tools = _tools(web_search)
    result = _invoke(tools["search_web"], query="anything")
    assert result == {"error": "web_search_failed", "detail": "timeout"}
