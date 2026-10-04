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
from nerdush.topology2.sql import SqlPlan

from .evidence_parts import read_parts
from .tool_execution import execute_tool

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
            fields = set().union(
                *(
                    model.model_fields
                    for model in (
                        SqlPlan,
                        SchemaRequest,
                        ContinueRequest,
                        EvidenceRequest,
                    )
                )
            )
            if set(arguments) <= fields and (
                "sql" in arguments
                or arguments.get("operation") in {"schema", "continue", "read_result"}
            ):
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


class SchemaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["schema"]
    kinds: list[str] | None = None


class ContinueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["continue"]
    cursor: str


class EvidenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["read_result"]
    evidence_refs: str
    start_part: int = Field(default=1, ge=1)
    max_parts: int = Field(default=4, ge=1)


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

    class DeliveryPlan(SqlPlan):
        """Publish the configured preview bound while normalizing larger preferences."""

        page_size: int | None = Field(
            default=None,
            ge=1,
            le=limits.page_size,
            description="Model preview rows; omit for configured default. Full SQL results are retained.",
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
            DeliveryPlan | SchemaRequest | ContinueRequest | EvidenceRequest,
            Field(
                description="The complete plan. Always wrap all operation fields inside request."
            ),
        ),
    )

    async def query_topology2(
        request: SqlPlan | SchemaRequest | ContinueRequest | EvidenceRequest,
    ) -> str:
        """Read schema, execute a graph query or continue its materialized result."""
        request = request.model_dump(exclude_none=True, exclude_unset=True)
        scope = graph_scope()

        async def operation() -> dict:
            """Apply existing source switches before reading resident or Live evidence."""
            if request.get("operation") == "read_result":
                if set(request) - {
                    "operation",
                    "evidence_refs",
                    "start_part",
                    "max_parts",
                }:
                    return {"error": "invalid_read_result_fields"}
                return await read_parts(
                    str(request.get("evidence_refs", "")),
                    request.get("max_parts", 4),
                    request.get("start_part", 1),
                    allowed_tools={"query_topology2"},
                )
            return await service.query(
                request,
                scope=scope,
                static_enabled=collector_source_enabled("cache"),
                live_enabled=collector_source_enabled("checkmk"),
            )

        return await execute_tool(
            "query_topology2",
            {"request": request},
            operation,
            tool_logging,
            tool_result_encoding,
            cache_enabled=False,
        )

    query_tool = ObservedTopology2Tool.from_function(
        coroutine=query_topology2,
        name="query_topology2",
        description=service.schema.description(page_size=limits.page_size),
        args_schema=arguments_schema,
    )
    query_tool._logging, query_tool._encoding = tool_logging, tool_result_encoding
    return [query_tool]
