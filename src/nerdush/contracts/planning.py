"""Versioned planning inputs and authoritative V2 plans; no runtime execution."""

from __future__ import annotations

from typing import Literal, Protocol, Self

from pydantic import model_validator

from .base import Digest, FrozenValue, Identifier, JsonObject, NonNegative, Timestamp, unique
from .evidence import EvidenceRequirement
from .identity import Problem, Scope, TargetRef
from .intent import ActionRequest
from .plan import TurnPlan
from .policy import ConsultationLevel, Engine, ExecutionLimits, KnowledgePolicy, ModelPolicy
from .runtime_catalog import RuntimeCatalogManifest


class ArgumentBinding(FrozenValue):
    """Field annotation x-nerdush-bind; never an expression or inferred field name."""

    source: Literal["target_id", "canonical_name", "entity_type", "selector", "window",
                    "window_start", "window_end", "language", "objective", "scope"]
    omit_if_missing: bool = False


class EnginePlanningPolicy(FrozenValue):
    engine: Engine
    model: ModelPolicy
    knowledge: KnowledgePolicy
    limits: ExecutionLimits
    allow_partial: bool
    baseline: Literal["none", "per_target"]

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if self.engine == "consultation":
            if self.model.consultation_level is None or self.baseline != "per_target":
                raise ValueError("consultation needs an explicit level and per-target evidence policy")
        elif self.model.consultation_level is not None:
            raise ValueError("consultation level belongs to a consultation policy")
        if self.engine in {"conversation", "clarification", "provenance"}:
            if self.model.mode == "tools" or self.baseline != "none":
                raise ValueError("non-executing engines cannot grant infrastructure authority")
        if self.engine in {"clarification", "provenance", "action"} and self.model.mode != "forbidden":
            raise ValueError("deterministic engine cannot conceal a model call")
        if self.engine == "clarification" and (self.knowledge.mode != "disabled" or self.allow_partial):
            raise ValueError("clarification cannot start acquisition")
        return self


class BaselineRule(FrozenValue):
    rule_id: Identifier
    engines: tuple[Engine, ...]
    entity_type: Identifier
    target_kind: Literal["entity", "collection"]
    data_paths: tuple[Identifier, ...]
    mandatory: bool = True

    @model_validator(mode="after")
    def declarations(self) -> Self:
        unique(self.engines, "baseline engines")
        unique(self.data_paths, "baseline paths")
        if not self.engines or not self.data_paths:
            raise ValueError("baseline rule needs engines and registered paths")
        if set(self.engines) & {"conversation", "clarification", "provenance"}:
            raise ValueError("non-executing engines cannot request live baseline data")
        return self


class CollectorPreference(FrozenValue):
    data_path: Identifier
    collector_ids: tuple[Identifier, ...]

    @model_validator(mode="after")
    def choices(self) -> Self:
        unique(self.collector_ids, "collector preferences")
        if not self.collector_ids:
            raise ValueError("collector preference must not be empty")
        return self


class PlanningPolicy(FrozenValue):
    schema_id: Literal["nerdush.planning-policy/v1"] = "nerdush.planning-policy/v1"
    revision: Identifier
    engines: tuple[EnginePlanningPolicy, ...]
    baselines: tuple[BaselineRule, ...] = ()
    collector_preferences: tuple[CollectorPreference, ...] = ()
    supported_output_languages: tuple[Identifier, ...]
    allow_mutations: bool = False

    @model_validator(mode="after")
    def complete(self) -> Self:
        keys = tuple((p.engine, p.model.consultation_level) for p in self.engines)
        unique(keys, "engine policies")
        expected = {(name, None) for name in (
            "conversation", "action", "evidence_query", "investigation", "provenance", "clarification")}
        expected |= {("consultation", level) for level in ("E2", "E3", "E4")}
        if set(keys) != expected:
            raise ValueError("policy must explicitly configure seven engines and E2/E3/E4")
        profiles = tuple(p.model.profile_class for p in self.engines if p.engine == "consultation")
        unique(profiles, "consultation profile classes")
        unique(tuple(r.rule_id for r in self.baselines), "baseline rules")
        unique(tuple(p.data_path for p in self.collector_preferences), "provider selection paths")
        unique(self.supported_output_languages, "output languages")
        if not self.supported_output_languages:
            raise ValueError("output languages must be explicit")
        return self


