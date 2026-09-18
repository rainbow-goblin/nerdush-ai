"""Plan-bound engine seams. Raw acquisition is independent of model budgets."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator

from .base import Digest, FrozenValue, Identifier, JsonObject, unique
from .context import KnowledgeBundle, StyleExample
from .evidence import EvidenceObservation
from .execution import StepOutcome, ToolInvocation, ToolResult
from .identity import ArtifactRef, Problem, Scope
from .lifecycle import ExecutionRoundRequest


class EnginePolicy(FrozenValue):
    schema_id: Literal["nerdush.engine-policy/v1"] = "nerdush.engine-policy/v1"
    revision: Identifier
    refresh_transient_failures: bool
    refresh_expired_evidence: bool


class AcquisitionRequest(FrozenValue):
    schema_id: Literal["nerdush.acquisition-request/v1"] = "nerdush.acquisition-request/v1"
    execution: ExecutionRoundRequest
    step_ids: tuple[Identifier, ...] = ()
    retrieval_ids: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def planned_work(self) -> Self:
        unique(self.step_ids, "acquisition steps")
        unique(self.retrieval_ids, "acquisition retrievals")
        if not self.step_ids and not self.retrieval_ids:
            raise ValueError("empty acquisition")
        plan = self.execution.plan
        tools = {s.step_id for s in plan.steps if s.operation == "tool"}
        if not set(self.step_ids) <= tools:
            raise ValueError("acquisition cannot execute actions or unplanned steps")
        if not set(self.retrieval_ids) <= {r.request_id for r in plan.retrievals}:
            raise ValueError("unplanned retrieval")
        if self.execution.round_index and (self.retrieval_ids or
                not set(self.step_ids) <= set(self.execution.additional_step_ids)):
            raise ValueError("continuation exceeds its authorized work")
        return self


class RetrievedStyle(FrozenValue):
    source_id: Identifier
    example: StyleExample


class AcquisitionResult(FrozenValue):
    schema_id: Literal["nerdush.acquisition-result/v1"] = "nerdush.acquisition-result/v1"
    request_digest: Digest
    steps: tuple[StepOutcome, ...] = ()
    observations: tuple[EvidenceObservation, ...] = ()
    knowledge: KnowledgeBundle | None = None
    style: tuple[RetrievedStyle, ...] = ()

    @model_validator(mode="after")
    def unique_results(self) -> Self:
        unique(tuple(s.step_id for s in self.steps), "acquisition results")
        unique(tuple(o.requirement_id for o in self.observations), "acquisition observations")
        unique(tuple(s.example.reference for s in self.style), "style references")
        return self


class ArtifactWrite(FrozenValue):
    schema_id: Literal["nerdush.artifact-write/v1"] = "nerdush.artifact-write/v1"
    scope: Scope
    operation_key: Identifier
    data_type: Identifier
    payload: JsonObject


class ActionRunRequest(FrozenValue):
    schema_id: Literal["nerdush.action-run-request/v1"] = "nerdush.action-run-request/v1"
    execution: ExecutionRoundRequest
    step_id: Identifier

    @model_validator(mode="after")
    def action_only(self) -> Self:
        if self.execution.round_index or self.execution.plan.engine != "action":
            raise ValueError("actions run only in the initial action execution")
        if not any(s.step_id == self.step_id and s.operation == "action"
                   for s in self.execution.plan.steps):
            raise ValueError("action not in the compiled plan")
        return self


class ActionToolRequest(FrozenValue):
    schema_id: Literal["nerdush.action-tool-request/v1"] = "nerdush.action-tool-request/v1"
    action: ActionRunRequest
    path: tuple[Identifier, ...]
    invocation: ToolInvocation
    target_ids: tuple[Identifier, ...]
    requirement_ids: tuple[Identifier, ...]

    @model_validator(mode="after")
    def bound_scope(self) -> Self:
        if not self.path:
            raise ValueError("action tool needs a stable DSL path")
        unique(self.target_ids, "action tool targets")
        unique(self.requirement_ids, "action tool obligations")
        plan = self.action.execution.plan
        root = next(s for s in plan.steps if s.step_id == self.action.step_id)
        if not set(self.target_ids) <= set(root.target_ids):
            raise ValueError("action tool widened target scope")
        if not set(self.requirement_ids) <= set(root.requirement_ids):
            raise ValueError("action tool widened evidence scope")
        if any(r.requirement_id in self.requirement_ids and r.key.target_id not in self.target_ids
               for r in plan.evidence):
            raise ValueError("action tool obligation target mismatch")
        call = self.invocation
        if (call.turn_id, call.scope, call.plan_digest, call.origin) != (
                plan.turn_id, plan.scope, plan.fingerprint(), "internal"):
            raise ValueError("action tool invocation mismatch")
        return self


class ActionToolResult(FrozenValue):
    schema_id: Literal["nerdush.action-tool-result/v1"] = "nerdush.action-tool-result/v1"
    request_digest: Digest
    envelope: ToolResult
    value: JsonObject | None = None
    output_ref: ArtifactRef | None = None
    observations: tuple[EvidenceObservation, ...] = ()

    @model_validator(mode="after")
    def retained_value(self) -> Self:
        unique(tuple(o.requirement_id for o in self.observations), "tool observations")
        if (self.value is None) != (self.output_ref is None):
            raise ValueError("action values require retained raw references")
        if self.envelope.status == "ok" and self.value is None:
            raise ValueError("successful action tool requires a typed retained value")
        if self.output_ref is not None:
            if (self.output_ref not in self.envelope.raw_refs or
                    self.output_ref.content_digest != self.value.fingerprint() or
                    self.output_ref.schema_ref != self.value.schema_ref):
                raise ValueError("action value does not match retained raw payload")
        if any(o.raw is not None and o.raw not in self.envelope.raw_refs for o in self.observations):
            raise ValueError("tool evidence lacks retained provenance")
        return self


class ActionStepRecord(FrozenValue):
    path: tuple[Identifier, ...]
    kind: Literal["tool", "collector", "function", "reducer", "renderer", "action"]
    binding_id: Identifier
    input_digest: Digest
    status: Literal["completed", "partial", "failed", "blocked"]
    output_ref: ArtifactRef | None = None
    raw_refs: tuple[ArtifactRef, ...] = ()
    problem: Problem | None = None

    @model_validator(mode="after")
    def truthful(self) -> Self:
        if not self.path or (self.status == "completed" and self.output_ref is None):
            raise ValueError("action record needs path and completed output")
        if self.status != "completed" and self.problem is None:
            raise ValueError("incomplete action record needs a reason")
        return self


class ActionReceipt(FrozenValue):
    schema_id: Literal["nerdush.action-receipt/v1"] = "nerdush.action-receipt/v1"
    turn_id: Identifier
    scope: Scope
    plan_digest: Digest
    step_id: Identifier
    action_id: Identifier
    status: Literal["completed", "partial", "failed"]
    output_ref: ArtifactRef | None = None
    records: tuple[ActionStepRecord, ...]

    @model_validator(mode="after")
    def coherent(self) -> Self:
        unique(tuple(s.path for s in self.records), "DSL record paths")
        refs = tuple(r for s in self.records for r in (*s.raw_refs,
                       *((s.output_ref,) if s.output_ref is not None else ())))
        if self.output_ref is not None:
            refs += (self.output_ref,)
        if any(r.scope != self.scope for r in refs):
            raise ValueError("cross-scope action receipt")
        if self.status == "completed" and (self.output_ref is None or
                not self.records or any(s.status != "completed" for s in self.records)):
            raise ValueError("completed action has incomplete work")
        return self


class ActionRunResult(FrozenValue):
    schema_id: Literal["nerdush.action-run-result/v1"] = "nerdush.action-run-result/v1"
    request_digest: Digest
    step: StepOutcome
    observations: tuple[EvidenceObservation, ...] = ()
    receipt: ActionReceipt
    receipt_ref: ArtifactRef

    @model_validator(mode="after")
    def bound_receipt(self) -> Self:
        unique(tuple(o.requirement_id for o in self.observations), "action observations")
        payload = JsonObject.from_value(self.receipt.schema_id, self.receipt.model_dump(mode="json"))
        if (self.receipt_ref not in self.step.raw_refs or self.step.step_id != self.receipt.step_id
                or self.step.status != self.receipt.status
                or self.receipt_ref.schema_ref != payload.schema_ref
                or self.receipt_ref.content_digest != payload.fingerprint()
                or self.receipt_ref.scope != self.receipt.scope):
            raise ValueError("action receipt reference mismatch")
        return self
