from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from nerdush.config import NlpRoutingSettings
from nerdush.routing.grammar_frames import (
    GRAMMAR_FRAME_SCHEMA,
    GRAMMAR_FRAME_SCHEMA_V4,
    GrammarFrameMatcher,
    slot_surrogate,
)
from nerdush.routing.linguistic_backend import StanzaHebrewBackend

logger = logging.getLogger(__name__)


class LinguisticBackendUnavailable(RuntimeError):
    """The language backend required for deterministic routing is not usable."""



_HEBREW_RE = re.compile(r"[\u0590-\u05ff]")
_CYRILLIC_RE = re.compile(r"[\u0400-\u052f]")
_GUARDED_SLOT_TYPES = frozenset({"asset_ref"})
_GRAMMAR_ASSET_MODES = frozenset({"grammar_v3", "grammar_v4"})

SlotValidator = Callable[[str], Awaitable[bool]]
AssetReferenceResolver = Callable[[str], Awaitable[Mapping[str, Any]]]


@dataclass(frozen=True, slots=True)
class CompiledRule:
    rule_id: str
    path_id: str
    destination: str
    language: str
    priority: int
    source: str
    source_priority: int
    action_priority: int
    phrase_priority: int
    pattern: tuple[dict[str, Any], ...]
    evidence_profile: str
    tool_group: str
    delegation_policy: str
    policy: dict[str, Any]
    action_id: str = ""
    slot_bindings: dict[str, dict[str, Any]] | None = None
    grammar_frame: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class _RouteCandidate:
    rule: CompiledRule
    start: int
    end: int
    alignments: tuple[int, ...] = ()
    slots: dict[str, str] | None = None
    match_kind: str = "linear"
    guarded_slot_count: int = 0
    lexical_anchor_count: int = 0
    semantic_anchor_count: int = 0


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """Content-free decision emitted by the deterministic NLP router."""

    path_id: str = "fallback_conversation"
    path_map_version: str = "nlp-v1"
    destination: str = "conversation"
    similarity: float | None = None
    second_best_similarity: float | None = None
    decision_margin: float | None = None
    matched_record_ids: tuple[str, ...] = ()
    evidence_profile: str = "none"
    tool_group: str = "none"
    delegation_policy: str = "disallowed"
    hard_override: str = ""
    decision_status: str = "fallback"
    reason: str = "no_pattern_matched"
    language: str = "xx"
    language_confidence: float | None = None
    route_plan: tuple[dict[str, object], ...] = ()
    policy: dict[str, object] | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "path_id": self.path_id,
            "path_map_version": self.path_map_version,
            "destination": self.destination,
            "similarity": self.similarity,
            "second_best_similarity": self.second_best_similarity,
            "decision_margin": self.decision_margin,
            "matched_record_ids": list(self.matched_record_ids),
            "evidence_profile": self.evidence_profile,
            "tool_group": self.tool_group,
            "delegation_policy": self.delegation_policy,
            "hard_override": self.hard_override,
            "decision_status": self.decision_status,
            "reason": self.reason,
            "language": self.language,
            "language_confidence": self.language_confidence,
            "route_plan": list(self.route_plan),
            "policy": dict(self.policy or {}),
        }


