"""Expose the unified topology2 graph with its complete generated description."""

from __future__ import annotations

import logging
from typing import Literal

from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    create_model,
    field_validator,
)

from nerdush.config import (
    ToolLoggingSettings,
    ToolResultEncoding,
    Topology2QuerySettings,
)
from nerdush.observability import current_request_id
from nerdush.tool_runtime import collector_source_enabled, current_tool_state
from nerdush.topology2.query import GraphQueryService
from nerdush.topology2.repository import Topology2Repository

from .tool_execution import execute_tool


class ResultJoinKey(BaseModel):
    """Exact scalar paths used to correlate two complete retained selections."""
    model_config = ConfigDict(extra="forbid")
    left: str
    right: str


class ResultCombination(BaseModel):
    """Bounded local set operations and one-to-many joins; no source recollection."""
    model_config = ConfigDict(extra="forbid")
    result_ref: str
    how: Literal["inner", "left", "anti", "intersection", "union"]
    on: list[ResultJoinKey] | None = None


class TopologyPlan(BaseModel):
    """One direct object query or a retained-result continuation."""
    model_config = ConfigDict(extra="forbid")
    operation: Literal["query", "schema", "continue", "result"] = "query"
    query: str | None = None
    parameters: dict = Field(default_factory=dict)
    kinds: list[str] | None = None
    cursor: str | None = None
    page_size: int | None = None
    result_ref: str | None = None
    combine: ResultCombination | None = None

logger = logging.getLogger(__name__)


class ObservedTopology2Tool(StructuredTool):
    """Normalize an unambiguous call shape and record pre-execution validation failures."""

    _logging: ToolLoggingSettings = PrivateAttr()
    _encoding: ToolResultEncoding = PrivateAttr()

    async def ainvoke(self, input, config=None, **kwargs):
        """Keep rejected arguments inside the same budget, evidence and profiling boundary."""
        is_call = isinstance(input, dict) and input.get("type") == "tool_call"
        arguments = input.get("args", {}) if is_call else input
        if isinstance(arguments, dict) and "request" not in arguments:
            # Recover the exact documented plan if a model omits only its wrapper.
            # Unknown top-level keys still go through ordinary typed validation.
            fields = set(TopologyPlan.model_fields)
            if set(arguments) <= fields and "query" in arguments:
                arguments = {"request": arguments}
                input = {**input, "args": arguments} if is_call else arguments
                if self._logging.enabled:
                    logger.info(
                        "TOOL_INPUT_NORMALIZED request_id=%s tool=%s reason=missing_request_wrapper",
                        current_request_id(),
                        self.name,
                    )
        try:
            return await super().ainvoke(input, config, **kwargs)
        except ValidationError as exc:
            # Do not expose values from Pydantic's input/error context in logs.
            errors = [
                {"path": list(error["loc"]), "type": error["type"]}
                for error in exc.errors(include_input=False, include_context=False)
            ]
            result = {
                "error": "invalid_tool_arguments",
                "validation_errors": errors,
                "query_complete": False,
                "delivery_complete": True,
                "rows": [],
            }
            payload = await execute_tool(
                self.name,
                arguments if isinstance(arguments, dict) else {"input": arguments},
                lambda: result,
                self._logging,
                self._encoding,
                cache_enabled=False,
            )
            if is_call:
                return ToolMessage(
                    content=payload,
                    tool_call_id=input["id"],
                    name=self.name,
                    status="error",
                )
            return payload


def graph_scope() -> str:
    """Bind results to the current request, including concurrent request isolation."""
    return f"{current_request_id()}:{id(current_tool_state())}"


def register_topology2_tools(
    repository: Topology2Repository,
    *,
    limits: Topology2QuerySettings,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
    service: GraphQueryService | None = None,
) -> list:
    """Create one LLM-visible tool, with cursors isolated to the active turn."""
    service = service or GraphQueryService(repository, limits)

    class DeliveryPlan(TopologyPlan):
        """Publish the configured preview bound while normalizing larger preferences."""

        page_size: int | None = Field(
            default=None,
            ge=1,
            le=limits.page_size,
            description="Model preview rows; omit for configured default. Full query results are retained.",
        )

        @field_validator("page_size", mode="before")
        @classmethod
        def cap_preview(cls, value):
            """Oversized positive previews do not require repeating a valid query."""
            return (
                min(value, limits.page_size)
                if type(value) is int and value > 0
                else value
            )

    arguments_schema = create_model(
        "Topology2ToolArguments",
        __config__=ConfigDict(extra="forbid"),
        request=(
            DeliveryPlan,
            Field(
                description="The complete plan. Always wrap all operation fields inside request."
            ),
        ),
    )

    async def query_topology(request: TopologyPlan) -> str:
        """Execute one direct object query against the published graph generation."""
        request = request.model_dump(exclude_none=True, exclude_unset=True)
        if request.get("operation", "query") == "query" and str(request.get("query", "")).lstrip().startswith("GET "):
            return '{"error":"Use read-only Cypher MATCH, CALL and RETURN; GET is an internal transport protocol."}'
        scope = graph_scope()

        async def operation() -> dict:
            """Apply existing source switches before reading resident or Live evidence."""
            return await service.query(
                request,
                scope=scope,
                static_enabled=collector_source_enabled("cache"),
                live_enabled=collector_source_enabled("checkmk"),
            )

        return await execute_tool(
            "query_topology",
            {"request": request},
            operation,
            tool_logging,
            tool_result_encoding,
            cache_enabled=False,
        )

    query_tool = ObservedTopology2Tool.from_function(
        coroutine=query_topology,
        name="query_topology",
        description=service.schema.description(page_size=limits.page_size),
        args_schema=arguments_schema,
    )
    query_tool._logging, query_tool._encoding = tool_logging, tool_result_encoding

    async def query_monitoring_problems(severity: Literal["all", "critical"] = "all",
                                        actionable: bool = False, host: str | None = None) -> str:
        """Read only non-OK monitoring rows using two filtered Livestatus requests."""
        from nerdush.topology2.problems import read_monitoring_problems

        async def operation():
            """Use the existing source switch, result bounds and request ownership."""
            result = await read_monitoring_problems(repository, severity=severity,
                actionable=actionable, host=host, live_enabled=collector_source_enabled("checkmk"))
            from nerdush.observations.adapters import normalize_result
            result = normalize_result(result, service.observation_policy)
            return result if result.get("error") else service.retain_report(result, scope=graph_scope())

        return await execute_tool("query_monitoring_problems",
            {"severity": severity, "actionable": actionable, "host": host}, operation,
            tool_logging, tool_result_encoding, cache_enabled=False)

    problems_tool = StructuredTool.from_function(coroutine=query_monitoring_problems,
        name="query_monitoring_problems", description=(
            "Check current monitoring problems without loading the whole fleet. "
            "Defaults return all services and hosts with state != OK/UP, including WARN and UNKNOWN, "
            "acknowledged, SOFT and downtime problems. severity=critical selects CRIT services and host outages; "
            "actionable=true selects HARD, unacknowledged, outside downtime. Optional host is resolved by runtime. "
            "Returns verified counts, missing sources, a result_ref and bounded preview; renderer accesses all retained rows. "
            "A successful empty result means no matching problems, not proof that all infrastructure is healthy. "
            "Use this tool for check problems/current incidents; do not hydrate the whole fleet or requery to paginate."))
    return [query_tool, problems_tool]

