"""Evidence obligations are target/path/window keys, never path-only flags."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import FrozenValue, Identifier, Positive, Timestamp, unique
from .identity import ArtifactRef, Problem, Scope, TimeWindow

EvidenceStatus = Literal[
    "present", "not_requested", "not_applicable", "source_failed",
    "filtered_out", "absent_by_state", "stale", "truncated", "unmapped", "unresolved",
]
AcceptableStatus = Literal["present", "not_applicable", "absent_by_state"]


class EvidenceKey(FrozenValue):
    target_id: Identifier
    data_path: Identifier
    window: TimeWindow | None = None


class EvidenceRequirement(FrozenValue):
    requirement_id: Identifier
    key: EvidenceKey
    mandatory: bool = True
    live: bool = True
    max_age_seconds: Positive | None = None
    acceptable_statuses: tuple[AcceptableStatus, ...] = ("present",)

    @model_validator(mode="after")
    def valid_requirement(self) -> Self:
        if self.live and self.max_age_seconds is None:
            raise ValueError("live evidence requires an explicit freshness budget")
        if not self.acceptable_statuses:
            raise ValueError("requirement needs at least one acceptable status")
        unique(self.acceptable_statuses, "acceptable evidence statuses")
        return self


class EvidenceObservation(FrozenValue):
    requirement_id: Identifier
    key: EvidenceKey
    authority: Literal["live_evidence"] = "live_evidence"
    status: EvidenceStatus
    source: Identifier
    observed_at: Timestamp | None = None
    fresh_until: Timestamp | None = None
    raw: ArtifactRef | None = None
    problem: Problem | None = None

    @model_validator(mode="after")
    def coherent_observation(self) -> Self:
        if self.status in {"present", "not_applicable", "absent_by_state", "stale", "truncated"}:
            if self.raw is None or self.observed_at is None:
                raise ValueError("data/absence claims require raw provenance and observation time")
        if self.status not in {"present", "not_applicable", "absent_by_state"} and self.problem is None:
            raise ValueError("unavailable evidence requires an explicit reason")
        if self.fresh_until is not None:
            if self.observed_at is None or self.fresh_until < self.observed_at:
                raise ValueError("invalid evidence freshness interval")
        return self


class EvidenceBundle(FrozenValue):
    schema_id: Literal["nerdush.evidence-bundle/v1"] = "nerdush.evidence-bundle/v1"
    turn_id: Identifier
    scope: Scope
    as_of: Timestamp
    requirements: tuple[EvidenceRequirement, ...] = ()
    observations: tuple[EvidenceObservation, ...] = ()

    @model_validator(mode="after")
    def exact_bindings(self) -> Self:
        unique(tuple(r.requirement_id for r in self.requirements), "requirement ids")
        unique(tuple(r.key for r in self.requirements), "target/path/window keys")
        unique(tuple(o.requirement_id for o in self.observations), "observation bindings")
        expected = {r.requirement_id: r for r in self.requirements}
        for observed in self.observations:
            requirement = expected.get(observed.requirement_id)
            if requirement is None or observed.key != requirement.key:
                raise ValueError("observation must match its exact target/path/window requirement")
            if observed.raw is not None and observed.raw.scope != self.scope:
                raise ValueError("cross-scope evidence reference")
            if observed.observed_at is not None and observed.observed_at > self.as_of:
                raise ValueError("observation cannot come from the future")
        return self

    def satisfied(self, requirement: EvidenceRequirement) -> bool:
        observed = next((o for o in self.observations
                         if o.requirement_id == requirement.requirement_id), None)
        if observed is None or observed.key != requirement.key:
            return False
        if observed.status not in requirement.acceptable_statuses:
            return False
        if observed.fresh_until is not None and observed.fresh_until <= self.as_of:
            return False
        if requirement.max_age_seconds is not None:
            if observed.observed_at is None:
                return False
            if (self.as_of - observed.observed_at).total_seconds() > requirement.max_age_seconds:
                return False
        return True

    @property
    def missing_required_ids(self) -> tuple[str, ...]:
        return tuple(r.requirement_id for r in self.requirements
                     if r.mandatory and not self.satisfied(r))

    @property
    def complete(self) -> bool:
        return not self.missing_required_ids

    @property
    def coverage(self) -> str:
        required = [r for r in self.requirements if r.mandatory]
        if not required:
            return "not_required"
        count = sum(self.satisfied(r) for r in required)
        return "complete" if count == len(required) else "partial" if count else "unavailable"
