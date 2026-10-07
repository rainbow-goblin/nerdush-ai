"""The only model-visible infrastructure data tool."""

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from nerdush.infrastructure_query import InfrastructureQueryService

from .tool_execution import execute_tool
from .topology2_tool import graph_scope


class InfrastructureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(description="One extended, multiline read-only LQL GET request.")


def register_infrastructure_query_v2_tool(
    service: InfrastructureQueryService, *, tool_logging, tool_result_encoding,
):
    async def query_infrastructure(query: str) -> str:
        return await execute_tool(
            "query_infrastructure", {"query": query},
            lambda: service.query(query, scope=graph_scope()),
            tool_logging, tool_result_encoding, cache_enabled=False,
        )

    guide = (
        "One read-only infrastructure query. Use GET <collection> followed by "
        "native LQL Columns, Filter, And, Or, Negate, Stats, StatsGroupBy, "
        "OrderBy and Limit headers. The optional Freshness: auto|snapshot|live "
        "header controls eligibility; source priority is configured by the runtime. "
        "GET schema returns the resident type catalogue. GET result with "
        "ResultRef: <ref> applies local LQL filters and aggregates to complete "
        "retained rows without recollection. GET problems accepts "
        "Severity: all|critical, Actionable: true|false, and optional Host: <name>. "
        "GET hosts and other resident paths use topology2 LQL; native Livestatus "
        "tables use direct socket LQL. The tool tries eligible sources in priority "
        "order when a selection is empty, incomplete or fails. It returns retained "
        "result_ref and bounded rows with observations, source_attempts, availability "
        "and issues. Missing data is unknown unless every eligible source proves "
        "an empty complete selection. Use result_ref in the final AnswerDraft."
    )
    return StructuredTool.from_function(
        name="query_infrastructure", coroutine=query_infrastructure,
        args_schema=InfrastructureRequest, description=guide,
    )
