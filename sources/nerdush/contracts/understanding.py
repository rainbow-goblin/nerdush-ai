"""Understanding-only metadata and adaptive output; no execution authority."""

from __future__ import annotations

from typing import Literal, Protocol, Self
from pydantic import model_validator

from .base import Digest, FrozenValue, Identifier, JsonObject, Positive, Probability, Text, unique
from .evidence import EvidenceRequirement
from .identity import Scope, TargetRef
from .input import TurnInput
from .intent import ActionRequest, IntentResolution
from .linguistics import UDAnalysis
from .memory import MemorySnapshot
from .policy import ConsultationLevel, OutputPolicy


class SlotSemantics(FrozenValue):
    """Optional x-nerdush-slot annotation in a registered input property schema."""
    kind: Literal["text", "asset_ref", "asset_selector"] = "text"
    entity_type: Identifier | None = None
    max_tokens: Positive = 1

    @model_validator(mode="after")
    def protected_identity_is_atomic(self) -> Self:
        if self.kind != "text" and self.max_tokens != 1:
            raise ValueError("canonical identity slots consume exactly one protected marker")
        if self.kind == "text" and self.entity_type is not None:
            raise ValueError("entity type belongs only to guarded identity slots")
        return self


class LemmaOverride(FrozenValue):
    surface: Text
    lemma: Text


class LanguageModel(FrozenValue):
    language: Identifier
    package: Identifier
    processors: Text
    warmup_phrases: tuple[Text, ...]
    lemma_overrides: tuple[LemmaOverride, ...] = ()

    @model_validator(mode="after")
    def complete(self) -> Self:
        if not {"tokenize", "pos", "lemma", "depparse"} <= set(self.processors.split(",")):
            raise ValueError("full Stanza UD processors are mandatory")
        if not self.warmup_phrases:
            raise ValueError("each language needs startup warm-up phrases")
        unique(tuple(o.surface for o in self.lemma_overrides), "lemma overrides")
        if any(o.surface != o.surface.lower() for o in self.lemma_overrides):
            raise ValueError("lemma override keys must be lowercase")
        return self


class LinguisticSettings(FrozenValue):
    revision: Identifier
    stanza_version: Identifier
    resources_version: Identifier
    torch_threads: Positive
    torch_interop_threads: Positive
    language_confidence_floor: Probability
    adaptive_confidence_floor: Probability
    adaptive_timeout_seconds: Positive
    languages: tuple[LanguageModel, ...]

    @model_validator(mode="after")
    def valid_languages(self) -> Self:
        if not self.languages:
            raise ValueError("linguistic languages must not be empty")
        unique(tuple(v.language for v in self.languages), "linguistic languages")
        return self


class EntityAlias(FrozenValue):
    alias: Text
    target: TargetRef


class EntitySnapshot(FrozenValue):
    scope: Scope
    revision: Identifier
    aliases: tuple[EntityAlias, ...]

    @model_validator(mode="after")
    def coherent(self) -> Self:
        unique(tuple((a.alias.casefold(), a.target.target_id) for a in self.aliases), "entity aliases")
        targets: dict[str, TargetRef] = {}
        for item in self.aliases:
            if item.target.target_id in targets and targets[item.target.target_id] != item.target:
                raise ValueError("one canonical identity has conflicting definitions")
            targets[item.target.target_id] = item.target
        return self


class ExplicitUnderstanding(FrozenValue):
    """Trusted intake directives, not model guesses or quoted content."""
    output: OutputPolicy | None = None
    consultation: ConsultationLevel | None = None
    targets: tuple[TargetRef, ...] = ()
    obligations: tuple[EvidenceRequirement, ...] = ()


class InformationNeed(FrozenValue):
    target_id: Identifier
    data_path: Identifier


class AdaptiveMeaning(FrozenValue):
    schema_id: Literal["nerdush.adaptive-meaning/v1"] = "nerdush.adaptive-meaning/v1"
    status: Literal["resolved", "ambiguous", "unsupported"]
    kind: Literal["conversation", "action", "query", "investigation", "consultation",
                  "provenance", "clarification", "unknown"]
    objective: Text
    confidence: Probability
    target_ids: tuple[Identifier, ...] = ()
    actions: tuple[ActionRequest, ...] = ()
    information_needs: tuple[InformationNeed, ...] = ()
    unresolved_mentions: tuple[Text, ...] = ()
    follow_up: Literal["standalone", "continue", "refine"] = "standalone"
    consultation: ConsultationLevel | None = None
    output: OutputPolicy

    @model_validator(mode="after")
    def coherent(self) -> Self:
        unique(self.target_ids, "adaptive targets")
        unique(self.information_needs, "adaptive information needs")
        if self.status == "resolved" and (self.kind == "unknown" or self.unresolved_mentions):
            raise ValueError("unresolved meaning cannot claim resolved status")
        if self.kind == "action" and self.status == "resolved" and not self.actions:
            raise ValueError("adaptive action must name a registered action request")
        if self.kind != "action" and self.actions:
            raise ValueError("only action meaning may carry action requests")
        return self


class UnderstandingRequest(FrozenValue):
    turn: TurnInput
    memory: MemorySnapshot
    analysis: UDAnalysis | None
    prior_intent: IntentResolution | None
    mentioned_targets: tuple[TargetRef, ...]
    follow_up_signals: tuple[Identifier, ...]
    candidates: tuple[ActionRequest, ...]
    normative_obligations: tuple[EvidenceRequirement, ...]
    pending_data_paths: tuple[Identifier, ...]
    allowed_targets: tuple[TargetRef, ...]
    action_schemas: tuple[JsonObject, ...]
    ud_blocked_actions: tuple[Identifier, ...]
    data_paths: tuple[Identifier, ...]
    explicit: ExplicitUnderstanding


class UnderstandingPrompt(FrozenValue):
    system: Text
    request: UnderstandingRequest
    response_schema: JsonObject
    tools: tuple[()] = ()


class StructuredUnderstandingClient(Protocol):
    async def complete_understanding(self, prompt: UnderstandingPrompt) -> str: ...


class AdaptiveUnderstandingPort(Protocol):
    async def understand_request(self, request: UnderstandingRequest) -> AdaptiveMeaning: ...


class CompiledRule(FrozenValue):
    rule_id: Identifier
    dataset_id: Identifier
    language: Identifier
    source_text: Text
    protected_text: Text
    grammar_frame: JsonObject


class CompiledUnderstandingCatalog(FrozenValue):
    schema_id: Literal["nerdush.compiled-understanding/v1"] = "nerdush.compiled-understanding/v1"
    compiler_revision: Literal["nerdush-understanding-compiler/v1"] = "nerdush-understanding-compiler/v1"
    input_fingerprint: Digest
    parser_revision: Identifier
    languages: tuple[Identifier, ...]
    rules: tuple[CompiledRule, ...]

    @model_validator(mode="after")
    def complete(self) -> Self:
        unique(self.languages, "compiled languages")
        unique(tuple(r.rule_id for r in self.rules), "compiled rules")
        if not self.languages or set(self.languages) != {r.language for r in self.rules}:
            raise ValueError("compiled understanding catalog must cover every language")
        return self


class UnderstandingResult(FrozenValue):
    analysis: UDAnalysis | None
    intent: IntentResolution
    adaptive_used: bool
