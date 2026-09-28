"""The search_web tool -- one of the eight tools the model can actually
choose (see INTERNAL_RUNTIME_TOOL_NAMES in agent/tools.py and
tests/test_agent_tool_visibility.py, the safety net this split must keep
passing).

Second of the eight model-visible tools moved out of build_agent_tools.
Registered unconditionally (unlike the internal clusters' `if X is not
None:` guards): it degrades internally to an error payload when web_search
itself was not configured, rather than being omitted from the tool list.

Verbatim move, diffed line for line against the original.
"""

from __future__ import annotations

from typing import Literal

from langchain_core.tools import tool

from nerdush.config import ToolCacheSettings, ToolLoggingSettings, ToolResultEncoding
from nerdush.websearch import (
    TavilyConfigurationError,
    TavilySearchError,
    TavilySearchService,
)

from .tool_execution import _json, execute_tool


# Register web search tools.
# The public tool closures are bound here; calls cross the shared execution boundary for
# cache, evidence, and logging behavior.
def register_web_search_tools(
    web_search: TavilySearchService | None,
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
    tool_cache: ToolCacheSettings,
) -> list:
    @tool
    async def search_web(
        query: str,
        *,
        max_results: int = 5,
        search_depth: Literal["basic", "advanced"] = "basic",
        topic: Literal["general", "news", "finance"] = "general",
        include_answer: bool = False,
    ) -> str:
        """Search the public web for information outside this system's own inventory.

        Use this for anything the infrastructure tools cannot answer: vendor
        advisories, CVEs, release notes, documentation, or general knowledge.
        Do not use it as a substitute for live Check_MK/topology evidence
        about this environment's own hosts and services -- those questions
        go through inspect_infrastructure/query_infrastructure instead.
        search_depth="advanced" costs more and is slower; reserve it for
        queries basic search clearly failed to answer well.
        """
        if web_search is None:
            return _json({"error": "web_search_unavailable"})
        bounded_results = max(1, min(int(max_results), 10))

        # Produce operation impl for the agent's evidence workflow.
        async def operation_impl() -> object:
            try:
                return await web_search.search(
                    query,
                    max_results=bounded_results,
                    search_depth=search_depth,
                    topic=topic,
                    include_answer=include_answer,
                )
            except TavilyConfigurationError as exc:
                return {"error": "web_search_not_configured", "detail": str(exc)}
            except TavilySearchError as exc:
                return {"error": "web_search_failed", "detail": str(exc)}

        return await execute_tool(
            "search_web",
            {
                "query": query,
                "max_results": bounded_results,
                "search_depth": search_depth,
            },
            operation_impl,
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=web_search.settings.cache_freshness_seconds
            if web_search is not None
            else None,
        )

    return [search_web]
