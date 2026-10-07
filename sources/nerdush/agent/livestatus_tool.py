"""Model-visible free-form LQL, sharing the request's retained result lifecycle."""

from __future__ import annotations

from pathlib import Path

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from nerdush.config import (
    LivestatusQuerySettings,
    ToolLoggingSettings,
    ToolResultEncoding,
)
from nerdush.lql import LivestatusQueryService
from nerdush.prompts import load_prompt_file
from nerdush.topology2.query_language import QueryError

from .tool_execution import execute_tool
from .topology2_tool import graph_scope


class LQLRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(description="One multiline Checkmk LQL GET request, with real newline characters.")


def register_livestatus_tools(service: LivestatusQueryService, results, *,
                              settings: LivestatusQuerySettings,
                              tool_logging: ToolLoggingSettings,
                              tool_result_encoding: ToolResultEncoding) -> list[StructuredTool]:
    async def query_livestatus(query: str) -> str:
        async def run():
            result = await service.query(query)
            from nerdush.observations.adapters import normalize_result
            result = normalize_result(result, results.observation_policy)
            if result.get("error"):
                return result
            try:
                return results.retain_report(result, scope=graph_scope())
            except QueryError as exc:
                return {"error": str(exc), "source": "livestatus", "query_complete": False,
                        "instruction": "Narrow the selection or aggregate it with Stats; no partial rows were returned."}

        return await execute_tool("query_livestatus", {"query": query}, run,
                                  tool_logging, tool_result_encoding, cache_enabled=False)

    language = settings.language_description or load_prompt_file(
        Path(__file__).resolve().parents[2] / settings.language_file)
    bounds = (f"\nRuntime bounds: query {settings.max_query_bytes} bytes; response "
              f"{settings.max_response_bytes} bytes; total deadline {settings.timeout_seconds}s "
              f"including queue; core Timelimit capped at {settings.timelimit_seconds}s. "
              f"Retention allows {results.limits.max_rows} rows and {results.limits.max_result_bytes} bytes; "
              f"model preview has at most {results.limits.page_size} rows. No Limit is added.")
    return [StructuredTool.from_function(name="query_livestatus", coroutine=query_livestatus,
                                         args_schema=LQLRequest, description=language + bounds)]
