"""Canonical dialogue and explicit frozen segment identity, not model cache state."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import Digest, FrozenValue, Identifier, JsonObject, NonNegative, Text, unique
from .identity import ArtifactRef, Scope


class CanonicalTurn(FrozenValue):
    turn_id: Identifier
    sequence: NonNegative
    user_text: Text
    assistant_text: Text
    validated_outcome_digest: Digest
    attachment_refs: tuple[ArtifactRef, ...] = ()


class MemorySnapshot(FrozenValue):
    schema_id: Literal["nerdush.memory-snapshot/v1"] = "nerdush.memory-snapshot/v1"
    scope: Scope
    segment_id: Identifier
    stable_snapshot_id: Identifier
    stable_catalog: ArtifactRef | None = None
    turns: tuple[CanonicalTurn, ...] = ()
    dynamic_state: JsonObject
    retrieved_segments: tuple[ArtifactRef, ...] = ()

    @model_validator(mode="after")
    def canonical_snapshot(self) -> Self:
        unique(tuple(t.turn_id for t in self.turns), "canonical turn ids")
        numbers = tuple(t.sequence for t in self.turns)
        if numbers and numbers != tuple(range(numbers[0], numbers[0] + len(numbers))):
            raise ValueError("canonical transcript sequence must be contiguous")
        references = self.retrieved_segments + tuple(
            ref for turn in self.turns for ref in turn.attachment_refs
        )
        if self.stable_catalog is not None:
            references += (self.stable_catalog,)
        if any(ref.scope != self.scope for ref in references):
            raise ValueError("memory references must be scoped to this snapshot")
        return self


def check_memory_append(previous: MemorySnapshot, current: MemorySnapshot) -> None:
    """Invariant check, not rollover/persistence implementation."""
    if previous.scope != current.scope or previous.segment_id != current.segment_id:
        raise ValueError("append check is only for one scope and active segment")
    if (previous.stable_snapshot_id, previous.stable_catalog) != (
        current.stable_snapshot_id, current.stable_catalog
    ):
        raise ValueError("stable L2 catalog cannot change inside a segment")
    if current.turns[:len(previous.turns)] != previous.turns:
        raise ValueError("L1 is append-only; existing turns cannot be rewritten")
