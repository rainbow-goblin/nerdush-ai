"""Commit, receipt, approval and delivery metadata; no I/O or exactly-once claims."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import Digest, FrozenValue, Identifier, NonNegative, Timestamp, unique
from .identity import Problem, Scope
from .input import TurnInput
from .memory import CanonicalTurn
from .outcome import ValidatedOutcome


class TurnCommit(FrozenValue):
    schema_id: Literal["nerdush.turn-commit/v1"] = "nerdush.turn-commit/v1"
    input: TurnInput
    outcome: ValidatedOutcome
    expected_memory_digest: Digest

    @model_validator(mode="after")
    def same_turn(self) -> Self:
        if (self.input.turn_id != self.outcome.draft.turn_id
                or self.input.scope != self.outcome.draft.scope):
            raise ValueError("commit input and outcome must belong to the same turn")
        if self.expected_memory_digest != self.input.memory_snapshot_digest:
            raise ValueError("commit must compare against the intake memory snapshot")
        return self


class PersistedTurn(FrozenValue):
    schema_id: Literal["nerdush.persisted-turn/v1"] = "nerdush.persisted-turn/v1"
    scope: Scope
    request_key: Identifier
    commit_digest: Digest
    committed_at: Timestamp
    canonical: CanonicalTurn
    outbox_job_ids: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def valid_receipt(self) -> Self:
        unique(self.outbox_job_ids, "outbox jobs")
        if any(ref.scope != self.scope for ref in self.canonical.attachment_refs):
            raise ValueError("persisted attachments have another scope")
        return self


class DeliveryPart(FrozenValue):
    part_id: Identifier
    content_digest: Digest
    status: Literal["pending", "sent", "failed", "unknown"]
    attempts: NonNegative
    remote_ack: Identifier | None = None
    problem: Problem | None = None

    @model_validator(mode="after")
    def explicit_delivery(self) -> Self:
        if self.status == "sent":
            if not self.attempts or self.remote_ack is None or self.problem is not None:
                raise ValueError("sent requires an attempted, acknowledged delivery")
        elif self.remote_ack is not None:
            raise ValueError("only sent parts may claim a remote acknowledgement")
        if self.status in {"failed", "unknown"} and (not self.attempts or self.problem is None):
            raise ValueError("failed/unknown delivery requires an attempt and a reason")
        return self


class DeliveryState(FrozenValue):
    schema_id: Literal["nerdush.delivery-state/v1"] = "nerdush.delivery-state/v1"
    turn_id: Identifier
    scope: Scope
    persisted_turn_digest: Digest
    delivery_key: Identifier
    channel: Identifier
    destination: Identifier
    updated_at: Timestamp
    status: Literal["pending", "sent", "partial", "failed", "unknown"]
    parts: tuple[DeliveryPart, ...]

    @model_validator(mode="after")
    def truthful_status(self) -> Self:
        unique(tuple(p.part_id for p in self.parts), "delivery part ids")
        if not self.parts:
            raise ValueError("delivery must identify its planned parts")
        states = {part.status for part in self.parts}
        expected = (
            "sent" if states == {"sent"} else
            "unknown" if "unknown" in states else
            "partial" if "sent" in states else
            "failed" if "failed" in states else "pending"
        )
        if self.status != expected:
            raise ValueError("delivery aggregate status disagrees with part acknowledgements")
        return self


class ApprovalGrant(FrozenValue):
    schema_id: Literal["nerdush.approval-grant/v1"] = "nerdush.approval-grant/v1"
    approval_id: Identifier
    scope: Scope
    actor_id: Identifier
    plan_digest: Digest
    decision: Literal["approved", "rejected"]
    decided_at: Timestamp
    expires_at: Timestamp

    @model_validator(mode="after")
    def ordered_approval(self) -> Self:
        if self.expires_at <= self.decided_at:
            raise ValueError("approval expiry must follow its decision")
        return self