class PlanningAuthority(FrozenValue):
    """Trusted intake grant snapshot, not an LLM output or a mutation approval."""

    schema_id: Literal["nerdush.planning-authority/v1"] = "nerdush.planning-authority/v1"
    revision: Identifier
    scope: Scope
    actor_id: Identifier
    catalog_digest: Digest
    valid_from: Timestamp
    expires_at: Timestamp
    permission_ids: tuple[Identifier, ...]
    capability_ids: tuple[Identifier, ...]
    engines: tuple[Engine, ...]
    consultation_levels: tuple[ConsultationLevel, ...]
    targets: tuple[TargetRef, ...]
    allow_mutations: bool = False

    @model_validator(mode="after")
    def unambiguous(self) -> Self:
        for name in ("permission_ids", "capability_ids", "engines", "consultation_levels"):
            unique(getattr(self, name), name)
        unique(tuple(t.target_id for t in self.targets), "authorized targets")
        if self.expires_at <= self.valid_from:
            raise ValueError("authority must have a positive validity interval")
        return self


class ValidationPolicy(FrozenValue):
    coverage: Literal["exact_target_path_window"] = "exact_target_path_window"
    freshness: Literal["at_execution_completion"] = "at_execution_completion"
    output: Literal["requested_contract"] = "requested_contract"
    partial: Literal["reject", "disclose"]
    knowledge_is_live_evidence: Literal[False] = False
    raw_evidence_required: Literal[True] = True


class PersistencePolicy(FrozenValue):
    commit: Literal["validated_outcome_only"] = "validated_outcome_only"
    history: Literal["append_original_user_and_validated_answer"] = "append_original_user_and_validated_answer"
    persist_failed_attempts_as_history: Literal[False] = False
    delivery: Literal["separate_state"] = "separate_state"


class EvidenceAssignment(FrozenValue):
    """Acquisition responsibility, never proof that evidence already exists."""

    requirement_id: Identifier
    step_id: Identifier
    provider_kind: Literal["collector", "action"]
    provider_id: Identifier


class EvidencePlanningGap(FrozenValue):
    requirement_id: Identifier
    problem: Problem


class RetrievalRequest(FrozenValue):
    request_id: Identifier
    source_id: Identifier
    arguments: JsonObject
    mandatory: bool
    authority: Literal["documentation", "historical_record", "style_only"]


class ExecutionWave(FrozenValue):
    index: NonNegative
    step_ids: tuple[Identifier, ...] = ()
    retrieval_ids: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def members(self) -> Self:
        unique(self.step_ids, "wave steps")
        unique(self.retrieval_ids, "wave retrievals")
        if not self.step_ids and not self.retrieval_ids:
            raise ValueError("execution wave must not be empty")
        return self


