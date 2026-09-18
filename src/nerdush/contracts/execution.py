"""Typed execution outcomes and tool envelopes; raw payloads remain referenced."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import Digest, FrozenValue, Identifier, JsonObject, unique
from .context import ContextBundle
from .identity import ArtifactRef, Problem, Scope


class StepOutcome(FrozenValue):
    step_id: Identifier
    status: Literal["completed", "partial", "failed", "skipped", "blocked"]
    raw_refs: tuple[ArtifactRef, ...] = ()
    problem: Problem | None = None

    @model_validator(mode="after")
    def explicit_failure(self) -> Self:
        if self.status != "completed" and self.problem is None:
            raise ValueError("incomplete step requires a reason")
        return self


class ExecutionResult(FrozenValue):
    schema_id: Literal["nerdush.execution-result/v1"] = "nerdush.execution-result/v1"
    turn_id: Identifier
    scope: Scope
    plan_id: Identifier
    plan_digest: Digest
    status: Literal["completed", "partial", "failed", "clarification", "cancelled"]
    steps: tuple[StepOutcome, ...] = ()
    context: ContextBundle
    problems: tuple[Problem, ...] = ()

    @model_validator(mode="after")
    def valid_result(self) -> Self:
        unique(tuple(s.step_id for s in self.steps), "step outcomes")
        if self.context.scope != self.scope or self.context.turn_id != self.turn_id:
            raise ValueError("execution context belongs to another turn/scope")
        if any(ref.scope != self.scope for step in self.steps for ref in step.raw_refs):
            raise ValueError("cross-scope execution payload")
        if self.status == "completed" and not self.context.live.complete:
            raise ValueError("completed result cannot omit mandatory evidence")
        if self.status in {"partial", "failed", "cancelled", "clarification"} and not self.problems:
            raise ValueError("incomplete execution requires a reason")
        return self


class ToolInvocation(FrozenValue):
    schema_id: Literal["nerdush.tool-invocation/v1"] = "nerdush.tool-invocation/v1"
    invocation_id: Identifier
    turn_id: Identifier
    scope: Scope
    plan_digest: Digest
    tool_id: Identifier
    origin: Literal["internal", "model"]
    arguments: JsonObject
    approval_id: Identifier | None = None


class ToolResult(FrozenValue):
    schema_id: Literal["nerdush.tool-result/v1"] = "nerdush.tool-result/v1"
    invocation_id: Identifier
    turn_id: Identifier
    scope: Scope
    status: Literal["ok", "partial", "error", "unavailable"]
    raw_refs: tuple[ArtifactRef, ...] = ()
    projection_refs: tuple[ArtifactRef, ...] = ()
    problem: Problem | None = None

    @model_validator(mode="after")
    def valid_envelope(self) -> Self:
        if self.status != "ok" and self.problem is None:
            raise ValueError("non-ok tool result needs a reason")
        if self.projection_refs and not self.raw_refs:
            raise ValueError("model projections require retained raw provenance")
        refs = self.raw_refs + self.projection_refs
        unique(tuple(r.artifact_id for r in refs), "tool payload references")
        if any(r.scope != self.scope for r in refs):
            raise ValueError("tool payload scope mismatch")
        return self
