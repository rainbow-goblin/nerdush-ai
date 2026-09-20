"""Portable lifecycle envelopes. Graph SDK types never cross these boundaries."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator

from .base import Digest, FrozenValue, Identifier, NonNegative, Positive, Timestamp, unique
from .execution import ExecutionResult
from .identity import ArtifactRef, Problem, Scope
from .input import TurnInput
from .intent import IntentResolution
from .memory import MemorySnapshot
from .outcome import AnswerDraft, ValidatedOutcome, ValidationResult
from .persistence import ApprovalGrant, PersistedTurn
from .planning import CompiledTurnPlan, PlanningAuthority
from .understanding import ExplicitUnderstanding, UnderstandingResult

Phase = Literal["intake", "understand_turn", "compile_plan", "execute_plan",
                "compose_answer", "validate_outcome", "persist_turn"]


class LifecyclePolicy(FrozenValue):
    schema_id: Literal["nerdush.lifecycle-policy/v1"] = "nerdush.lifecycle-policy/v1"
    revision: Identifier
    max_investigation_rounds: Positive
    io_timeout_seconds: Positive


class TurnRequest(FrozenValue):
    """Authenticated transport input; authority and directives are NOT model output."""

    schema_id: Literal["nerdush.turn-request/v1"] = "nerdush.turn-request/v1"
    input: TurnInput
    authority: PlanningAuthority
    explicit: ExplicitUnderstanding = ExplicitUnderstanding()
    prior_intent: IntentResolution | None = None

    @model_validator(mode="after")
    def bound_authority(self) -> Self:
        if (self.authority.scope, self.authority.actor_id, self.authority.catalog_digest) != (
            self.input.scope, self.input.actor_id, self.input.catalog_digest
        ):
            raise ValueError("intake authority binding mismatch")
        return self


class RunIdentity(FrozenValue):
    """Supplied by authenticated transport when inspecting/resuming a turn."""

    scope: Scope
    request_key: Identifier
    actor_id: Identifier


class ModelCallCounts(FrozenValue):
    """Model calls only. Internal collector fan-out is deliberately not counted."""

    calls: NonNegative = 0
    tool_calls: NonNegative = 0


class ExecutionRoundRequest(FrozenValue):
    schema_id: Literal["nerdush.execution-round-request/v1"] = "nerdush.execution-round-request/v1"
    plan: CompiledTurnPlan
    memory: MemorySnapshot
    round_index: NonNegative
    operation_key: Identifier
    deadline_at: Timestamp
    model_remaining: ModelCallCounts
    previous: ExecutionResult | None = None
    additional_step_ids: tuple[Identifier, ...] = ()
    approval: ApprovalGrant | None = None

    @model_validator(mode="after")
    def coherent_round(self) -> Self:
        unique(self.additional_step_ids, "additional acquisition steps")
        if self.round_index == 0:
            if self.previous is not None or self.additional_step_ids:
                raise ValueError("initial execution has no prior round")
        elif self.previous is None or not self.additional_step_ids:
            raise ValueError("additional execution requires prior result and authorized steps")
        return self


class ExecutionRoundResult(FrozenValue):
    schema_id: Literal["nerdush.execution-round-result/v1"] = "nerdush.execution-round-result/v1"
    request_digest: Digest
    result: ExecutionResult
    used: ModelCallCounts = ModelCallCounts()
    additional_step_ids: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def unique_steps(self) -> Self:
        unique(self.additional_step_ids, "proposed acquisition steps")
        return self


class CompositionRequest(FrozenValue):
    schema_id: Literal["nerdush.composition-request/v1"] = "nerdush.composition-request/v1"
    input: TurnInput
    plan: CompiledTurnPlan
    execution: ExecutionResult
    attempt: NonNegative
    operation_key: Identifier
    model_remaining: ModelCallCounts
    previous_draft: AnswerDraft | None = None
    feedback: ValidationResult | None = None

    @model_validator(mode="after")
    def feedback_is_explicit(self) -> Self:
        if self.attempt == 0:
            if self.previous_draft is not None or self.feedback is not None:
                raise ValueError("first composition has no repair feedback")
        elif self.previous_draft is None or self.feedback is None or self.feedback.status != "repair_required":
            raise ValueError("repair requires the rejected draft and validation feedback")
        return self


class CompositionResult(FrozenValue):
    schema_id: Literal["nerdush.composition-result/v1"] = "nerdush.composition-result/v1"
    request_digest: Digest
    draft: AnswerDraft
    used: ModelCallCounts = ModelCallCounts()


class ApprovalRequest(FrozenValue):
    schema_id: Literal["nerdush.approval-request/v1"] = "nerdush.approval-request/v1"
    challenge_id: Digest
    request_digest: Digest
    turn_id: Identifier
    scope: Scope
    actor_id: Identifier
    plan_digest: Digest
    authority_valid_until: Timestamp


class TurnResume(FrozenValue):
    schema_id: Literal["nerdush.turn-resume/v1"] = "nerdush.turn-resume/v1"
    request_digest: Digest
    challenge_id: Digest
    grant: ApprovalGrant


class PhaseEvent(FrozenValue):
    sequence: NonNegative
    phase: Phase
    outcome: Literal["completed", "more_evidence", "repair_required", "approval_required",
                     "rejected", "failed", "cancelled"]
    input_digest: Digest
    output_digest: Digest | None = None
    problem_code: Identifier | None = None


class TurnState(FrozenValue):
    """Canonical checkpoint content, encoded as plain JSON by the graph owner."""

    schema_id: Literal["nerdush.turn-state/v2"] = "nerdush.turn-state/v2"
    request: TurnRequest
    lifecycle_policy_digest: Digest
    planning_policy_digest: Digest
    status: Literal["running", "waiting_approval", "completed", "rejected", "failed", "cancelled"] = "running"
    memory: MemorySnapshot | None = None
    understanding: UnderstandingResult | None = None
    plan: CompiledTurnPlan | None = None
    execution: ExecutionResult | None = None
    draft: AnswerDraft | None = None
    validation: ValidationResult | None = None
    validation_audit: ArtifactRef | None = None
    outcome: ValidatedOutcome | None = None
    receipt: PersistedTurn | None = None
    approval_request: ApprovalRequest | None = None
    approval: ApprovalGrant | None = None
    execution_rounds: NonNegative = 0
    additional_step_ids: tuple[Identifier, ...] = ()
    repair_attempt: NonNegative = 0
    model_used: ModelCallCounts = ModelCallCounts()
    deadline_at: Timestamp | None = None
    trace: tuple[PhaseEvent, ...] = ()
    problem: Problem | None = None

    @model_validator(mode="after")
    def phase_order(self) -> Self:
        if tuple(e.sequence for e in self.trace) != tuple(range(len(self.trace))):
            raise ValueError("phase trace must be contiguous")
        for child, parent in ((self.understanding, self.memory), (self.plan, self.understanding),
                              (self.execution, self.plan), (self.draft, self.execution),
                              (self.validation, self.draft), (self.outcome, self.validation),
                              (self.receipt, self.outcome), (self.approval_request, self.plan)):
            if child is not None and parent is None:
                raise ValueError("phase output has no predecessor")
        if self.status == "completed" and self.receipt is None:
            raise ValueError("completed lifecycle requires a checked persistence receipt")
        if self.validation_audit is not None and (self.validation is None or self.validation_audit.scope != self.request.input.scope):
            raise ValueError("validation audit requires a scoped verdict")
        if self.status == "waiting_approval" and self.approval_request is None:
            raise ValueError("paused lifecycle requires an explicit approval request")
        if self.status in {"failed", "rejected", "cancelled"} and self.problem is None:
            raise ValueError("terminal failure requires a reason")
        return self
