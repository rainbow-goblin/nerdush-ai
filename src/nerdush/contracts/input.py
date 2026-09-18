"""Intake separates user instructions from quoted/forwarded untrusted content."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import Digest, FrozenValue, Identifier, Probability, Text, Timestamp, unique
from .identity import Scope


class QuotedContent(FrozenValue):
    kind: Literal["reply", "forward", "attachment"]
    source_ref: Identifier
    text: Text
    trust: Literal["untrusted_data"] = "untrusted_data"


class TurnInput(FrozenValue):
    schema_id: Literal["nerdush.turn-input/v1"] = "nerdush.turn-input/v1"
    turn_id: Identifier
    request_key: Identifier
    scope: Scope
    actor_id: Identifier
    channel: Identifier
    delivery_target: Identifier
    received_at: Timestamp
    user_text: Text
    language: Identifier
    language_confidence: Probability | None = None
    quoted_context: tuple[QuotedContent, ...] = ()
    memory_snapshot_digest: Digest
    catalog_digest: Digest

    @model_validator(mode="after")
    def unique_sources(self) -> Self:
        unique(tuple(item.source_ref for item in self.quoted_context), "quote sources")
        return self
