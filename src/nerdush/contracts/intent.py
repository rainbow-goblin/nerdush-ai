"""Meaning only: UD and adaptive understanding share the same contract."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import Digest, FrozenValue, Identifier, JsonObject, Probability, Text, unique
from .evidence import EvidenceRequirement
from .identity import Problem, Scope, TargetRef
from .policy import ConsultationLevel, OutputPolicy


class FollowUp(FrozenValue):
    mode: Literal["standalone", "continue", "refine"]
    parent_turn_id: Identifier | None = None
    parent_intent_digest: Digest | None = None

    @model_validator(mode="after")
    def explicit_parent(self) -> Self:
        has_parent = self.parent_turn_id is not None and self.parent_intent_digest is not None
        if self.mode == "standalone":
            if self.parent_turn_id is not None or self.parent_intent_digest is not None:
                raise ValueError("standalone turn does not inherit a parent intent")
        elif not has_parent:
            raise ValueError("follow-up requires an explicit parent turn and intent")
        return self


class ActionRequest(FrozenValue):
    action_id: Identifier
    arguments: JsonObject


class IntentResolution(FrozenValue):
    schema_id: Literal["nerdush.intent-resolution/v1"] = "nerdush.intent-resolution/v1"
    turn_id: Identifier
    scope: Scope
    input_digest: Digest
    source: Literal["ud", "adaptive", "explicit"]
    status: Literal["resolved", "ambiguous", "unsupported", "failed"]
    kind: Literal["conversation", "action", "query", "investigation",
                  "consultation", "provenance", "clarification", "unknown"]
    objective: Text
    confidence: Probability
    analysis_id: Identifier | None = None
    analysis_digest: Digest | None = None
    matched_rule_ids: tuple[Identifier, ...] = ()
    targets: tuple[TargetRef, ...] = ()
    unresolved_mentions: tuple[Text, ...] = ()
    actions: tuple[ActionRequest, ...] = ()
    obligations: tuple[EvidenceRequirement, ...] = ()
    requested_consultation: ConsultationLevel | None = None
    follow_up: FollowUp
    output: OutputPolicy
    problems: tuple[Problem, ...] = ()

    @model_validator(mode="after")
    def valid_resolution(self) -> Self:
        unique(tuple(t.target_id for t in self.targets), "intent targets")
        unique(self.matched_rule_ids, "matched grammar rules")
        unique(tuple(r.requirement_id for r in self.obligations), "intent obligations")
        if (self.analysis_id is None) != (self.analysis_digest is None):
            raise ValueError("UD analysis id and digest form one reference")
        if self.source == "ud" and self.analysis_id is None:
            raise ValueError("UD resolution must identify its normative analysis")
        if self.matched_rule_ids and self.analysis_id is None:
            raise ValueError("matched grammar rules require a UD analysis")
        if self.status == "resolved":
            if self.kind == "unknown" or self.unresolved_mentions:
                raise ValueError("resolved intent cannot have unresolved meaning or targets")
        elif not self.problems:
            raise ValueError("unsettled intent requires a reason, not a silent conversation default")
        if self.kind == "action" and self.status == "resolved" and not self.actions:
            raise ValueError("resolved action requires at least one action request")
        known = {t.target_id for t in self.targets}
        if any(r.key.target_id not in known for r in self.obligations):
            raise ValueError("evidence obligation must name a canonical target")
        return self
