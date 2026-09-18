"""Common answer/model/validation values; collection limits do not belong here."""

from __future__ import annotations

from typing import Literal, Protocol, Self
from pydantic import model_validator

from .base import Digest, FrozenValue, Identifier, JsonObject, NonNegative, Positive, Text, unique
from .identity import ArtifactRef, Problem, Scope
from .lifecycle import CompositionRequest, ModelCallCounts
from .input import TurnInput
from .execution import ExecutionResult
from .planning import CompiledTurnPlan
from .models import ModelOutput, ModelUsage
from .outcome import AnswerDraft, ValidationResult
from .policy import ConsultationLevel
from .prompting import PromptAssembly


class ModelCandidate(FrozenValue):
    candidate_id: Identifier
    provider_id: Identifier
    model_id: Identifier
    context_tokens: Positive
    input_tokens: Positive
    output_tokens: Positive
    timeout_ms: Positive
    attempts: Positive = 1

    @model_validator(mode="after")
    def fits(self) -> Self:
        if self.input_tokens + self.output_tokens > self.context_tokens:
            raise ValueError("candidate budgets exceed context")
        return self


class ModelProfile(FrozenValue):
    profile_class: Identifier
    consultation_level: ConsultationLevel | None = None
    candidates: tuple[ModelCandidate, ...]

    @model_validator(mode="after")
    def configured(self) -> Self:
        if not self.candidates:
            raise ValueError("profile needs explicit candidates")
        unique(tuple(c.candidate_id for c in self.candidates), "candidates")
        return self


class TextOutputBinding(FrozenValue):
    schema_ref: Identifier
    language: Identifier
    text_pointer: Text


class TableColumn(FrozenValue):
    name: Identifier
    pointer: str


class TableOutputBinding(FrozenValue):
    schema_ref: Identifier
    rows_pointer: str
    columns: tuple[TableColumn, ...]

    @model_validator(mode="after")
    def named_columns(self) -> Self:
        if not self.columns:
            raise ValueError("table output needs columns")
        unique(tuple(c.name for c in self.columns), "table columns")
        return self


class AnswerLocale(FrozenValue):
    language: Identifier
    failure: Text
    clarification: Text
    denied: Text
    partial: Text
    sources: Text
    gaps: Text
    provenance: Text


class CompositionPolicy(FrozenValue):
    schema_id: Literal["nerdush.composition-policy/v1"] = "nerdush.composition-policy/v1"
    revision: Identifier
    system_version: Identifier
    system_text: Text
    profiles: tuple[ModelProfile, ...] = ()
    locales: tuple[AnswerLocale, ...]
    text_outputs: tuple[TextOutputBinding, ...] = ()
    table_outputs: tuple[TableOutputBinding, ...] = ()
    forbidden_markers: tuple[Text, ...] = ()
    sqlite_busy_timeout_ms: Positive

    @model_validator(mode="after")
    def distinct(self) -> Self:
        unique(tuple((p.profile_class, p.consultation_level) for p in self.profiles), "profiles")
        unique(tuple(l.language for l in self.locales), "locales")
        unique(tuple((b.schema_ref, b.language) for b in self.text_outputs), "text output bindings")
        unique(tuple((b.schema_ref, tuple(c.name for c in b.columns)) for b in self.table_outputs), "table output bindings")
        if not self.locales:
            raise ValueError("explicit answer locales required")
        return self


class MaterialItem(FrozenValue):
    reference: ArtifactRef
    kind: Literal["live_evidence", "knowledge", "memory", "style", "action"]
    roots: tuple[ArtifactRef, ...]
    payload: JsonObject

    @model_validator(mode="after")
    def retained(self) -> Self:
        if (self.reference.content_digest != self.payload.fingerprint()
                or self.reference.schema_ref != self.payload.schema_ref
                or not self.roots or any(r.scope != self.reference.scope for r in self.roots)):
            raise ValueError("material does not match scoped retained payload")
        return self


class AnswerMaterial(FrozenValue):
    schema_id: Literal["nerdush.answer-material/v1"] = "nerdush.answer-material/v1"
    scope: Scope
    execution_digest: Digest
    items: tuple[MaterialItem, ...] = ()

    @model_validator(mode="after")
    def own_material(self) -> Self:
        unique(tuple((i.reference.artifact_id, i.kind) for i in self.items), "material entries")
        if any(i.reference.scope != self.scope for i in self.items):
            raise ValueError("material scope mismatch")
        return self


class SourceSelection(FrozenValue):
    artifact_id: Identifier
    pointer: str = ""


