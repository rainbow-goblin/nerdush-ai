"""Provider-neutral model output. A proposed tool call is not execution authority."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import FrozenValue, Identifier, JsonObject, NonNegative, Text, unique
from .identity import Scope


class ProposedToolCall(FrozenValue):
    call_id: Identifier
    tool_id: Identifier
    arguments: JsonObject


class ModelUsage(FrozenValue):
    input_tokens: NonNegative | None = None
    output_tokens: NonNegative | None = None
    cached_input_tokens: NonNegative | None = None

    @model_validator(mode="after")
    def valid_usage(self) -> Self:
        if (self.cached_input_tokens is not None and self.input_tokens is not None
                and self.cached_input_tokens > self.input_tokens):
            raise ValueError("cached tokens cannot exceed input tokens")
        return self


class ModelOutput(FrozenValue):
    schema_id: Literal["nerdush.model-output/v1"] = "nerdush.model-output/v1"
    turn_id: Identifier
    scope: Scope
    provider_id: Identifier
    model_id: Identifier
    text: Text | None = None
    structured: JsonObject | None = None
    proposed_tools: tuple[ProposedToolCall, ...] = ()
    usage: ModelUsage

    @model_validator(mode="after")
    def nonempty_output(self) -> Self:
        unique(tuple(t.call_id for t in self.proposed_tools), "proposed tool call ids")
        if self.text is None and self.structured is None and not self.proposed_tools:
            raise ValueError("model output is empty")
        return self
