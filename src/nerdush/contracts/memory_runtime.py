"""Durable memory values; memory history is data, never live execution authority."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator

from .base import Digest, FrozenValue, Identifier, JsonObject, NonNegative, Positive, Probability, Timestamp, unique
from .identity import ArtifactRef, Problem, Scope
from .intent import IntentResolution
from .memory import CanonicalTurn, MemorySnapshot
from .persistence import PersistedTurn, TurnCommit


class MemoryPolicy(FrozenValue):
    schema_id: Literal["nerdush.memory-policy/v1"] = "nerdush.memory-policy/v1"
    revision: Identifier
    rollover_utilization: Probability
    overlap_turns: NonNegative
    job_lease_seconds: Positive
    automatic_retrieval_k: NonNegative = 3

    @model_validator(mode="after")
    def positive_ratio(self) -> Self:
        if self.rollover_utilization == 0:
            raise ValueError("rollover ratio must be positive")
        return self


class CommitContext(FrozenValue):
    intent: IntentResolution
    validation_audit: ArtifactRef | None = None


class MemoryRecord(FrozenValue):
    schema_id: Literal["nerdush.memory-record/v1"] = "nerdush.memory-record/v1"
    commit: TurnCommit
    context: CommitContext
    receipt: PersistedTurn

    @model_validator(mode="after")
    def exact_context(self) -> Self:
        turn = self.commit.input
        if (self.context.intent.scope, self.context.intent.turn_id, self.context.intent.input_digest) != (turn.scope, turn.turn_id, turn.fingerprint()):
            raise ValueError("memory intent does not bind the committed input")
        if self.context.validation_audit is None or self.context.validation_audit.scope != turn.scope:
            raise ValueError("durable memory requires a scoped validation audit")
        if (self.receipt.scope, self.receipt.request_key, self.receipt.commit_digest) != (
                turn.scope, turn.request_key, self.commit.fingerprint()):
            raise ValueError("memory record receipt mismatch")
        return self


class MemoryDynamics(FrozenValue):
    schema_id: Literal["nerdush.memory-dynamics/v1"] = "nerdush.memory-dynamics/v1"
    next_sequence: NonNegative = 0
    last_intent: IntentResolution | None = None
    # Closed-segment changes never rewrite a frozen snapshot. Read job readiness
    # separately; it is not asynchronously injected into the intake fingerprint.
    closed: bool = False


class ArchiveEntry(FrozenValue):
    archive: ArtifactRef
    kind: Literal["segment", "session"]
    segment_id: Identifier
    first_sequence: NonNegative
    last_sequence: NonNegative
    turn_count: Positive
    passport: ArtifactRef | None = None

    @model_validator(mode="after")
    def complete_range(self) -> Self:
        if self.last_sequence - self.first_sequence + 1 != self.turn_count:
            raise ValueError("catalog entry turn count differs from its range")
        if self.passport is not None and self.passport.scope != self.archive.scope:
            raise ValueError("catalog entry passport scope mismatch")
        return self


class MemoryCatalog(FrozenValue):
    schema_id: Literal["nerdush.memory-catalog/v1"] = "nerdush.memory-catalog/v1"
    scope: Scope
    segment_id: Identifier
    entries: tuple[ArchiveEntry, ...] = ()

    @model_validator(mode="after")
    def scoped(self) -> Self:
        unique(tuple(e.archive.artifact_id for e in self.entries), "catalog archives")
        if any(r.scope != self.scope for e in self.entries for r in (e.archive, e.passport) if r):
            raise ValueError("catalog cross-scope reference")
        return self


class ConversationArchive(FrozenValue):
    schema_id: Literal["nerdush.conversation-archive/v1"] = "nerdush.conversation-archive/v1"
    scope: Scope
    kind: Literal["segment", "session"]
    segment_id: Identifier
    closed_at: Timestamp
    turns: tuple[CanonicalTurn, ...]

    @model_validator(mode="after")
    def exact_transcript(self) -> Self:
        if not self.turns:
            raise ValueError("an archive must contain completed turns")
        unique(tuple(t.turn_id for t in self.turns), "archive turns")
        numbers = tuple(t.sequence for t in self.turns)
        if numbers != tuple(range(numbers[0], numbers[0] + len(numbers))):
            raise ValueError("archive sequence gap")
        if any(r.scope != self.scope for t in self.turns for r in t.attachment_refs):
            raise ValueError("archive attachment scope mismatch")
        return self


class ArchivePassport(FrozenValue):
    """Lossless directory metadata, not an inferred summary or embedding."""
    schema_id: Literal["nerdush.archive-passport/v1"] = "nerdush.archive-passport/v1"
    archive: ArtifactRef
    kind: Literal["segment", "session"]
    segment_id: Identifier
    turn_ids: tuple[Identifier, ...]
    first_sequence: NonNegative
    last_sequence: NonNegative
    transcript_digest: Digest
    derivation: Literal["exact_metadata"] = "exact_metadata"

    @model_validator(mode="after")
    def consecutive(self) -> Self:
        unique(self.turn_ids, "passport turns")
        if not self.turn_ids or self.last_sequence - self.first_sequence + 1 != len(self.turn_ids):
            raise ValueError("invalid passport sequence")
        return self


class SegmentBudget(FrozenValue):
    """Exact or documented conservative provider count; never characters/token guessing.

    Count A+B+C+D+E, response schema and reserved F against the candidate's
    input allowance after output reservation. Caller must recount after rollover.
    """
    schema_id: Literal["nerdush.segment-budget/v1"] = "nerdush.segment-budget/v1"
    scope: Scope
    snapshot_digest: Digest
    provider_id: Identifier
    model_id: Identifier
    measured_input_tokens: NonNegative
    input_budget_tokens: Positive


class MemoryJob(FrozenValue):
    schema_id: Literal["nerdush.memory-job/v1"] = "nerdush.memory-job/v1"
    scope: Scope
    job_id: Identifier
    kind: Literal["archive", "delivery"]
    payload: JsonObject
    status: Literal["pending", "running", "done", "failed", "unknown"] = "pending"
    attempts: NonNegative = 0
    claim_token: Identifier | None = None
    lease_until: Timestamp | None = None
    result: ArtifactRef | None = None
    problem: Problem | None = None

    @model_validator(mode="after")
    def coherent_claim(self) -> Self:
        if self.status == "running" and (self.claim_token is None or self.lease_until is None or self.attempts == 0):
            raise ValueError("running job requires a lease")
        if self.status in {"failed", "unknown"} and self.problem is None:
            raise ValueError("failed/unknown job requires reason")
        if self.result is not None and self.result.scope != self.scope:
            raise ValueError("job result scope mismatch")
        return self


def dynamics(snapshot: MemorySnapshot) -> MemoryDynamics | None:
    if snapshot.dynamic_state.schema_ref == "nerdush.memory-dynamics/v1":
        return MemoryDynamics.model_validate_json(snapshot.dynamic_state.encoded)
    return None


def next_sequence(snapshot: MemorySnapshot) -> int:
    state = dynamics(snapshot)
    return state.next_sequence if state else snapshot.turns[-1].sequence + 1 if snapshot.turns else 0


def parent_matches(snapshot: MemorySnapshot, turn_id: str, intent_digest: str | None = None) -> bool:
    state = dynamics(snapshot)
    if state is not None:
        parent = state.last_intent
        return (parent is not None and parent.scope == snapshot.scope and parent.turn_id == turn_id
                and (intent_digest is None or parent.fingerprint() == intent_digest))
    return bool(snapshot.turns and snapshot.turns[-1].turn_id == turn_id)
