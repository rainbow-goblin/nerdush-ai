"""Logical prefix continuity and provider-reported usage are separate measurements."""

from typing import Literal, Self
from pydantic import model_validator
from .base import Digest, FrozenValue, Identifier, NonNegative, Probability
from .models import ModelUsage
from .prompting import CacheLineage


class CacheObservation(FrozenValue):
    schema_id: Literal["nerdush.cache-observation/v1"] = "nerdush.cache-observation/v1"
    operation_key: Identifier
    attempt: NonNegative
    lineage: CacheLineage
    prompt_digest: Digest
    logical_prefix_digest: Digest
    prefix_parts: tuple[Digest, ...]
    common_prefix_parts: NonNegative
    status: Literal["unknown", "completed", "failed"] = "unknown"
    usage: ModelUsage = ModelUsage()

    @model_validator(mode="after")
    def bound_parts(self) -> Self:
        if self.common_prefix_parts > len(self.prefix_parts):
            raise ValueError("common prefix exceeds actual prefix")
        return self


class CacheReport(FrozenValue):
    schema_id: Literal["nerdush.cache-report/v1"] = "nerdush.cache-report/v1"
    attempts: NonNegative
    reported_samples: NonNegative
    unknown_usage_samples: NonNegative
    reported_input_tokens: NonNegative
    reported_cached_tokens: NonNegative
    cached_fraction: Probability | None

    @model_validator(mode="after")
    def truthful_aggregate(self) -> Self:
        if (self.reported_samples + self.unknown_usage_samples != self.attempts
                or self.reported_cached_tokens > self.reported_input_tokens):
            raise ValueError("invalid cache sample accounting")
        expected = self.reported_cached_tokens / self.reported_input_tokens if self.reported_input_tokens else None
        if self.cached_fraction != expected:
            raise ValueError("cache ratio must describe only measured samples")
        return self
