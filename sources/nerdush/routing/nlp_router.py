# Deterministic multilingual route matching and model fallback decisions.
# Compiled grammar rules provide action and evidence profiles; unmatched requests
# remain available to the model planner.

from __future__ import annotations

import asyncio
import hashlib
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
from nerdush.routing.compiled_catalog import ensure_compiled_catalog
from nerdush.routing.evidence_topics import evidence_topics_from_matches
from nerdush.routing.grammar_frames import (
    GRAMMAR_FRAME_SCHEMA_V5,
    GrammarFrameMatcher,
    slot_surrogate,
)
from nerdush.routing.linguistic_backend import AnalysisDocument, StanzaBackend
from nerdush.routing.stanza_models import (
    MANIFEST_FILENAME as STANZA_MODEL_MANIFEST_FILENAME,
)
from nerdush.routing.stanza_models import (
    ensure_stanza_models,
)

logger = logging.getLogger(__name__)


class LinguisticBackendUnavailable(RuntimeError):
    """The language backend required for deterministic routing is not usable."""



_HEBREW_RE = re.compile(r"[\u0590-\u05ff]")
_CYRILLIC_RE = re.compile(r"[\u0400-\u052f]")
_GUARDED_SLOT_TYPES = frozenset({"asset_ref"})
_GRAMMAR_ASSET_MODES = frozenset({"grammar_v5"})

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
    evidence_data_paths: tuple[str, ...] = ()
    evidence_sections: tuple[str, ...] = ()
    tool_group: str = "none"
    delegation_policy: str = "disallowed"
    hard_override: str = ""
    decision_status: str = "fallback"
    reason: str = "no_pattern_matched"
    language: str = "xx"
    language_confidence: float | None = None
    route_plan: tuple[dict[str, object], ...] = ()
    policy: dict[str, object] | None = None

    # Produce as dict for deterministic request routing.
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
            "evidence_requirements": {
                "data_paths": list(self.evidence_data_paths),
                "sections": list(self.evidence_sections),
            },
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

    # Initialize NlpRouter from the supplied settings and collaborators.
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
        self._evidence_rules: dict[str, dict[str, Any]] | None = None
        self._grammar_matchers: dict[str, GrammarFrameMatcher] = {}
        self._backends: dict[str, StanzaBackend] = {}
        self._backend_locks: dict[str, asyncio.Lock] = {}
        self._backend_creation_locks: dict[str, asyncio.Lock] = {}
        self._detector = None
        self._slot_validators = dict(slot_validators or {})
        self._asset_reference_resolver = asset_reference_resolver
        self._asset_index_unavailable_logged = False

    # Produce text for deterministic request routing.
    @staticmethod
    def _text(value: object) -> str:
        return str(value).strip()

    # Load and validate compiled grammar rules and action references.
    # The route catalog is prepared once and reused for deterministic matching.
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
        if self._text(compiler.get("matcher_mode")) != "grammar_v5":
            raise RuntimeError("Compiled NLP catalog is not a grammar_v5 artifact")
        if self._text(compiler.get("grammar_frame_schema")) != GRAMMAR_FRAME_SCHEMA_V5:
            raise RuntimeError("Compiled NLP frame schema does not match grammar_v5")
        actions: dict[str, dict[str, Any]] = {}
        for raw_action in raw.get("actions", []):
            if not isinstance(raw_action, dict):
                raise TypeError("Compiled NLP action must be a mapping")
            action_id = self._text(raw_action.get("action_id"))
            if not action_id or action_id in actions:
                raise RuntimeError("Compiled NLP action id is missing or duplicated")
            actions[action_id] = dict(raw_action)
        evidence_rules: dict[str, dict[str, Any]] = {}
        for item in raw.get("evidence_rules", []):
            if not isinstance(item, dict):
                raise TypeError("Compiled evidence rule must be a mapping")
            rule_id = self._text(item.get("rule_id"))
            frame = item.get("grammar_frame")
            data_paths = item.get("data_paths")
            sections = item.get("sections")
            if (
                not rule_id
                or rule_id in evidence_rules
                or not isinstance(frame, Mapping)
                or not isinstance(data_paths, list)
                or not isinstance(sections, list)
            ):
                raise RuntimeError(
                    f"Invalid compiled evidence rule: {rule_id or '<missing>'}"
                )
            if self._text(frame.get("schema")) != GRAMMAR_FRAME_SCHEMA_V5:
                raise RuntimeError(
                    f"Unsupported UD evidence frame schema: {rule_id}"
                )
            evidence_rules[rule_id] = {
                "data_paths": tuple(
                    self._text(value) for value in data_paths if self._text(value)
                ),
                "sections": tuple(
                    self._text(value) for value in sections if self._text(value)
                ),
                "grammar_frame": dict(frame),
            }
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
            expected_frame_schema = GRAMMAR_FRAME_SCHEMA_V5
            if frame is None:
                raise RuntimeError(
                    f"grammar_v5 rule has no grammar frame: {rule_id}"
                )
            if (
                self._text(frame.get("schema")) != expected_frame_schema
            ):
                raise RuntimeError(f"Unsupported UD grammar frame schema: {rule_id}")
            if rules[rule_id].action_id and rules[rule_id].action_id not in actions:
                raise RuntimeError(f"Compiled NLP rule references an unknown action: {rule_id}")
        self._actions = actions
        self._evidence_rules = evidence_rules
        self._rules = rules
        return rules

    def action_definitions(self) -> dict[str, dict[str, Any]]:
        """Return an isolated copy of the compiled, reviewed action catalogue."""

        self._load_rules()
        return {
            action_id: dict(action)
            for action_id, action in (self._actions or {}).items()
        }

    # Produce language detector for deterministic request routing.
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

    # Produce detect language for deterministic request routing.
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

    # Produce backend for for deterministic request routing.
    async def _backend_for(self, language: str) -> StanzaBackend:
        existing = self._backends.get(language)
        if existing is not None:
            return existing
        creation_lock = self._backend_creation_locks.setdefault(
            language, asyncio.Lock()
        )
        async with creation_lock:
            existing = self._backends.get(language)
            if existing is not None:
                return existing
            package = self.settings.stanza_model_packages.get(language, "").strip()
            if not package:
                raise LinguisticBackendUnavailable(
                    f"stanza_model_not_configured:{language}"
                )
            try:
                backend = await asyncio.to_thread(
                    StanzaBackend,
                    language,
                    model_dir=self.settings.stanza_model_dir,
                    package=package,
                    processors=(
                        self.settings.stanza_processors_by_language[language]
                    ),
                    resources_version=self.settings.stanza_resources_version,
                    use_gpu=self.settings.stanza_use_gpu,
                    lemma_overrides=dict(
                        self.settings.lemma_overrides.get(language) or {}
                    ),
                    torch_num_threads=self.settings.stanza_torch_num_threads,
                    torch_num_interop_threads=(
                        self.settings.stanza_torch_num_interop_threads
                    ),
                )
            except Exception as exc:
                raise LinguisticBackendUnavailable(
                    f"stanza_backend_unavailable:{language}:{type(exc).__name__}"
                ) from exc
            self._backends[language] = backend
            return backend

    async def analyze(self, language: str, text: str) -> AnalysisDocument:
        """Public entry point for lemma-level analysis outside routing itself.

        Reuses the same per-language backend pool as ``route()`` -- callers
        such as mandatory evidence topic detection get lemmas without a
        second Stanza pipeline being loaded.
        """

        return await self._document_for(language, text)

    # Produce document for for deterministic request routing.
    async def _document_for(self, language: str, text: str) -> AnalysisDocument:
        started = time.perf_counter()
        try:
            backend = await self._backend_for(language)
            lock = self._backend_locks.setdefault(language, asyncio.Lock())
            async with lock:
                analysis = await asyncio.to_thread(backend.analyze, text)
        except LinguisticBackendUnavailable:
            raise
        except Exception as exc:
            logger.error(
                "STANZA_ANALYSIS_FAILED language=%s error_type=%s",
                language,
                type(exc).__name__,
            )
            raise LinguisticBackendUnavailable(
                f"stanza_backend_unavailable:{language}:{type(exc).__name__}"
            ) from exc
        logger.info(
            "STANZA_ANALYSIS %s",
            json.dumps(
                {
                    "language": language,
                    "model": analysis.model,
                    "processors": analysis.processors,
                    "token_count": len(analysis.tokens),
                    "latency_ms": round(
                        (time.perf_counter() - started) * 1000, 3
                    ),
                },
                sort_keys=True,
            ),
        )
        return analysis

    # Produce grammar matcher for for deterministic request routing.
    def _grammar_matcher_for(self, language: str) -> GrammarFrameMatcher:
        existing = self._grammar_matchers.get(language)
        if existing is not None:
            return existing
        matcher = GrammarFrameMatcher(
            {
                **{
                    rule.rule_id: rule.grammar_frame
                    for rule in self._load_rules().values()
                    if rule.language == language and rule.grammar_frame is not None
                },
                **{
                    rule_id: rule["grammar_frame"]
                    for rule_id, rule in (self._evidence_rules or {}).items()
                    if str(rule["grammar_frame"].get("language")) == language
                },
            },
            expected_schema=GRAMMAR_FRAME_SCHEMA_V5,
        )
        self._grammar_matchers[language] = matcher
        return matcher

    # Produce slot types for deterministic request routing.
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

        return _GUARDED_SLOT_TYPES | {"asset_selector"}

    # Normalize asset selector.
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

    # Prepare asset text.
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

    def _prepare_asset_selector_text(
        self,
        user_text: str,
    ) -> tuple[str, list[str]]:
        """Protect exact allow-listed selectors before statistical parsing.

        Dotted selectors such as ``monitoring.host_state`` are otherwise split
        into multiple tokens by Stanza.  The compiler sees one protected slot
        surrogate, so runtime must present the same stable token and retain the
        original canonical value for the typed slot guard.
        """

        normalized = user_text
        values: list[str] = []
        marker = slot_surrogate("asset_selector", 0)
        selectors = sorted(
            self.settings.asset_selector_allowlist,
            key=lambda value: (-len(value), value),
        )
        if not selectors:
            return normalized, values
        pattern = re.compile(
            rf"(?<![A-Za-z0-9_.])(?:{'|'.join(map(re.escape, selectors))})"
            rf"(?![A-Za-z0-9_.])",
            re.IGNORECASE,
        )

        # Produce replace for deterministic request routing.
        def replace(match: re.Match[str]) -> str:
            values.append(match.group(0))
            return marker

        normalized = pattern.sub(replace, normalized)
        return normalized, values

    # Produce fixed asset slots for deterministic request routing.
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

    # Produce fixed selector slots for deterministic request routing.
    @staticmethod
    def _fixed_selector_slots(
        doc: object,
        values: list[str],
        slot_names: frozenset[str],
    ) -> dict[str, dict[int, str]]:
        marker = slot_surrogate("asset_selector", 0).casefold()
        marker_positions = [
            int(getattr(token, "i", index))
            for index, token in enumerate(doc)
            if str(getattr(token, "text", "")).casefold() == marker
        ]
        if len(marker_positions) != len(values):
            return {}
        positions = {
            position: value.casefold()
            for position, value in zip(marker_positions, values)
        }
        return {name: dict(positions) for name in slot_names}

    # Check catalog requires guarded slot for deterministic request routing.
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
            root = Path(__file__).resolve().parents[2]

            # Produce configured for deterministic request routing.
            def configured(value: str) -> Path:
                path = Path(value)
                return path if path.is_absolute() else root / path

            try:
                status = await asyncio.to_thread(
                    ensure_compiled_catalog,
                    source_dir=configured(self.settings.datasets_dir),
                    actions_dir=configured(self.settings.actions_dir),
                    output_file=configured(
                        self.settings.selected_compiled_rules_file
                    ),
                    tool_catalog_file=configured(
                        self.settings.tool_catalog_file
                    ),
                    report_file=configured(
                        self.settings.selected_compilation_report_file
                    ),
                    manifest_file=configured(
                        self.settings.selected_compilation_manifest_file
                    ),
                    model_manifest_file=(
                        configured(self.settings.stanza_model_dir)
                        / STANZA_MODEL_MANIFEST_FILENAME
                    ),
                    settings=self.settings,
                )
                self._rules = None
                self._actions = None
                self._evidence_rules = None
                self._grammar_matchers.clear()
                if status.refreshed:
                    logger.info(
                        "NLP_ACTION_CATALOG_COMPILED rules_version=%s",
                        self.settings.rules_version,
                    )
                logger.info(
                    "NLP_ACTION_CATALOG_READY rules_version=%s cache_hit=%s "
                    "fingerprint=%s",
                    self.settings.rules_version,
                    not status.refreshed,
                    status.fingerprint,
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
                logger.warning(
                    "NLP_ASSET_REF_VALIDATOR_STARTUP_UNAVAILABLE "
                    "fallback=conversation_tool_routing"
                )
            if self.settings.matcher_mode in _GRAMMAR_ASSET_MODES:
                if self._asset_reference_resolver is None:
                    identity_state: Mapping[str, Any] = {
                        "status": "unavailable",
                        "error": "asset_reference_resolver_not_configured",
                        "authoritative_host_count": 0,
                    }
                else:
                    try:
                        identity_state = await self._asset_reference_resolver("")
                    except Exception as exc:  # noqa: BLE001 - optional enrichment
                        identity_state = {
                            "status": "unavailable",
                            "error": f"asset_reference_resolver:{type(exc).__name__}",
                            "authoritative_host_count": 0,
                        }
                identity_unavailable = (
                    identity_state.get("status") == "unavailable"
                    or int(identity_state.get("authoritative_host_count", 0)) < 1
                )
                if identity_unavailable:
                    logger.warning(
                        "NLP_IDENTITY_INDEX_STARTUP_UNAVAILABLE "
                        "fallback=conversation_tool_routing error=%s",
                        identity_state.get("error", "no_authoritative_hosts"),
                    )
        for language in sorted(self.settings.supported_languages):
            self._grammar_matcher_for(language)
        if self.settings.compile_on_startup and self.settings.stanza_preload_on_startup:
            warmups = {
                "en": "Show monitoring status",
                "ru": "Покажи состояние мониторинга",
                "he": "הצג מצב ניטור",
                "es": "Muestra el estado del monitoreo",
                "pt": "Mostre o estado do monitoramento",
            }
            # Keep peak memory bounded while Stanza constructs every language
            # pipeline. Once loaded, normal requests reuse the same instances.
            for language in sorted(self.settings.supported_languages):
                await self._document_for(language, warmups[language])
            logger.info(
                "NLP_STANZA_PIPELINES_PRELOADED languages=%s",
                ",".join(sorted(self.settings.supported_languages)),
            )

    async def prepare_linguistic_backends(self) -> None:
        """Provision the exact configured Stanza model set outside requests."""

        packages = {
            language: self.settings.stanza_model_packages[language]
            for language in sorted(self.settings.supported_languages)
        }
        await asyncio.to_thread(
            ensure_stanza_models,
            model_dir=self.settings.stanza_model_dir,
            resources_version=self.settings.stanza_resources_version,
            packages=packages,
            processors={
                language: self.settings.stanza_processors_by_language[language]
                for language in sorted(self.settings.supported_languages)
            },
            allow_download=self.settings.stanza_auto_download,
        )

    # Match a request against compiled multilingual grammar and route definitions.
    # The resulting decision selects an execution path and evidence profile, not an
    # infrastructure fact.
    async def route(
        self,
        user_text: str,
        _messages: list | None = None,
        *,
        language: str | None = None,
        language_confidence: float | None = None,
    ) -> RouteDecision:
        route_started = time.perf_counter()
        routing_fingerprint = hashlib.sha256(user_text.encode("utf-8")).hexdigest()[:16]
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
                    except Exception as exc:  # noqa: BLE001 - optional enrichment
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
                        logger.warning(
                            "NLP_IDENTITY_INDEX_UNAVAILABLE error=%s",
                            asset_resolution.get("error", "unknown"),
                        )
                        self._asset_index_unavailable_logged = True
                else:
                    self._asset_index_unavailable_logged = False
            routing_text, selector_values = self._prepare_asset_selector_text(
                routing_text
            )
            try:
                document = await self._document_for(language, routing_text)
                doc = (
                    document.tokens
                    if isinstance(document, AnalysisDocument)
                    else document
                )
            except LinguisticBackendUnavailable:
                if self.settings.require_linguistic_backend:
                    raise
                return RouteDecision(
                    path_id="fallback_conversation",
                    path_map_version=self.settings.rules_version,
                    reason="linguistic_backend_unavailable",
                    language=language,
                    language_confidence=confidence,
                )

            asset_slot_names = frozenset(
                name
                for rule in language_rules
                for name, slot_type in self._slot_types(rule).items()
                if slot_type == "asset_ref"
            )
            selector_slot_names = frozenset(
                name
                for rule in language_rules
                for name, slot_type in self._slot_types(rule).items()
                if slot_type == "asset_selector"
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
            fixed_slots.update(
                self._fixed_selector_slots(
                    doc,
                    selector_values,
                    selector_slot_names,
                )
            )
            grammar_diagnostics: dict[str, Any] = {}
            grammar_matches = []
            grammar_matches = await asyncio.to_thread(
                self._grammar_matcher_for(language),
                doc,
                fixed_slots=fixed_slots,
                require_fixed_asset_slots=True,
                diagnostics=grammar_diagnostics,
            )
            evidence_match = evidence_topics_from_matches(
                (
                    match
                    for match in grammar_matches
                    if match.rule_id in (self._evidence_rules or {})
                ),
                self._evidence_rules or {},
            )
            grammar_matches = [
                match for match in grammar_matches if match.rule_id in rules
            ]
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
                    min(
                        reason_counts,
                        key=lambda item: (-int(reason_counts[item]), item),
                    )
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
                            "routing_fingerprint": routing_fingerprint,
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
                evidence_data_paths=evidence_match.data_paths,
                evidence_sections=evidence_match.sections,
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
                        "routing_fingerprint": routing_fingerprint,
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
