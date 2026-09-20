"""Portable identity, source references and time; no backend locator policy."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import Digest, FrozenValue, Identifier, JsonObject, Text, Timestamp, unique


class Scope(FrozenValue):
    tenant_id: Identifier
    thread_id: Identifier
    session_id: Identifier


class TargetRef(FrozenValue):
    target_id: Identifier
    entity_type: Identifier
    kind: Literal["entity", "collection"] = "entity"
    identity_source: Identifier
    canonical_name: Text
    selector: JsonObject | None = None

    @model_validator(mode="after")
    def valid_target(self) -> Self:
        if (self.kind == "collection") != (self.selector is not None):
            raise ValueError("only a collection target requires a typed selector")
        return self


class TimeWindow(FrozenValue):
    start: Timestamp
    end: Timestamp

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end <= self.start:
            raise ValueError("time window must have positive duration")
        return self


class ArtifactRef(FrozenValue):
    scope: Scope
    artifact_id: Identifier
    data_type: Identifier
    schema_ref: Identifier
    content_digest: Digest


class Problem(FrozenValue):
    code: Identifier
    message: Text
    retryable: bool = False
    related_ids: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def no_duplicates(self) -> Self:
        unique(self.related_ids, "problem related_ids")
        return self