class AnswerTable(FrozenValue):
    sources: tuple[SourceSelection, ...]
    columns: tuple[TableColumn, ...]

    @model_validator(mode="after")
    def distinct_sources(self) -> Self:
        if not self.sources or not self.columns:
            raise ValueError("table needs sources and columns")
        unique(tuple(s.artifact_id for s in self.sources), "table sources")
        unique(tuple(c.name for c in self.columns), "table columns")
        return self


class AnswerDocument(FrozenValue):
    """No free-form model table rows: all rows come from a retained typed array."""
    schema_id: Literal["nerdush.answer-document/v1"] = "nerdush.answer-document/v1"
    outcome: Literal["complete", "partial", "clarification", "failure"]
    language: Identifier
    prose: str = ""
    citations: tuple[Identifier, ...] = ()
    covered_ids: tuple[Identifier, ...] = ()
    gap_ids: tuple[Identifier, ...] = ()
    table: AnswerTable | None = None
    structured: SourceSelection | None = None

    @model_validator(mode="after")
    def unambiguous(self) -> Self:
        for values in (self.citations, self.covered_ids, self.gap_ids):
            unique(values, "answer bindings")
        if set(self.covered_ids) & set(self.gap_ids) or (self.table and self.structured):
            raise ValueError("contradictory answer shape/coverage")
        return self


class SemanticReview(FrozenValue):
    schema_id: Literal["nerdush.semantic-review/v1"] = "nerdush.semantic-review/v1"
    draft_digest: Digest
    accepted: bool
    problems: tuple[Problem, ...] = ()

    @model_validator(mode="after")
    def verdict(self) -> Self:
        if self.accepted == bool(self.problems):
            raise ValueError("review verdict needs consistent problems")
        return self


class ModelTask(FrozenValue):
    schema_id: Literal["nerdush.model-task/v1"] = "nerdush.model-task/v1"
    scope: Scope
    turn_id: Identifier
    plan_digest: Digest
    operation_key: Identifier
    profile_class: Identifier
    consultation_level: ConsultationLevel | None
    purpose: Literal["compose", "review"]
    input_digest: Digest
    remaining_calls: NonNegative


class ModelAttempt(FrozenValue):
    candidate_id: Identifier
    prompt_digest: Digest
    status: Literal["completed", "failed", "unknown"]
    usage: ModelUsage = ModelUsage()
    problem: Problem | None = None


class ModelRun(FrozenValue):
    schema_id: Literal["nerdush.model-run/v1"] = "nerdush.model-run/v1"
    task_digest: Digest
    attempts: tuple[ModelAttempt, ...] = ()
    output: ModelOutput | None = None
    problem: Problem | None = None

    @model_validator(mode="after")
    def final(self) -> Self:
        if (self.output is None) == (self.problem is None):
            raise ValueError("model run requires exactly output or failure")
        if self.output is not None and (not self.attempts or self.attempts[-1].status != "completed"):
            raise ValueError("model output requires a completed attempt")
        return self

    @property
    def used(self) -> ModelCallCounts:
        return ModelCallCounts(calls=len(self.attempts))


class CompositionReceipt(FrozenValue):
    schema_id: Literal["nerdush.composition-receipt/v1"] = "nerdush.composition-receipt/v1"
    request: CompositionRequest
    policy_digest: Digest
    material: ArtifactRef
    document: AnswerDocument
    kind: Literal["action", "provenance", "clarification", "failure", "model"]
    draft_body_digest: Digest
    model_run: ModelRun | None = None


class OutcomeValidationRequest(FrozenValue):
    schema_id: Literal["nerdush.outcome-validation-request/v1"] = "nerdush.outcome-validation-request/v1"
    input: TurnInput
    plan: CompiledTurnPlan
    execution: ExecutionResult
    draft: AnswerDraft
    attempt: NonNegative
    model_remaining: ModelCallCounts
    operation_key: Identifier


class OutcomeValidationResponse(FrozenValue):
    schema_id: Literal["nerdush.outcome-validation-response/v1"] = "nerdush.outcome-validation-response/v1"
    request_digest: Digest
    verdict: ValidationResult
    used: ModelCallCounts = ModelCallCounts()
    audit: ArtifactRef | None = None


class AnswerProviderPort(Protocol):
    """Counter covers actual provider wire + response schema, or a proven upper bound.

    The adapter must honor timeout/cancellation, disable hidden retries, expose
    actual usage when available, and send no infrastructure tools for this ABI.
    Provider SDK integrations are injected, never imported by graph code.
    """
    def count_input(self, prompt: PromptAssembly, response_schema: JsonObject) -> int: ...
    async def complete(self, prompt: PromptAssembly, response_schema: JsonObject,
                       operation_key: str) -> ModelOutput: ...
