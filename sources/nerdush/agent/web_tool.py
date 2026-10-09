"""Register public search from the common YAML argument standard."""

from __future__ import annotations

from langchain_core.tools import StructuredTool

from nerdush.infrastructure_query.declaration import InfrastructureDeclaration
from nerdush.standards import InterfaceStandard
from nerdush.websearch import TavilyConfigurationError, TavilySearchError

from .tool_execution import execute_tool


def register_web_tools(
    web_search, *, tool_logging, tool_result_encoding, tool_cache,
    standard: InterfaceStandard, declaration: InfrastructureDeclaration,
) -> list:
    """Expose YAML-defined arguments and apply effective configuration defaults."""
    arguments = standard.tool_arguments("search_web", declaration)

    async def search_web(**supplied) -> str:
        """Resolve omitted/null values consistently before caching and execution."""
        values = standard.resolve_call("search_web", supplied)
        if web_search is not None:
            values["max_results"] = min(values["max_results"], web_search.settings.max_results_limit)

        async def operation_impl() -> object:
            """Keep provider-specific failures inside the shared tool boundary."""
            if web_search is None:
                return {"error": "web_search_unavailable"}
            try:
                return await web_search.search(**values)
            except TavilyConfigurationError as exc:
                return {"error": "web_search_not_configured", "detail": str(exc)}
            except TavilySearchError as exc:
                return {"error": "web_search_failed", "detail": str(exc)}

        return await execute_tool(
            "search_web", values, operation_impl, tool_logging, tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_policy=tool_cache,
            cache_freshness_seconds=web_search.settings.cache_freshness_seconds if web_search is not None else None,
        )

    return [StructuredTool.from_function(
        name="search_web", coroutine=search_web, args_schema=arguments,
        description=declaration.tools["search_web"].description)]
