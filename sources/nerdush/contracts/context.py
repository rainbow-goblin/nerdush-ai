"""Live observations, retrieved knowledge, memory and style are separate types."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import FrozenValue, Identifier, Probability, Text, Timestamp, unique
from .evidence import EvidenceBundle
from .identity import ArtifactRef, Problem, Scope
from .memory import MemorySnapshot


class KnowledgeItem(FrozenValue):
    item_id: Identifier
    source: Identifier
    authority: Literal["documentation", "historical_record", "unverified"]
    trust: Literal["untrusted_data"] = "untrusted_data"
    reference: ArtifactRef
    retrieved_at: Timestamp
    excerpt: Text
    score: Probability | None = None


class KnowledgeBundle(FrozenValue):
    scope: Scope
    status: Literal["disabled", "completed", "partial", "failed"]
    requested_sources: tuple[Identifier, ...] = ()
    items: tuple[KnowledgeItem, ...] = ()
    problems: tuple[Problem, ...] = ()

    @model_validator(mode="after")
    def valid_retrieval(self) -> Self:
        unique(self.requested_sources, "retrieval sources")
        unique(tuple(i.item_id for i in self.items), "knowledge item ids")
        if self.status == "disabled":
            if self.requested_sources or self.items or self.problems:
                raise ValueError("disabled retrieval has no results or requests")
        elif not self.requested_sources:
            raise ValueError("retrieval must name its requested sources")
        if self.status in {"partial", "failed"} and not self.problems:
            raise ValueError("retrieval failure must be explicit")
        for item in self.items:
            if item.source not in self.requested_sources or item.reference.scope != self.scope:
                raise ValueError("knowledge source or scope mismatch")
        return self


class StyleExample(FrozenValue):
    reference: ArtifactRef
    text: Text
    authority: Literal["style_only"] = "style_only"
    trust: Literal["untrusted_data"] = "untrusted_data"


class ContextBundle(FrozenValue):
    schema_id: Literal["nerdush.context-bundle/v1"] = "nerdush.context-bundle/v1"
    turn_id: Identifier
    scope: Scope
    live: EvidenceBundle
    knowledge: KnowledgeBundle
    memory: MemorySnapshot
    style: tuple[StyleExample, ...] = ()

    @model_validator(mode="after")
    def isolated_context(self) -> Self:
        if self.live.turn_id != self.turn_id:
            raise ValueError("evidence belongs to another turn")
        if any(value.scope != self.scope for value in (self.live, self.knowledge, self.memory)):
            raise ValueError("context scope mismatch")
        if any(item.reference.scope != self.scope for item in self.style):
            raise ValueError("style scope mismatch")
        return self
