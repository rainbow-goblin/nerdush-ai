"""Portable capability contributions; declarations, not executable adapters."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import field_validator, model_validator

from .base import (Digest, FrozenValue, Identifier, JsonObject, NonNegative, Positive, Text,
                   canonical_json, strict_json, unique)
from .policy import Engine


class CatalogBuildPolicy(FrozenValue):
    code_revision: Identifier
    linguistic_revision: Identifier
    required_languages: tuple[Identifier, ...]
    grammar_schema: Literal["nerdush-ud-grammar-frame/v5"] = "nerdush-ud-grammar-frame/v5"

    @model_validator(mode="after")
    def languages(self) -> Self:
        if not self.required_languages:
            raise ValueError("catalog must declare its supported NLP languages")
        unique(self.required_languages, "catalog languages")
        return self


class SchemaSpec(FrozenValue):
    schema_ref: Identifier
    document: JsonObject


class PermissionSpec(FrozenValue):
    permission_id: Identifier
    effect: Literal["read", "mutate"]
    description: Text


class RetryPolicySpec(FrozenValue):
    policy_id: Identifier
    max_attempts: Positive
    initial_backoff_ms: NonNegative
    max_backoff_ms: NonNegative
    retryable_codes: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def bounded(self) -> Self:
        unique(self.retryable_codes, "retryable codes")
        if self.max_backoff_ms < self.initial_backoff_ms:
            raise ValueError("retry backoff bounds are inverted")
        if self.max_attempts > 1 and not self.retryable_codes:
            raise ValueError("retries require explicit retryable error codes")
        return self


class FreshnessPolicySpec(FrozenValue):
    policy_id: Identifier
    max_age_seconds: Positive
    cacheable: bool


class HandlerSpec(FrozenValue):
    handler_id: Identifier
    kind: Literal["tool", "function", "retrieval"]
    input_schema: Identifier
    output_schema: Identifier
    revision: Identifier


class ToolSpec(FrozenValue):
    tool_id: Identifier
    description: Text
    handler_id: Identifier
    input_schema: Identifier
    output_schema: Identifier
    permission_ids: tuple[Identifier, ...]
    effect: Literal["read", "mutate"]
    idempotent: bool
    retry_policy_id: Identifier
    timeout_ms: Positive
    resource_lane: Identifier
    model_visible: bool = False
    model_engines: tuple[Engine, ...] = ()
    internal_tools: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def explicit_authority(self) -> Self:
        for name in ("permission_ids", "model_engines", "internal_tools"):
            unique(getattr(self, name), name)
        if not self.permission_ids:
            raise ValueError("tool permissions must be explicit")
        if self.model_visible != bool(self.model_engines):
            raise ValueError("model visibility requires an explicit engine surface")
        if set(self.model_engines) & {"conversation", "clarification", "provenance"}:
            raise ValueError("non-executing engines cannot receive infrastructure tools")
        if self.tool_id in self.internal_tools:
            raise ValueError("tool cannot depend on itself")
        return self


class DataTypeSpec(FrozenValue):
    type_id: Identifier
    schema_ref: Identifier


class DataPathSpec(FrozenValue):
    path_id: Identifier
    type_id: Identifier
    freshness_policy_id: Identifier
    scope: Literal["entity", "collection"]


class CollectorSpec(FrozenValue):
    collector_id: Identifier
    tool_id: Identifier
    data_paths: tuple[Identifier, ...]

    @model_validator(mode="after")
    def outputs(self) -> Self:
        if not self.data_paths:
            raise ValueError("collector must declare its data paths")
        unique(self.data_paths, "collector paths")
        return self


class FunctionSpec(FrozenValue):
    function_id: Identifier
    kind: Literal["function", "reducer", "renderer"]
    handler_id: Identifier
    input_schema: Identifier
    output_schema: Identifier


class ActionArgument(FrozenValue):
    """Typed argument source, not executable template text or Python expressions."""

    argument: Identifier
    source: Literal["slot", "step", "literal"]
    slot: Identifier | None = None
    step_id: Identifier | None = None
    path: tuple[str | int, ...] = ()
    literal_json: str | None = None

    @field_validator("literal_json")
    @classmethod
    def canonical_literal(cls, value: str | None) -> str | None:
        return None if value is None else canonical_json(strict_json(value))

    @model_validator(mode="after")
    def one_source(self) -> Self:
        actual = (self.slot is not None, self.step_id is not None, self.literal_json is not None)
        expected = {"slot": (True, False, False), "step": (False, True, False), "literal": (False, False, True)}
        if actual != expected[self.source] or (self.source == "literal" and self.path):
            raise ValueError("action argument must identify exactly its declared source")
        if any(isinstance(item, int) and item < 0 for item in self.path):
            raise ValueError("argument array indices must be nonnegative")
        return self


class ActionStepSpec(FrozenValue):
    step_id: Identifier
    kind: Literal["tool", "collector", "function", "reducer", "renderer", "action"]
    binding_id: Identifier
    arguments: tuple[ActionArgument, ...] = ()
    depends_on: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def references(self) -> Self:
        unique(tuple(a.argument for a in self.arguments), "action arguments")
        unique(self.depends_on, "action step dependencies")
        if self.step_id in self.depends_on:
            raise ValueError("action step cannot depend on itself")
        if any(a.step_id not in self.depends_on for a in self.arguments if a.source == "step"):
            raise ValueError("step argument needs an explicit dependency")
        return self


class ActionSpec(FrozenValue):
    action_id: Identifier
    description: Text
    input_schema: Identifier
    output_schema: Identifier
    steps: tuple[ActionStepSpec, ...]
    result_step: Identifier
    data_paths: tuple[Identifier, ...] = ()
    nlp_enabled: bool = True

    @model_validator(mode="after")
    def acyclic_steps(self) -> Self:
        unique(self.data_paths, "action data paths")
        seen = set()
        for step in self.steps:
            if step.step_id in seen or not set(step.depends_on) <= seen:
                raise ValueError("action steps must be unique and topologically ordered")
            seen.add(step.step_id)
        if not seen or self.result_step not in seen:
            raise ValueError("action requires a known result step")
        return self


class NlpPhrasePolicy(FrozenValue):
    """Reviewed source-level controls retained through catalog compilation."""

    text: Text
    allow_short_anchor: bool = False
    match_scope: Literal["full_clause", "full_utterance"] = "full_utterance"


class NlpDatasetSpec(FrozenValue):
    dataset_id: Identifier
    group_id: Identifier
    language: Identifier
    kind: Literal["action", "evidence"]
    action_id: Identifier | None = None
    slot_schema: Identifier | None = None
    data_paths: tuple[Identifier, ...] = ()
    phrases: tuple[Text, ...]
    phrase_policies: tuple[NlpPhrasePolicy, ...] = ()
    source_digest: Digest | None = None

    @model_validator(mode="after")
    def output_kind(self) -> Self:
        if not self.phrases:
            raise ValueError("NLP dataset must not be empty")
        unique(self.phrases, "NLP phrases")
        if (self.phrase_policies
                and tuple(item.text for item in self.phrase_policies) != self.phrases):
            raise ValueError("NLP phrase policies must cover phrases in source order")
        unique(self.data_paths, "NLP evidence paths")
        if (self.kind == "action") != (self.action_id is not None):
            raise ValueError("action dataset requires an action; evidence dataset does not select one")
        if self.kind == "action" and self.slot_schema is not None:
            raise ValueError("action datasets inherit the registered action input schema")
        if self.kind == "evidence" and not self.data_paths:
            raise ValueError("evidence dataset needs compiled evidence outputs")
        return self


class RagCollectionSpec(FrozenValue):
    collection_id: Identifier
    description: Text
    handler_id: Identifier
    input_schema: Identifier
    output_schema: Identifier
    authority: Literal["documentation", "historical_record", "style_only"]
    trust: Literal["untrusted_data"] = "untrusted_data"
    permission_ids: tuple[Identifier, ...]
    freshness_policy_id: Identifier
    retry_policy_id: Identifier
    timeout_ms: Positive

    @model_validator(mode="after")
    def explicit_permissions(self) -> Self:
        if not self.permission_ids:
            raise ValueError("RAG collection needs explicit access permissions")
        unique(self.permission_ids, "RAG permissions")
        return self


class CapabilityResources(FrozenValue):
    capability_id: Identifier
    revision: Identifier
    engines: tuple[Engine, ...]
    requires: tuple[Identifier, ...] = ()
    schemas: tuple[SchemaSpec, ...] = ()
    handlers: tuple[HandlerSpec, ...] = ()
    permissions: tuple[PermissionSpec, ...] = ()
    retries: tuple[RetryPolicySpec, ...] = ()
    freshness: tuple[FreshnessPolicySpec, ...] = ()
    tools: tuple[ToolSpec, ...] = ()
    data_types: tuple[DataTypeSpec, ...] = ()
    data_paths: tuple[DataPathSpec, ...] = ()
    collectors: tuple[CollectorSpec, ...] = ()
    functions: tuple[FunctionSpec, ...] = ()
    actions: tuple[ActionSpec, ...] = ()
    datasets: tuple[NlpDatasetSpec, ...] = ()
    rag_collections: tuple[RagCollectionSpec, ...] = ()

    @model_validator(mode="after")
    def identity(self) -> Self:
        unique(self.engines, "capability engines")
        unique(self.requires, "capability dependencies")
        if not self.engines or self.capability_id in self.requires:
            raise ValueError("capability needs engines and cannot depend on itself")
        return self
