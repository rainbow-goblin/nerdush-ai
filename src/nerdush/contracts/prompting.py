"""Logical prompt layout and cache lineage; provider wire formatting is elsewhere."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import FrozenValue, Identifier, JsonObject, NonNegative, Positive, Text, digest, unique
from .identity import Scope
from .memory import CanonicalTurn


class ToolSchema(FrozenValue):
    name: Identifier
    description: Text
    arguments: JsonObject


class CacheLineage(FrozenValue):
    scope: Scope
    provider_id: Identifier
    model_id: Identifier
    system_version: Identifier
    tool_surface_version: Identifier
    segment_id: Identifier
    stable_snapshot_id: Identifier


class DynamicBlock(FrozenValue):
    kind: Literal["live_evidence", "knowledge", "memory", "style", "plan", "request"]
    text: Text
    trust: Literal["untrusted_data"] = "untrusted_data"


class PromptAssembly(FrozenValue):
    schema_id: Literal["nerdush.prompt-assembly/v1"] = "nerdush.prompt-assembly/v1"
    turn_id: Identifier
    lineage: CacheLineage
    system_text: Text
    tools: tuple[ToolSchema, ...] = ()
    stable_catalog_text: str = ""
    history: tuple[CanonicalTurn, ...] = ()
    current_user_text: Text
    dynamic_suffix: tuple[DynamicBlock, ...] = ()
    estimated_input_tokens: NonNegative
    input_budget_tokens: Positive
    output_budget_tokens: Positive
    context_window_tokens: Positive

    @model_validator(mode="after")
    def valid_prompt(self) -> Self:
        unique(tuple(t.name for t in self.tools), "prompt tools")
        unique(tuple(t.turn_id for t in self.history), "prompt history turns")
        if self.turn_id in {t.turn_id for t in self.history}:
            raise ValueError("current E turn cannot already be in D history")
        if self.estimated_input_tokens > self.input_budget_tokens:
            raise ValueError("prompt exceeds candidate input budget")
        if self.input_budget_tokens + self.output_budget_tokens > self.context_window_tokens:
            raise ValueError("candidate budgets exceed context window")
        return self

    @property
    def logical_prefix_digest(self) -> str:
        # E/F and per-turn bookkeeping do not enter the stable A+B+C+D digest.
        # Exact provider wire-prefix caching remains an adapter responsibility.
        return digest({
            "lineage": self.lineage.model_dump(mode="json"),
            "A": self.system_text,
            "B": [tool.model_dump(mode="json") for tool in self.tools],
            "C": self.stable_catalog_text,
            "D": [(turn.user_text, turn.assistant_text) for turn in self.history],
        })
