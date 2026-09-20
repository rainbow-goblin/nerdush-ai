"""Explicit model, knowledge and output policy, independent of provider SDKs."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import FrozenValue, Identifier, NonNegative, Positive, unique

Engine = Literal["conversation", "action", "evidence_query", "investigation",
                 "consultation", "provenance", "clarification"]
ConsultationLevel = Literal["E2", "E3", "E4"]


class ModelPolicy(FrozenValue):
    mode: Literal["forbidden", "plain", "tools"]
    profile_class: Identifier | None = None
    allowed_tools: tuple[Identifier, ...] = ()
    max_calls: NonNegative = 0
    max_tool_calls: NonNegative = 0
    max_output_tokens: NonNegative = 0
    consultation_level: ConsultationLevel | None = None

    @model_validator(mode="after")
    def valid_permissions(self) -> Self:
        unique(self.allowed_tools, "model tools")
        if self.mode == "forbidden":
            if (self.profile_class is not None or self.allowed_tools or self.max_calls
                    or self.max_tool_calls or self.max_output_tokens
                    or self.consultation_level is not None):
                raise ValueError("forbidden model policy cannot grant model authority")
        else:
            if self.profile_class is None or not self.max_calls or not self.max_output_tokens:
                raise ValueError("enabled model requires profile and explicit call/output budgets")
            if self.mode == "plain" and (self.allowed_tools or self.max_tool_calls):
                raise ValueError("plain model has no tool authority")
            if self.mode == "tools" and (not self.allowed_tools or not self.max_tool_calls):
                raise ValueError("tool-enabled model requires explicit tools and budget")
        return self


class KnowledgePolicy(FrozenValue):
    mode: Literal["disabled", "optional", "required"] = "disabled"
    sources: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def valid_sources(self) -> Self:
        unique(self.sources, "knowledge sources")
        if (self.mode == "disabled") != (not self.sources):
            raise ValueError("enabled retrieval requires sources; disabled retrieval has none")
        return self


class OutputPolicy(FrozenValue):
    shape: Literal["text", "table", "report", "structured"] = "text"
    language: Identifier
    columns: tuple[Identifier, ...] = ()
    include_all_rows: bool = True
    schema_ref: Identifier | None = None

    @model_validator(mode="after")
    def valid_shape(self) -> Self:
        unique(self.columns, "output columns")
        if self.shape == "table" and not self.columns:
            raise ValueError("table output requires named columns")
        if self.shape != "table" and self.columns:
            raise ValueError("columns belong to table output")
        if (self.shape == "structured") != (self.schema_ref is not None):
            raise ValueError("structured output requires an explicit schema")
        return self


class ExecutionLimits(FrozenValue):
    deadline_ms: Positive
    max_concurrency: Positive
    max_repair_attempts: NonNegative

    # Deliberately no model-token or model-tool-call cap on raw internal fan-out.
