"""Authoritative, portable execution plan; no route names or SDK state."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import Digest, FrozenValue, Identifier, JsonObject, unique
from .evidence import EvidenceRequirement
from .identity import Scope, TargetRef
from .policy import Engine, ExecutionLimits, KnowledgePolicy, ModelPolicy, OutputPolicy


class PlanStep(FrozenValue):
    step_id: Identifier
    operation: Literal["tool", "action", "retrieve", "reduce", "render", "consult"]
    binding_id: Identifier
    arguments: JsonObject
    depends_on: tuple[Identifier, ...] = ()
    target_ids: tuple[Identifier, ...] = ()
    requirement_ids: tuple[Identifier, ...] = ()
    mandatory: bool = True

    @model_validator(mode="after")
    def unique_references(self) -> Self:
        for name in ("depends_on", "target_ids", "requirement_ids"):
            unique(getattr(self, name), name)
        if self.step_id in self.depends_on:
            raise ValueError("a step cannot depend on itself")
        return self


class TurnPlan(FrozenValue):
    schema_id: Literal["nerdush.turn-plan/v1"] = "nerdush.turn-plan/v1"
    plan_id: Identifier
    turn_id: Identifier
    scope: Scope
    input_digest: Digest
    memory_snapshot_digest: Digest
    intent_digest: Digest
    catalog_digest: Digest
    policy_digest: Digest
    engine: Engine
    targets: tuple[TargetRef, ...] = ()
    capability_ids: tuple[Identifier, ...] = ()
    steps: tuple[PlanStep, ...] = ()
    evidence: tuple[EvidenceRequirement, ...] = ()
    permitted_tools: tuple[Identifier, ...] = ()
    mutating_tools: tuple[Identifier, ...] = ()
    approval_required: bool = False
    allow_partial: bool = False
    model: ModelPolicy
    knowledge: KnowledgePolicy
    output: OutputPolicy
    limits: ExecutionLimits

    @model_validator(mode="after")
    def validate_plan_shape(self) -> Self:
        targets = tuple(t.target_id for t in self.targets)
        requirement_ids = tuple(r.requirement_id for r in self.evidence)
        for values, label in (
            (targets, "plan targets"), (requirement_ids, "plan requirements"),
            (tuple(r.key for r in self.evidence), "plan target/path/window keys"),
            (self.capability_ids, "capabilities"), (self.permitted_tools, "permitted tools"),
            (self.mutating_tools, "mutating tools"),
        ):
            unique(values, label)
        if any(r.key.target_id not in targets for r in self.evidence):
            raise ValueError("requirement target missing from plan")
        if not set(self.model.allowed_tools) <= set(self.permitted_tools):
            raise ValueError("model tools cannot exceed plan authority")
        if not set(self.mutating_tools) <= set(self.permitted_tools):
            raise ValueError("mutating tool not in plan authority")
        if self.mutating_tools and not self.approval_required:
            raise ValueError("mutations require an explicit approval gate")
        seen = set()
        for step in self.steps:
            if step.step_id in seen or not set(step.depends_on) <= seen:
                raise ValueError("steps must be unique and topologically ordered")
            seen.add(step.step_id)
            if not set(step.target_ids) <= set(targets):
                raise ValueError("step target missing from plan")
            if not set(step.requirement_ids) <= set(requirement_ids):
                raise ValueError("step obligation missing from plan")
            if step.operation == "tool" and step.binding_id not in self.permitted_tools:
                raise ValueError("step tool not authorized by plan")
            if step.operation == "retrieve" and step.binding_id not in self.knowledge.sources:
                raise ValueError("retrieval source not authorized by plan")
            if step.operation == "consult" and self.model.consultation_level is None:
                raise ValueError("consultation step requires consultation policy")
        if self.engine in {"conversation", "clarification", "provenance"}:
            if self.evidence or self.permitted_tools or self.steps or self.model.mode == "tools":
                raise ValueError("non-executing engine cannot silently become a tool agent")
        if self.engine == "consultation" and self.model.consultation_level is None:
            raise ValueError("consultation engine requires an explicit level")
        return self