class NlpRouter:
    """Versioned, dataset-compiled multilingual routing without RedisSearch."""

    def __init__(
        self,
        settings: NlpRoutingSettings,
        *,
        compiled_rules_file: Path | None = None,
        slot_validators: Mapping[str, SlotValidator] | None = None,
        asset_reference_resolver: AssetReferenceResolver | None = None,
    ) -> None:
        self.settings = settings
        self.compiled_rules_file = compiled_rules_file or (
            Path(__file__).resolve().parents[2]
            / settings.selected_compiled_rules_file
        )
        self._rules: dict[str, CompiledRule] | None = None
        self._actions: dict[str, dict[str, Any]] | None = None
        self._matchers: dict[str, object] = {}
        self._grammar_matchers: dict[str, GrammarFrameMatcher] = {}
        self._nlp_by_language: dict[str, object] = {}
        self._nlp_locks: dict[str, asyncio.Lock] = {}
        self._hebrew_stanza: StanzaHebrewBackend | None = None
        self._hebrew_lock = asyncio.Lock()
        self._detector = None
        self._slot_validators = dict(slot_validators or {})
        self._asset_reference_resolver = asset_reference_resolver
        self._asset_index_unavailable_logged = False

    @staticmethod
    def _text(value: object) -> str:
        return str(value).strip()

    def _load_rules(self) -> dict[str, CompiledRule]:
        if self._rules is not None:
            return self._rules
        if not self.compiled_rules_file.is_file():
            logger.warning(
                "NLP routing rules file is unavailable path=%s",
                self.compiled_rules_file,
            )
            self._rules = {}
            return self._rules
        raw = yaml.safe_load(self.compiled_rules_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError("Compiled NLP routing rules must be a mapping")
        if self._text(raw.get("rules_version")) != self.settings.rules_version:
            raise RuntimeError("Compiled NLP rules version does not match config")
        compiler = raw.get("compiler")
        compiler = compiler if isinstance(compiler, Mapping) else {}
        if self.settings.matcher_mode == "grammar_v4":
            if self._text(compiler.get("matcher_mode")) != "grammar_v4":
                raise RuntimeError("Compiled NLP catalog is not a grammar_v4 artifact")
            if self._text(compiler.get("grammar_frame_schema")) != GRAMMAR_FRAME_SCHEMA_V4:
                raise RuntimeError("Compiled NLP frame schema does not match grammar_v4")
        actions: dict[str, dict[str, Any]] = {}
        for raw_action in raw.get("actions", []):
            if not isinstance(raw_action, dict):
                raise TypeError("Compiled NLP action must be a mapping")
            action_id = self._text(raw_action.get("action_id"))
            if not action_id or action_id in actions:
                raise RuntimeError("Compiled NLP action id is missing or duplicated")
            actions[action_id] = dict(raw_action)
        rules: dict[str, CompiledRule] = {}
        for item in raw.get("rules", []):
            if not isinstance(item, dict):
                raise TypeError("Compiled NLP rule must be a mapping")
            rule_id = self._text(item.get("rule_id"))
            path_id = self._text(item.get("path_id"))
            destination = self._text(item.get("destination"))
            language = self._text(item.get("language")).lower()
            pattern = item.get("pattern")
            if (
                not rule_id
                or rule_id in rules
                or not path_id
                or not destination
                or not language
                or not isinstance(pattern, list)
                or not pattern
                or not all(isinstance(token, dict) for token in pattern)
            ):
                raise RuntimeError(f"Invalid compiled NLP rule: {rule_id or '<missing>'}")
            rules[rule_id] = CompiledRule(
                rule_id=rule_id,
                path_id=path_id,
                destination=destination,
                language=language,
                priority=int(item.get("priority", 0)),
                source=self._text(item.get("source")) or "legacy",
                source_priority=int(item.get("source_priority", 0)),
                action_priority=int(item.get("action_priority", item.get("priority", 0))),
                phrase_priority=int(item.get("phrase_priority", 0)),
                pattern=tuple(dict(token) for token in pattern),
                evidence_profile=self._text(item.get("evidence_profile")) or "none",
                tool_group=self._text(item.get("tool_group")) or "none",
                delegation_policy=self._text(item.get("delegation_policy")) or "disallowed",
                policy=(
                    dict(item.get("policy"))
                    if isinstance(item.get("policy"), dict)
                    else {}
                ),
                action_id=self._text(item.get("action_id") or ""),
                slot_bindings=(
                    {
                        str(name): dict(binding)
                        for name, binding in item.get("slot_bindings", {}).items()
                        if isinstance(binding, dict)
                    }
                    if isinstance(item.get("slot_bindings"), dict)
                    else {}
                ),
                grammar_frame=(
                    dict(item.get("grammar_frame"))
                    if isinstance(item.get("grammar_frame"), dict)
                    else None
                ),
            )
            frame = rules[rule_id].grammar_frame
            expected_frame_schema = (
                GRAMMAR_FRAME_SCHEMA_V4
                if self.settings.matcher_mode == "grammar_v4"
                else GRAMMAR_FRAME_SCHEMA
            )
            if (
                frame is not None
                and self._text(frame.get("schema")) != expected_frame_schema
            ):
                raise RuntimeError(f"Unsupported UD grammar frame schema: {rule_id}")
            if rules[rule_id].action_id and rules[rule_id].action_id not in actions:
                raise RuntimeError(f"Compiled NLP rule references an unknown action: {rule_id}")
        self._actions = actions
        self._rules = rules
        return rules

    def action_definitions(self) -> dict[str, dict[str, Any]]:
        """Return an isolated copy of the compiled, reviewed action catalogue."""

        self._load_rules()
        return {
            action_id: dict(action)
            for action_id, action in (self._actions or {}).items()
        }

    def _language_detector(self):
        if self._detector is not None:
            return self._detector
        try:
            from langdetect import DetectorFactory, detect_langs

            # langdetect is probabilistic by default; a fixed seed makes routing
            # reproducible across processes for identical input.
            DetectorFactory.seed = 0
            detector = detect_langs
        except Exception as exc:  # noqa: BLE001 - deterministic script fallback
            logger.warning("NLP language detector unavailable error_type=%s", type(exc).__name__)
            detector = False
        self._detector = detector
        return detector

    def detect_language(self, text: str) -> tuple[str, float | None]:
        # Script gates make short Hebrew and Cyrillic operational requests
        # deterministic even when a statistical detector has low confidence.
        if _HEBREW_RE.search(text):
            return "he", 1.0
        if _CYRILLIC_RE.search(text):
            return "ru", 1.0
        detector = self._language_detector()
        if detector:
            candidates = detector(text)
            if candidates:
                candidate = candidates[0]
                language = self._text(getattr(candidate, "lang", "xx")).lower()
                try:
                    confidence = round(float(getattr(candidate, "prob", None)), 6)
                except (TypeError, ValueError):
                    confidence = None
                if (
                    language in self.settings.supported_languages
                    and (
                        confidence is None
                        or confidence >= self.settings.language_confidence_threshold
                    )
                ):
                    return language, confidence
        return "en" if text.strip() else "xx", None

    def _nlp_for(self, language: str):
        existing = self._nlp_by_language.get(language)
        if existing is not None:
            return existing
        import spacy

        if language == "he":
            # Stanza supplies Hebrew morphology. SpaCy remains only the stable
            # Matcher representation shared with the other languages.
            nlp = spacy.blank("he")
        else:
            model_name = self.settings.language_models.get(language, "")
            if not model_name:
                raise RuntimeError(f"full_nlp_model_not_configured:{language}")
            try:
                nlp = spacy.load(model_name)
            except Exception as exc:
                raise RuntimeError(
                    f"full_nlp_model_unavailable:{language}:{model_name}"
                ) from exc
        self._nlp_by_language[language] = nlp
        return nlp

    def _stanza_backend(self) -> StanzaHebrewBackend:
        if self._hebrew_stanza is None:
            # Compilation threads settings.lemma_overrides["he"] into the
            # StanzaHebrewBackend it builds (see nlp_compile.py). This runtime
            # instance must receive the same table, or every rule that relies
            # on an overridden Hebrew lemma stops matching the moment it hits
            # production while still passing the compiler's own checks.
            self._hebrew_stanza = StanzaHebrewBackend(
                model_dir=self.settings.hebrew_model_dir,
                package=self.settings.hebrew_model_package,
                processors=self.settings.hebrew_runtime_processors,
                use_gpu=self.settings.hebrew_use_gpu,
                lemma_overrides=dict(self.settings.lemma_overrides.get("he") or {}),
            )
        return self._hebrew_stanza

    async def _stanza_doc(self, text: str, nlp):
        """Create a SpaCy Matcher document from canonical Stanza annotations."""

        started = time.perf_counter()
        backend = await asyncio.to_thread(self._stanza_backend)
        async with self._hebrew_lock:
            analysis = await asyncio.to_thread(backend.analyze, text)
        from spacy.tokens import Doc

        logger.info(
            "STANZA_HEBREW_ANALYSIS %s",
            json.dumps(
                {
                    "backend": analysis.backend,
                    "model": analysis.model,
                    "processors": analysis.processors,
                    "token_count": len(analysis.tokens),
                    "latency_ms": round((time.perf_counter() - started) * 1000, 3),
                },
                sort_keys=True,
            ),
        )
        return Doc(
            nlp.vocab,
            words=[token.text for token in analysis.tokens],
            spaces=[token.space_after for token in analysis.tokens],
            lemmas=[token.lemma for token in analysis.tokens],
            pos=[token.upos for token in analysis.tokens],
            morphs=[token.feats for token in analysis.tokens],
            heads=[
                index if token.head == 0 else token.head - 1
                for index, token in enumerate(analysis.tokens)
            ],
            deps=[
                token.deprel or ("root" if token.head == 0 else "dep")
                for token in analysis.tokens
            ],
        )

    def _apply_runtime_lemma_overrides(self, language: str, doc):
        """Pin the same lemmas the compiler used, on the same surface forms."""

        overrides = dict(self.settings.lemma_overrides.get(language) or {})
        if not overrides:
            return doc
        for token in doc:
            pinned = overrides.get(token.text.lower())
            if pinned:
                token.lemma_ = pinned
        return doc

    async def _document_for(self, language: str, text: str, nlp):
        if language != "he":
            lock = self._nlp_locks.setdefault(language, asyncio.Lock())
            async with lock:
                document = await asyncio.to_thread(nlp, text)
            return self._apply_runtime_lemma_overrides(language, document)
        try:
            # StanzaHebrewBackend.analyze() already pins overrides (see
            # _stanza_backend) before the Doc is built, so the Hebrew branch
            # does not call _apply_runtime_lemma_overrides again here.
            return await self._stanza_doc(text, nlp)
        except Exception as exc:
            # A blank SpaCy pipeline fills no lemmas, so every LEMMA pattern
            # silently returns zero matches instead of raising. Falling back to
            # it makes a total backend outage indistinguishable from a user
            # asking something unrelated. Fail loudly instead.
            logger.error(
                "STANZA_HEBREW_ANALYSIS_FAILED error_type=%s",
                type(exc).__name__,
            )
            raise LinguisticBackendUnavailable(
                f"stanza_hebrew_backend_unavailable:{type(exc).__name__}"
            ) from exc

    def _matcher_for(self, language: str):
        if language in self._matchers:
            return self._matchers[language]
        legacy_rules = [
            rule
            for rule in self._load_rules().values()
            if rule.language == language
            and (
                self.settings.matcher_mode == "linear"
                or rule.grammar_frame is None
            )
        ]
        if not legacy_rules:
            self._matchers[language] = None
            return None
        from spacy.matcher import Matcher

        nlp = self._nlp_for(language)
        matcher = Matcher(nlp.vocab, validate=True)
        for rule in legacy_rules:
            # Newly compiled rules are routed by their normative UD frame.
            # Matcher remains a compatibility path for pre-v4/manual artifacts.
            matcher.add(rule.rule_id, [list(rule.pattern)])
        self._matchers[language] = matcher
        return matcher

    def _grammar_matcher_for(self, language: str) -> GrammarFrameMatcher:
        existing = self._grammar_matchers.get(language)
        if existing is not None:
            return existing
        matcher = GrammarFrameMatcher(
            {
                rule.rule_id: rule.grammar_frame
                for rule in self._load_rules().values()
                if rule.language == language and rule.grammar_frame is not None
            },
            expected_schema=(
                GRAMMAR_FRAME_SCHEMA_V4
                if self.settings.matcher_mode == "grammar_v4"
                else None
            ),
        )
        self._grammar_matchers[language] = matcher
        return matcher

    @staticmethod
    def _slot_types(rule: CompiledRule) -> dict[str, str]:
        slot_types = {
            str(name): str(binding.get("type"))
            for name, binding in (rule.slot_bindings or {}).items()
            if binding.get("type")
        }
        frame = rule.grammar_frame or {}
        raw_nodes = frame.get("nodes")
        if isinstance(raw_nodes, list):
            slot_types.update(
                {
                    str(node.get("slot")): str(node.get("slot_type"))
                    for node in raw_nodes
                    if isinstance(node, Mapping)
                    and node.get("kind") == "slot"
                    and node.get("slot")
                    and node.get("slot_type")
                }
            )
        return slot_types

    def _guarded_slot_types(self) -> frozenset[str]:
        """Return slot types that must be proven before route selection."""

        if self.settings.matcher_mode == "grammar_v4":
            return _GUARDED_SLOT_TYPES | {"asset_selector"}
        return _GUARDED_SLOT_TYPES

    @staticmethod
    def _normalize_asset_selector(value: str) -> str:
        return re.sub(r"\s*\.\s*", ".", value.strip().casefold())

    async def _candidate_slots_are_valid(
        self,
        candidate: _RouteCandidate,
        cache: dict[tuple[str, str], bool],
        preverified_asset_values: frozenset[str] = frozenset(),
    ) -> bool:
        """Apply deterministic type guards before a route can be selected.

        A grammar slot describes a syntactic position, not the identity of the
        token occupying it.  In particular, ``asset_ref`` must never mean
        "any non-punctuation token".  The injected validator performs an exact
        lookup against the normalized identity index without invoking an LLM
        or an infrastructure tool.
        """

        slots = candidate.slots or {}
        guarded_slot_types = self._guarded_slot_types()
        for name, slot_type in self._slot_types(candidate.rule).items():
            if slot_type not in guarded_slot_types:
                continue
            value = str(slots.get(name) or "").strip()
            if slot_type == "asset_selector":
                canonical = self._normalize_asset_selector(value)
                if canonical not in self.settings.asset_selector_allowlist:
                    return False
                slots[name] = canonical
                continue
            if (
                slot_type == "asset_ref"
                and value.rstrip(".").casefold() in preverified_asset_values
            ):
                continue
            validator = self._slot_validators.get(slot_type)
            if not value or validator is None:
                return False
            key = (slot_type, value.casefold())
            if key not in cache:
                try:
                    cache[key] = bool(await validator(value))
                except Exception as exc:  # noqa: BLE001 - slot guards fail closed
                    logger.warning(
                        "NLP slot validation unavailable slot_type=%s error_type=%s",
                        slot_type,
                        type(exc).__name__,
                    )
                    cache[key] = False
            if not cache[key]:
                return False
        return True

    @staticmethod
    def _prepare_asset_text(
        user_text: str,
        resolution: Mapping[str, Any],
    ) -> tuple[str, list[dict[str, Any]]]:
        references = [
            dict(item)
            for item in resolution.get("references", [])
            if isinstance(item, Mapping)
            and item.get("status") in {"unique", "ambiguous"}
            and isinstance(item.get("start"), int)
            and isinstance(item.get("end"), int)
            and 0 <= int(item["start"]) < int(item["end"]) <= len(user_text)
        ]
        references.sort(key=lambda item: (int(item["start"]), int(item["end"])))
        non_overlapping: list[dict[str, Any]] = []
        previous_end = -1
        for item in references:
            if int(item["start"]) < previous_end:
                continue
            non_overlapping.append(item)
            previous_end = int(item["end"])
        normalized = user_text
        marker = slot_surrogate("asset_ref", 0)
        for item in reversed(non_overlapping):
            start, end = int(item["start"]), int(item["end"])
            normalized = normalized[:start] + marker + normalized[end:]
        return normalized, non_overlapping

    @staticmethod
    def _fixed_asset_slots(
        doc: object,
        references: list[dict[str, Any]],
        slot_names: frozenset[str],
    ) -> tuple[dict[str, dict[int, str]], frozenset[str]]:
        marker = slot_surrogate("asset_ref", 0).casefold()
        marker_positions = [
            int(getattr(token, "i", index))
            for index, token in enumerate(doc)
            if str(getattr(token, "text", "")).casefold() == marker
        ]
        if len(marker_positions) != len(references):
            return {}, frozenset()
        values = [str(item.get("text") or "").strip() for item in references]
        positions = dict(zip(marker_positions, values))
        return (
            {name: dict(positions) for name in slot_names},
            frozenset(value.rstrip(".").casefold() for value in values if value),
        )

    def _catalog_requires_guarded_slot(self, slot_type: str) -> bool:
        return any(
            slot_type in self._slot_types(rule).values()
            for rule in self._load_rules().values()
        )

    async def initialize(self) -> None:
        """Load and validate compiled routing rules before accepting requests."""

        if not self.settings.enabled:
            return
        if self.settings.compile_on_startup:
            logger.info(
                "NLP_LINGUISTIC_BACKENDS_PREPARING rules_version=%s",
                self.settings.rules_version,
            )
            await self.prepare_linguistic_backends()
            logger.info(
                "NLP_LINGUISTIC_BACKENDS_READY rules_version=%s",
                self.settings.rules_version,
            )
            from nerdush.routing.nlp_compile import compile_action_catalog

            root = Path(__file__).resolve().parents[2]

            def configured(value: str) -> Path:
                path = Path(value)
                return path if path.is_absolute() else root / path

            try:
                compile_action_catalog(
                    configured(self.settings.datasets_dir),
                    configured(self.settings.actions_dir),
                    configured(self.settings.selected_compiled_rules_file),
                    tool_catalog_file=configured(self.settings.tool_catalog_file),
                    report_file=configured(
                        self.settings.selected_compilation_report_file
                    ),
                    settings=self.settings,
                )
                self._rules = None
                self._actions = None
                self._matchers.clear()
                self._grammar_matchers.clear()
                logger.info(
                    "NLP_ACTION_CATALOG_COMPILED rules_version=%s",
                    self.settings.rules_version,
                )
            except Exception as exc:
                logger.exception(
                    "NLP_ACTION_CATALOG_COMPILATION_FAILED error_type=%s",
                    type(exc).__name__,
                )
                if self.settings.fail_on_compile_error:
                    raise
        if self._catalog_requires_guarded_slot("asset_ref"):
            if "asset_ref" not in self._slot_validators:
                raise RuntimeError("nlp_asset_ref_validator_not_configured")
            if (
                self.settings.matcher_mode in _GRAMMAR_ASSET_MODES
                and self._asset_reference_resolver is None
            ):
                raise RuntimeError("nlp_asset_reference_resolver_not_configured")
            if self.settings.matcher_mode in _GRAMMAR_ASSET_MODES:
                identity_state = await self._asset_reference_resolver("")
                identity_unavailable = (
                    identity_state.get("status") == "unavailable"
                    or int(identity_state.get("authoritative_host_count", 0)) < 1
                )
                if identity_unavailable:
                    logger.error(
                        "NLP_IDENTITY_INDEX_STARTUP_UNAVAILABLE policy=%s",
                        self.settings.identity_index_startup_policy,
                    )
                    if self.settings.identity_index_startup_policy == "fail":
                        raise RuntimeError("nlp_identity_index_startup_unavailable")
        for language in sorted(self.settings.supported_languages):
            self._nlp_for(language)
            self._matcher_for(language)
            self._grammar_matcher_for(language)

    async def prepare_linguistic_backends(self) -> None:
        """Load and verify image-baked linguistic models without network access."""

        for language in sorted(self.settings.supported_languages):
            self._nlp_for(language)
        await self._stanza_doc("בדיקה", self._nlp_for("he"))

    async def route(
        self,
        user_text: str,
        _messages: list | None = None,
        *,
        language: str | None = None,
        language_confidence: float | None = None,
    ) -> RouteDecision:
        route_started = time.perf_counter()
        if not self.settings.enabled:
            return RouteDecision(
                path_id="fallback_conversation",
                path_map_version=self.settings.rules_version,
                reason="nlp_routing_disabled",
            )
        try:
            rules = self._load_rules()
            if language is None:
                language, confidence = self.detect_language(user_text)
            else:
                language = language.lower()
                confidence = language_confidence
            language_rules = [rule for rule in rules.values() if rule.language == language]
            if not language_rules:
                return RouteDecision(
                    path_id="fallback_conversation",
                    path_map_version=self.settings.rules_version,
                    reason="no_rules_for_language",
                    language=language,
                    language_confidence=confidence,
                )
            nlp = self._nlp_for(language)
            routing_text = user_text
            asset_resolution: Mapping[str, Any] = {
                "status": "disabled",
                "references": [],
            }
            asset_references: list[dict[str, Any]] = []
            if self.settings.matcher_mode in _GRAMMAR_ASSET_MODES:
                if self._asset_reference_resolver is None:
                    asset_resolution = {
                        "status": "unavailable",
                        "error": "asset_reference_resolver_not_configured",
                        "references": [],
                    }
                else:
                    try:
                        asset_resolution = await self._asset_reference_resolver(
                            user_text
                        )
                    except Exception as exc:  # noqa: BLE001 - fail closed
                        logger.warning(
                            "NLP asset reference resolution unavailable error_type=%s",
                            type(exc).__name__,
                        )
                        asset_resolution = {
                            "status": "unavailable",
                            "error": f"asset_reference_resolver:{type(exc).__name__}",
                            "references": [],
                        }
                routing_text, asset_references = self._prepare_asset_text(
                    user_text,
                    asset_resolution,
                )
                if asset_resolution.get("status") == "unavailable":
                    if not self._asset_index_unavailable_logged:
                        logger.error(
                            "NLP_IDENTITY_INDEX_UNAVAILABLE error=%s",
                            asset_resolution.get("error", "unknown"),
                        )
                        self._asset_index_unavailable_logged = True
                else:
                    self._asset_index_unavailable_logged = False
            try:
                doc = await self._document_for(language, routing_text, nlp)
            except LinguisticBackendUnavailable:
                if self.settings.require_hebrew_backend:
                    raise
                return RouteDecision(
                    path_id="fallback_conversation",
                    path_map_version=self.settings.rules_version,
                    reason="linguistic_backend_unavailable",
                    language=language,
                    language_confidence=confidence,
                )

            def extracted_slots(
                rule: CompiledRule,
                start: int,
                end: int,
                alignments: tuple[int, ...],
                matched_doc: object,
            ) -> dict[str, str]:
                slots: dict[str, str] = {}
                for name, binding in (rule.slot_bindings or {}).items():
                    pattern_index = int(binding.get("pattern_index", -1))
                    positions = [
                        start + offset
                        for offset, aligned in enumerate(alignments)
                        if aligned == pattern_index and start + offset < end
                    ]
                    if positions:
                        slots[name] = matched_doc[
                            min(positions) : max(positions) + 1
                        ].text.strip()
                return slots

            asset_slot_names = frozenset(
                name
                for rule in language_rules
                for name, slot_type in self._slot_types(rule).items()
                if slot_type == "asset_ref"
            )
            fixed_slots: dict[str, dict[int, str]] = {}
            preverified_asset_values: frozenset[str] = frozenset()
            if (
                self.settings.matcher_mode in _GRAMMAR_ASSET_MODES
                and asset_references
            ):
                fixed_slots, preverified_asset_values = self._fixed_asset_slots(
                    doc,
                    asset_references,
                    asset_slot_names,
                )
            grammar_diagnostics: dict[str, Any] = {}
            grammar_matches = []
            if self.settings.matcher_mode != "linear":
                grammar_matches = await asyncio.to_thread(
                    self._grammar_matcher_for(language),
                    doc,
                    fixed_slots=fixed_slots,
                    require_fixed_asset_slots=(
                        self.settings.matcher_mode in _GRAMMAR_ASSET_MODES
                    ),
                    diagnostics=grammar_diagnostics,
                )
            candidates: list[_RouteCandidate] = []
            for match in grammar_matches:
                rule = rules.get(match.rule_id)
                if rule is not None:
                    candidates.append(
                        _RouteCandidate(
                            rule=rule,
                            start=match.start,
                            end=match.end,
                            slots=dict(match.slots),
                            match_kind="grammar",
                            guarded_slot_count=sum(
                                1
                                for name, slot_type in self._slot_types(rule).items()
                                if slot_type in self._guarded_slot_types()
                                and str(match.slots.get(name) or "").strip()
                            ),
                            lexical_anchor_count=int(
                                (rule.grammar_frame or {}).get(
                                    "lexical_anchor_count", 0
                                )
                            ),
                            semantic_anchor_count=int(
                                (rule.grammar_frame or {}).get(
                                    "semantic_anchor_count", 0
                                )
                            ),
                        )
                    )

            matcher = self._matcher_for(language)
            if matcher is not None:
                legacy_doc = (
                    doc
                    if routing_text == user_text
                    else await self._document_for(language, user_text, nlp)
                )
                try:
                    matches = await asyncio.to_thread(
                        matcher,
                        legacy_doc,
                        with_alignments=True,
                    )
                except TypeError:  # pragma: no cover - old SpaCy compatibility
                    matches = await asyncio.to_thread(matcher, legacy_doc)
                for match in matches:
                    match_id, start, end = match[:3]
                    alignments = tuple(match[3]) if len(match) > 3 else ()
                    rule_id = nlp.vocab.strings[match_id]
                    rule = rules.get(rule_id)
                    if rule is not None:
                        candidates.append(
                            _RouteCandidate(
                                rule=rule,
                                start=start,
                                end=end,
                                alignments=alignments,
                                slots=extracted_slots(
                                    rule,
                                    start,
                                    end,
                                    alignments,
                                    legacy_doc,
                                ),
                                guarded_slot_count=sum(
                                    1
                                    for slot_type in self._slot_types(rule).values()
                                    if slot_type in self._guarded_slot_types()
                                ),
                            )
                        )

            slot_validation_cache: dict[tuple[str, str], bool] = {}
            candidates = [
                candidate
                for candidate in candidates
                if await self._candidate_slots_are_valid(
                    candidate,
                    slot_validation_cache,
                    preverified_asset_values,
                )
            ]
            candidates.sort(
                key=lambda item: (
                    -item.rule.source_priority,
                    # A candidate bound to a pre-resolved typed identity is
                    # more specific than a host-agnostic frame matching a
                    # subset of the same sentence (for example the generic
                    # monitoring summary inside "Is everything OK on host?").
                    -item.guarded_slot_count,
                    # A grammar frame with more reviewed lexical anchors is
                    # more specific than a broad template with a wildcard
                    # slot.  This must precede action priority: otherwise
                    # "Show status" can be treated as "Show {host}" merely
                    # because host_status has a higher action priority.
                    -item.semantic_anchor_count,
                    -item.lexical_anchor_count,
                    -item.rule.action_priority,
                    -item.rule.phrase_priority,
                    -(item.end - item.start),
                    item.rule.rule_id,
                )
            )

            selected: list[_RouteCandidate] = []
            occupied: list[tuple[int, int]] = []
            for candidate in candidates:
                if any(
                    candidate.start < taken_end and candidate.end > taken_start
                    for taken_start, taken_end in occupied
                ):
                    continue
                selected.append(candidate)
                occupied.append((candidate.start, candidate.end))
                if len(selected) >= self.settings.max_route_clauses:
                    break
            if not selected:
                reason = "no_pattern_matched"
                if asset_resolution.get("status") == "unavailable":
                    reason = "identity_index_unavailable"
                elif asset_references and not fixed_slots:
                    reason = "slot_normalization_failed"
                elif asset_references:
                    reason = "verified_asset_no_intent_match"
                reason_counts = grammar_diagnostics.get("reason_counts", {})
                if (
                    reason == "no_pattern_matched"
                    and int(reason_counts.get("asset_not_verified", 0)) > 0
                ):
                    reason = "asset_not_verified"
                top_rejection_reason = (
                    sorted(
                        reason_counts,
                        key=lambda item: (-int(reason_counts[item]), item),
                    )[0]
                    if reason_counts
                    else "none"
                )
                top_rejection_rule = next(
                    (
                        rule_id
                        for rule_id, rule_reason in sorted(
                            grammar_diagnostics.get("rule_reasons", {}).items()
                        )
                        if rule_reason == top_rejection_reason
                    ),
                    "",
                )
                logger.info(
                    "NLP_MATCHER_REJECTED %s",
                    json.dumps(
                        {
                            "language": language,
                            "matcher_mode": self.settings.matcher_mode,
                            "reason": reason,
                            "asset_resolution_status": asset_resolution.get(
                                "status"
                            ),
                            "asset_reference_count": len(asset_references),
                            "grammar_candidate_count": len(grammar_matches),
                            "grammar_rejection_counts": reason_counts,
                            "top_rejection_reason": top_rejection_reason,
                            "top_rejection_rule": top_rejection_rule,
                            "latency_ms": round(
                                (time.perf_counter() - route_started) * 1000,
                                3,
                            ),
                        },
                        sort_keys=True,
                    ),
                )
                return RouteDecision(
                    path_id="fallback_conversation",
                    path_map_version=self.settings.rules_version,
                    reason=reason,
                    language=language,
                    language_confidence=confidence,
                )
            primary = selected[0]

            plan = tuple(
                {
                    "path_id": candidate.rule.path_id,
                    "destination": candidate.rule.destination,
                    "rule_id": candidate.rule.rule_id,
                    "span_start": candidate.start,
                    "span_end": candidate.end,
                    "policy": dict(candidate.rule.policy),
                    "action_id": candidate.rule.action_id,
                    "slots": dict(candidate.slots or {}),
                    "match_kind": candidate.match_kind,
                }
                for candidate in selected
            )
            decision = RouteDecision(
                path_id=primary.rule.path_id,
                path_map_version=self.settings.rules_version,
                destination=primary.rule.destination,
                matched_record_ids=tuple(candidate.rule.rule_id for candidate in selected),
                evidence_profile=primary.rule.evidence_profile,
                tool_group=primary.rule.tool_group,
                delegation_policy=primary.rule.delegation_policy,
                decision_status="selected",
                reason=(
                    "compiled_grammar_frame_match"
                    if primary.match_kind == "grammar"
                    else "compiled_pattern_match"
                ),
                language=language,
                language_confidence=confidence,
                route_plan=plan,
                policy=dict(primary.rule.policy),
            )
            logger.info(
                "NLP_MATCHER %s",
                json.dumps(
                    {
                        "language": language,
                        "matcher_mode": self.settings.matcher_mode,
                        "rule_count": len(language_rules),
                        "asset_reference_count": len(asset_references),
                        "matched_rule_ids": list(decision.matched_record_ids),
                        "path_id": decision.path_id,
                        "destination": decision.destination,
                        "route_plan_size": len(decision.route_plan),
                        "match_kind": primary.match_kind,
                        "latency_ms": round(
                            (time.perf_counter() - route_started) * 1000,
                            3,
                        ),
                    },
                    sort_keys=True,
                ),
            )
            return decision
        except Exception as exc:  # noqa: BLE001 - generic fallback must stay available
            logger.warning(
                "NLP routing unavailable error_type=%s latency_ms=%.3f",
                type(exc).__name__,
                (time.perf_counter() - route_started) * 1000,
            )
            return RouteDecision(
                path_id="fallback_conversation",
                path_map_version=self.settings.rules_version,
                decision_status="fallback",
                reason=f"router_unavailable:{type(exc).__name__}",
            )
