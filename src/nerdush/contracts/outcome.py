"""Draft, validation decision and accepted outcome are distinct objects."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import Digest, FrozenValue, Identifier, NonNegative, Text
from .identity import ArtifactRef, Problem, Scope


class AnswerDraft(FrozenValue):
    schema_id: Literal["nerdush.answer-draft/v1"] = "nerdush.answer-draft/v1"
    turn_id: Identifier
    scope: Scope
    plan_digest: Digest
    execution_digest: Digest
    outcome: Literal["complete", "partial", "clarification", "failure"]
    text: Text
    language: Identifier
    evidence_refs: tuple[ArtifactRef, ...] = ()
    attachments: tuple[ArtifactRef, ...] = ()

    @model_validator(mode="after")
    def own_references(self) -> Self:
        if any(ref.scope != self.scope for ref in self.evidence_refs + self.attachments):
            raise ValueError("answer references belong to another scope")
        return self


class ValidationResult(FrozenValue):
    schema_id: Literal["nerdush.validation-result/v1"] = "nerdush.validation-result/v1"
    turn_id: Identifier
    plan_digest: Digest
    execution_digest: Digest
    draft_digest: Digest
    status: Literal["accepted", "repair_required", "rejected"]
    attempt: NonNegative
    problems: tuple[Problem, ...] = ()

    @model_validator(mode="after")
    def valid_verdict(self) -> Self:
        if (self.status == "accepted") != (not self.problems):
            raise ValueError("accepted verdict has no errors; rejected/repair verdict needs errors")
        return self


class ValidatedOutcome(FrozenValue):
    schema_id: Literal["nerdush.validated-outcome/v1"] = "nerdush.validated-outcome/v1"
    draft: AnswerDraft
    validation: ValidationResult

    @model_validator(mode="after")
    def sealed_draft(self) -> Self:
        v, d = self.validation, self.draft
        if v.status != "accepted":
            raise ValueError("only an accepted draft can become a canonical outcome")
        if (v.turn_id != d.turn_id or v.plan_digest != d.plan_digest
                or v.execution_digest != d.execution_digest or v.draft_digest != d.fingerprint()):
            raise ValueError("validation is not bound to this exact draft/plan/result")
        return self