class CompiledTurnPlan(TurnPlan):
    """The Stage 5 plan. V1 remains decodable; no implicit downgrade is supported."""

    schema_id: Literal["nerdush.turn-plan/v2"] = "nerdush.turn-plan/v2"
    compiler: Literal["nerdush-plan-compiler/v1"] = "nerdush-plan-compiler/v1"
    authority_digest: Digest
    authority_valid_until: Timestamp
    actor_id: Identifier
    decision: Literal["ready", "clarification", "denied"]
    requested_consultation: ConsultationLevel | None = None
    assignments: tuple[EvidenceAssignment, ...] = ()
    optional_gaps: tuple[EvidencePlanningGap, ...] = ()
    retrievals: tuple[RetrievalRequest, ...] = ()
    waves: tuple[ExecutionWave, ...] = ()
    model_evidence_gate: Literal["not_required", "complete", "disclosed_partial"]
    validation: ValidationPolicy
    persistence: PersistencePolicy
    suspended_evidence: tuple[EvidenceRequirement, ...] = ()
    suspended_actions: tuple[ActionRequest, ...] = ()
    problems: tuple[Problem, ...] = ()

    @model_validator(mode="after")
    def execution_contract(self) -> Self:
        unique(tuple(a.requirement_id for a in self.assignments), "evidence assignments")
        unique(tuple(g.requirement_id for g in self.optional_gaps), "optional planning gaps")
        unique(tuple(r.request_id for r in self.retrievals), "retrieval requests")
        unique(tuple(r.source_id for r in self.retrievals), "retrieval sources")
        if self.decision != "ready":
            if self.engine != "clarification" or not self.problems:
                raise ValueError("blocked planning needs a clarification engine and reason")
            if (self.assignments or self.optional_gaps or self.retrievals or self.waves
                    or self.model.mode != "forbidden" or self.knowledge.mode != "disabled"):
                raise ValueError("blocked plan cannot retain acquisition or model authority")
        elif self.engine == "clarification" or self.suspended_evidence or self.suspended_actions or self.problems:
            raise ValueError("ready plan cannot conceal unresolved meaning")
        elif self.requested_consultation != self.model.consultation_level:
            raise ValueError("ready plan must preserve its explicit consultation level")
        if self.allow_partial != (self.validation.partial == "disclose"):
            raise ValueError("partial-result policy disagrees with validation")
        mandatory = {r.requirement_id for r in self.evidence if r.mandatory}
        gate = "not_required" if not mandatory else "disclosed_partial" if self.allow_partial else "complete"
        if self.model_evidence_gate != gate:
            raise ValueError("model evidence gate disagrees with required coverage")
        evidence = {r.requirement_id: r for r in self.evidence}
        steps = {s.step_id: s for s in self.steps}
        assigned = {a.requirement_id for a in self.assignments}
        gaps = {g.requirement_id for g in self.optional_gaps}
        if assigned & gaps or assigned | gaps != evidence.keys() or not mandatory <= assigned:
            raise ValueError("every requirement needs one acquisition owner or explicit optional gap")
        for assignment in self.assignments:
            step = steps.get(assignment.step_id)
            if step is None or assignment.requirement_id not in step.requirement_ids:
                raise ValueError("assignment does not identify its acquisition step")
            if evidence[assignment.requirement_id].key.target_id not in step.target_ids:
                raise ValueError("assignment target differs from step scope")
            if step.operation != {"action": "action", "collector": "tool"}[assignment.provider_kind]:
                raise ValueError("assignment provider kind differs from step operation")
            if assignment.provider_kind == "action" and assignment.provider_id != step.binding_id:
                raise ValueError("assignment action differs from its step binding")
            if evidence[assignment.requirement_id].mandatory and not step.mandatory:
                raise ValueError("mandatory evidence cannot depend on an optional acquisition")
        for step in self.steps:
            if set(step.requirement_ids) != {a.requirement_id for a in self.assignments if a.step_id == step.step_id}:
                raise ValueError("step requirements differ from acquisition assignments")
        if set(r.source_id for r in self.retrievals) != set(self.knowledge.sources):
            raise ValueError("retrieval requests must match knowledge policy")
        for request in self.retrievals:
            if request.mandatory != (self.knowledge.mode == "required"):
                raise ValueError("retrieval mandatory flag differs from knowledge policy")
            if request.mandatory and request.authority == "style_only":
                raise ValueError("style material cannot satisfy required knowledge")
        seen_steps, seen_retrievals = set(), set()
        for number, wave in enumerate(self.waves):
            if wave.index != number or seen_steps & set(wave.step_ids) or seen_retrievals & set(wave.retrieval_ids):
                raise ValueError("waves must be contiguous without duplicated work")
            for step_id in wave.step_ids:
                if step_id not in steps or not set(steps[step_id].depends_on) <= seen_steps:
                    raise ValueError("wave starts before its dependency wave")
            if not set(wave.retrieval_ids) <= {r.request_id for r in self.retrievals}:
                raise ValueError("wave references unknown retrieval")
            seen_steps.update(wave.step_ids)
            seen_retrievals.update(wave.retrieval_ids)
        if seen_steps != steps.keys() or seen_retrievals != {r.request_id for r in self.retrievals}:
            raise ValueError("waves must schedule every declared operation exactly once")
        return self


class PlanningCatalogPort(Protocol):
    @property
    def manifest(self) -> RuntimeCatalogManifest: ...

    @property
    def fingerprint(self) -> str: ...

    def validate_payload(self, payload: JsonObject) -> FrozenValue: ...


def retains_requirement(actual: EvidenceRequirement, original: EvidenceRequirement) -> bool:
    """Planning may strengthen a requirement, but cannot weaken or rebind it."""
    return (actual.requirement_id == original.requirement_id and actual.key == original.key
            and (not original.mandatory or actual.mandatory)
            and (not original.live or actual.live)
            and (original.max_age_seconds is None or (actual.max_age_seconds is not None
                 and actual.max_age_seconds <= original.max_age_seconds))
            and set(actual.acceptable_statuses) <= set(original.acceptable_statuses))
