from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import re
from pathlib import Path
from typing import Any

import yaml

from nerdush.config import NlpRoutingSettings, load_nlp_routing_settings
from nerdush.routing.action_dsl import (
    CATALOG_SCHEMA,
    ActionDefinitionError,
    load_action_definitions,
    load_tool_catalog,
)
from nerdush.routing.compiled_catalog import ensure_compiled_catalog
from nerdush.routing.evidence_topics import compile_evidence_requirement_rules
from nerdush.routing.grammar_frames import (
    GRAMMAR_FRAME_SCHEMA_V5,
    UD_STANDARD,
    GrammarFrameMatcher,
    GrammarFrameValidationError,
    build_grammar_frame_v5,
    slot_surrogate,
)
from nerdush.routing.linguistic_backend import (
    AnalysisDocument,
    AnalyzedToken,
    LinguisticBackend,
    StanzaBackend,
)
from nerdush.routing.stanza_models import (
    MANIFEST_FILENAME as STANZA_MODEL_MANIFEST_FILENAME,
)
from nerdush.routing.stanza_models import (
    ensure_stanza_models,
)

_LITERAL_TOKEN = re.compile(r"^(?:[A-Za-z]+)?\d[\w.:/_-]*$|^(?:\d+[\w.:/_-]*)$")
_SLOT = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

# A template phrase's lexical anchor is everything except the slot itself.
# A slot pattern is "{IS_PUNCT: false, OP: {1,N}}" -- it matches any N
# non-punctuation tokens, so an anchor of 0-1 words turns the whole rule into
# a catch-all: "Где {selector}" compiled to "где" + "any 1-8 words", which
# matched "Где находится Сара Коннор" in production and routed unrelated
# conversation into an infrastructure search instead of the model. Below
# this threshold, compilation fails unless the phrase opts in explicitly
# with `allow_short_anchor: true` (dict phrase form) after a human confirms
# the short anchor is intentional and safe for that specific wording.
MIN_TEMPLATE_ANCHOR_TOKENS = 2


# Produce language from path for deterministic request routing.
def _language_from_path(path: Path, root: Path) -> str:
    relative = path.relative_to(root)
    return relative.parts[0].lower() if len(relative.parts) > 1 else ""


# Check whether literal.
def _is_literal(token: AnalyzedToken) -> bool:
    text = token.text
    return bool(
        text.isdigit()
        or _LITERAL_TOKEN.fullmatch(text)
        or text.startswith(("/", "--"))
        or "." in text
        or "_" in text
    )


# Produce backend for for deterministic request routing.
def _backend_for(
    language: str,
    backends: dict[str, LinguisticBackend],
    text: str,
    *,
    settings: NlpRoutingSettings,
) -> AnalysisDocument:
    backend = backends.get(language)
    if backend is None:
        overrides = dict(settings.lemma_overrides.get(language) or {})
        package = settings.stanza_model_packages.get(language, "").strip()
        if not package:
            raise ValueError(f"No Stanza model is configured for language: {language}")
        backend = StanzaBackend(
            language,
            model_dir=settings.stanza_model_dir,
            package=package,
            processors=settings.stanza_processors_by_language[language],
            resources_version=settings.stanza_resources_version,
            use_gpu=settings.stanza_use_gpu,
            lemma_overrides=overrides,
            torch_num_threads=settings.stanza_torch_num_threads,
            torch_num_interop_threads=settings.stanza_torch_num_interop_threads,
        )
        backends[language] = backend
    return backend.analyze(text)


# Produce backend metadata for deterministic request routing.
def _backend_metadata(
    language: str,
    backends: dict[str, LinguisticBackend],
    settings: NlpRoutingSettings,
) -> dict[str, str]:
    return {
        "backend": "stanza",
        "model": settings.stanza_model_packages[language],
        "processors": settings.stanza_processors_by_language[language],
        "stanza_version": _installed_package_version("stanza"),
        "resources_version": settings.stanza_resources_version,
    }


# Produce syntax standards for deterministic request routing.
def _syntax_standards(settings: NlpRoutingSettings) -> dict[str, str]:
    return {
        language: UD_STANDARD
        for language in sorted(settings.supported_languages)
    }


# Produce analysis for deterministic request routing.
def _analysis(tokens: tuple[AnalyzedToken, ...]) -> list[dict[str, object]]:
    return [token.as_dict() for token in tokens]


# Check whether punctuation.
def _is_punctuation(token: AnalyzedToken) -> bool:
    return token.upos == "PUNCT" or not token.text.strip()


def _lemma_constraint(lemma: str) -> dict[str, dict[str, str]]:
    """Match morphology independently of sentence-initial capitalization."""

    return {"LEMMA": {"REGEX": f"(?i)^{re.escape(lemma)}$"}}


def _punctuation_bridge() -> dict[str, Any]:
    """Tolerate punctuation that separates two matchable tokens.

    Punctuation is not part of the compiled pattern, but it is still present in
    the runtime document. Without an explicit bridge a Matcher pattern requires
    strictly consecutive tokens and can never match a phrase with an internal
    comma.
    """

    return {"IS_PUNCT": True, "OP": "*"}


# Produce lemma pattern for deterministic request routing.
def _lemma_pattern(tokens: tuple[AnalyzedToken, ...]) -> list[dict[str, Any]]:
    pattern: list[dict[str, Any]] = []
    pending_punctuation = False
    for token in tokens:
        if _is_punctuation(token):
            pending_punctuation = bool(pattern)
            continue
        if not token.text or not token.lemma:
            raise RuntimeError("Full linguistic model returned an empty token or lemma")
        if pending_punctuation:
            pattern.append(_punctuation_bridge())
            pending_punctuation = False
        pattern.append(
            {"LOWER": token.text.lower()}
            if _is_literal(token)
            else _lemma_constraint(token.lemma)
        )
    if not pattern:
        raise ValueError("Example contains no matchable linguistic tokens")
    return pattern


# Produce pattern for for deterministic request routing.
def _pattern_for(
    text: str,
    language: str,
    *,
    pattern_mode: str,
    backends: dict[str, LinguisticBackend],
    settings: NlpRoutingSettings,
) -> tuple[list[dict[str, Any]], list[dict[str, object]]]:
    document = _backend_for(language, backends, text, settings=settings)
    tokens = document.tokens

    if pattern_mode == "exact":
        pattern = []
        pending_punctuation = False
        for token in tokens:
            if _is_punctuation(token):
                pending_punctuation = bool(pattern)
                continue
            if pending_punctuation:
                pattern.append(_punctuation_bridge())
                pending_punctuation = False
            pattern.append({"LOWER": token.text.lower()})
    elif pattern_mode == "lemma":
        pattern = _lemma_pattern(tokens)
    else:
        raise ValueError(f"Unsupported pattern_mode: {pattern_mode}")
    return pattern, _analysis(tokens)


def _compile_template(
    text: str,
    language: str,
    *,
    slot_definitions: dict[str, Any],
    backends: dict[str, LinguisticBackend],
    settings: NlpRoutingSettings,
    allow_short_anchor: bool = False,
    match_scope: str = "full_clause",
) -> tuple[
    list[dict[str, Any]],
    dict[str, dict[str, Any]],
    list[dict[str, Any]],
    dict[str, Any],
]:
    """Compile linear compatibility data and a normative UD grammar frame."""

    settings = settings or NlpRoutingSettings()

    names = _SLOT.findall(text)
    if len(names) != len(set(names)):
        raise ValueError("A slot placeholder may occur only once in one phrase")
    unknown = sorted(set(names) - set(slot_definitions))
    if unknown:
        raise ValueError("Unknown action slots in phrase: " + ", ".join(unknown))
    required = {
        name
        for name, definition in slot_definitions.items()
        if isinstance(definition, dict)
        and definition.get("required", False)
        and "default" not in definition
    }
    missing = sorted(required - set(names))
    if missing:
        raise ValueError("Required action slots are absent from phrase: " + ", ".join(missing))

    markers = {
        name: slot_surrogate(
            str(dict(slot_definitions[name]).get("type", "text")),
            number,
        )
        for number, name in enumerate(names)
    }
    protected = _SLOT.sub(lambda match: markers[match.group(1)], text)
    document = _backend_for(language, backends, protected, settings=settings)
    tokens = document.tokens

    marker_to_slot = {marker: name for name, marker in markers.items()}
    pattern: list[dict[str, Any]] = []
    bindings: dict[str, dict[str, Any]] = {}
    analysis: list[dict[str, Any]] = []
    seen_markers: set[str] = set()
    pending_punctuation = False
    for token in tokens:
        token_text = token.text
        slot_name = marker_to_slot.get(token_text)
        if slot_name is None and _is_punctuation(token):
            pending_punctuation = bool(pattern)
            analysis.append(token.as_dict())
            continue
        if pending_punctuation:
            pattern.append(_punctuation_bridge())
            pending_punctuation = False
        if slot_name is not None:
            definition = dict(slot_definitions[slot_name])
            maximum = int(definition.get("max_tokens", 3))
            pattern_index = len(pattern)
            pattern.append({"IS_PUNCT": False, "OP": f"{{1,{maximum}}}"})
            bindings[slot_name] = {
                "pattern_index": pattern_index,
                "type": str(definition["type"]),
                "required": bool(definition.get("required", False)),
                "max_tokens": maximum,
            }
            analysis.append(
                {
                    "slot": slot_name,
                    "type": str(definition["type"]),
                    "pattern_index": pattern_index,
                    "ud": token.as_dict(),
                }
            )
            seen_markers.add(slot_name)
            continue
        if not token.lemma:
            raise RuntimeError("Full linguistic model returned an empty lemma")
        pattern.append(
            {"LOWER": token_text.lower()}
            if _is_literal(token)
            else _lemma_constraint(token.lemma)
        )
        analysis.append(token.as_dict())
    if seen_markers != set(names):
        raise RuntimeError(
            f"Full linguistic model split or removed a slot marker: {text!r}"
        )
    if not pattern:
        raise ValueError("Phrase contains no matchable tokens")
    try:
        grammar_frame = build_grammar_frame_v5(
            language,
            tokens,
            marker_to_slot=marker_to_slot,
            slot_definitions=slot_definitions,
            match_scope=match_scope,
        )
    except GrammarFrameValidationError as exc:
        raise GrammarFrameValidationError(
            f"invalid grammar frame for {language} phrase {text!r}: {exc}"
        ) from exc
    if names or settings.matcher_mode == "grammar_v5":
        # Preserve the existing reviewed short-template gate independently
        # from the UD frame. Every authored literal is required by that frame,
        # while this separate count prevents a deliberately short template
        # from becoming a catch-all through its wildcard slot.
        anchor_tokens = sum(
            int("LOWER" in token or "LEMMA" in token) for token in pattern
        )
        if anchor_tokens < MIN_TEMPLATE_ANCHOR_TOKENS and not allow_short_anchor:
            raise ValueError(
                f"Phrase {text!r} has only {anchor_tokens} lexical anchor token(s) "
                f"outside its slot(s); a rule this short matches almost any "
                f"sentence containing the slot type at that position. Add more "
                f"anchor words, or set allow_short_anchor: true on this phrase "
                f"(dict form) if the short wording is confirmed safe."
            )
        if (
            settings.matcher_mode == "grammar_v5"
            and anchor_tokens < MIN_TEMPLATE_ANCHOR_TOKENS
            and match_scope != "full_utterance"
        ):
            raise ValueError(
                f"Short phrase {text!r} must declare match_scope: full_utterance"
            )
    grammar_frame["requires_verified_asset"] = any(
        isinstance(slot_definitions.get(name), dict)
        and str(slot_definitions[name].get("type")) == "asset_ref"
        for name in names
    )
    fixed_slots = {
        name: {
            index: marker
            for index, token in enumerate(tokens)
            if token.text == marker
        }
        for name, marker in markers.items()
    }
    self_matches = GrammarFrameMatcher(
        {"compile:self": grammar_frame},
        expected_schema=GRAMMAR_FRAME_SCHEMA_V5,
    )(
        tokens,
        fixed_slots=fixed_slots,
        require_fixed_asset_slots=bool(grammar_frame["requires_verified_asset"]),
    )
    if not self_matches:
        raise RuntimeError(
            f"Compiled UD grammar frame does not match its source phrase: {text!r}"
        )
    return pattern, bindings, analysis, grammar_frame


def _template_pattern_for(
    text: str,
    language: str,
    *,
    slot_definitions: dict[str, Any],
    backends: dict[str, LinguisticBackend],
    settings: NlpRoutingSettings,
    allow_short_anchor: bool = False,
    match_scope: str = "full_clause",
) -> tuple[
    list[dict[str, Any]],
    dict[str, dict[str, Any]],
    list[dict[str, Any]],
]:
    """Backward-compatible access to the linear artifacts used by tooling/tests."""

    pattern, bindings, analysis, _ = _compile_template(
        text,
        language,
        slot_definitions=slot_definitions,
        backends=backends,
        settings=settings,
        allow_short_anchor=allow_short_anchor,
        match_scope=match_scope,
    )
    return pattern, bindings, analysis


def _dataset_phrase_entries(
    dataset: dict[str, Any],
    path: Path,
    settings: NlpRoutingSettings,
) -> list[tuple[str, str, int, int, object]]:
    """Flatten prioritized phrase sets while preserving the legacy phrases form."""

    phrase_sets: list[dict[str, Any]] = []
    if "phrases" in dataset:
        phrase_sets.append(
            {
                "id": "default",
                "source": dataset.get("source", "manual"),
                "priority": dataset.get("priority", 0),
                "phrases": dataset.get("phrases"),
            }
        )
    configured_sets = dataset.get("phrase_sets", [])
    if not isinstance(configured_sets, list):
        raise ActionDefinitionError(f"Dataset phrase_sets must be a list: {path}")
    phrase_sets.extend(configured_sets)
    if not phrase_sets:
        raise ActionDefinitionError(f"Dataset requires phrases or phrase_sets: {path}")

    entries: list[tuple[str, str, int, int, object]] = []
    seen_ids: set[str] = set()
    for phrase_set in phrase_sets:
        if not isinstance(phrase_set, dict):
            raise ActionDefinitionError(f"Invalid phrase set in {path}")
        set_id = str(phrase_set.get("id", "")).strip()
        if not set_id or not re.fullmatch(r"[A-Za-z0-9_-]+", set_id):
            raise ActionDefinitionError(f"Invalid phrase set id in {path}")
        if set_id in seen_ids:
            raise ActionDefinitionError(f"Duplicate phrase set id {set_id!r}: {path}")
        seen_ids.add(set_id)
        source = str(phrase_set.get("source", "manual")).strip().lower()
        if source not in settings.source_priorities:
            raise ActionDefinitionError(f"Unknown dataset source {source!r}: {path}")
        phrases = phrase_set.get("phrases")
        if not isinstance(phrases, list) or not phrases:
            raise ActionDefinitionError(f"Phrase set {set_id!r} requires phrases: {path}")
        source_priority = int(settings.source_priorities[source])
        set_priority = int(phrase_set.get("priority", 0))
        entries.extend(
            (set_id, source, source_priority, set_priority, phrase)
            for phrase in phrases
        )
    return entries


def compile_action_catalog(
    source_dir: Path,
    actions_dir: Path,
    output_file: Path,
    *,
    tool_catalog_file: Path,
    report_file: Path | None = None,
    settings: NlpRoutingSettings | None = None,
) -> dict[str, Any]:
    """Compile multilingual phrases and transparent Action DSL into one artifact."""

    settings = settings or NlpRoutingSettings()
    tool_catalog = load_tool_catalog(tool_catalog_file)
    actions = load_action_definitions(actions_dir, tool_catalog=tool_catalog)
    required_languages = set(settings.supported_languages)
    source_hash = hashlib.sha256()
    rules: list[dict[str, Any]] = []
    backends: dict[str, LinguisticBackend] = {}
    conflicts: list[dict[str, object]] = []
    deduplicated_rules = 0
    unresolved_conflicts: list[dict[str, object]] = []
    signatures: dict[
        tuple[str, str], tuple[str, str, tuple[int, int, int, int]]
    ] = {}
    phrase_counts: dict[str, dict[str, int]] = {}

    hash_root = actions_dir.parent
    for path in sorted([*actions_dir.glob("*.yml"), *source_dir.rglob("*.yml"), tool_catalog_file]):
        source_hash.update(str(path.relative_to(hash_root)).encode())
        source_hash.update(path.read_bytes())
    evidence_rules = compile_evidence_requirement_rules()
    source_hash.update(
        json.dumps(evidence_rules, ensure_ascii=False, sort_keys=True).encode()
    )
    # Settings that change the compiled patterns must invalidate the artifact.
    source_hash.update(
        json.dumps(
            {
                "lemma_overrides": settings.lemma_overrides,
                "stanza_model_packages": settings.stanza_model_packages,
                "stanza_resources_version": settings.stanza_resources_version,
                "stanza_processors_by_language": (
                    settings.stanza_processors_by_language
                ),
                "source_priorities": settings.source_priorities,
                "supported_languages": sorted(settings.supported_languages),
                "emit_compilation_analysis": settings.emit_compilation_analysis,
                "grammar_frame_schema": GRAMMAR_FRAME_SCHEMA_V5,
                "syntax_standards": _syntax_standards(settings),
                "matcher_mode": settings.matcher_mode,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode()
    )

    for action_id, action in sorted(actions.items()):
        action_filename = f"{action_id}.yml"
        available = {
            language
            for language in required_languages
            if (source_dir / language / action_filename).is_file()
        }
        missing = sorted(required_languages - available)
        if missing:
            raise ActionDefinitionError(
                f"Action {action_id} is missing language datasets: {', '.join(missing)}"
            )
        phrase_counts[action_id] = {}
        for language in sorted(required_languages):
            path = source_dir / language / action_filename
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            dataset = raw if isinstance(raw, dict) else {}
            if str(dataset.get("schema", "")) != "nerdush-intent-dataset/v2":
                raise ActionDefinitionError(f"Invalid dataset schema: {path}")
            if str(dataset.get("action_id", "")) != action_id:
                raise ActionDefinitionError(f"Dataset action_id does not match filename: {path}")
            if str(dataset.get("language", "")).lower() != language:
                raise ActionDefinitionError(f"Dataset language does not match directory: {path}")
            action_priority = int(action.get("priority", 0))
            phrase_entries = _dataset_phrase_entries(dataset, path, settings)
            emitted = 0
            for number, entry in enumerate(phrase_entries, start=1):
                phrase_set, source, source_priority, set_priority, phrase = entry
                if isinstance(phrase, str):
                    text = phrase.strip()
                    manual_pattern = None
                    phrase_priority = set_priority
                    allow_short_anchor = False
                    match_scope = "full_clause"
                elif isinstance(phrase, dict):
                    text = str(phrase.get("text", "")).strip()
                    manual_pattern = phrase.get("pattern")
                    phrase_priority = int(phrase.get("priority", set_priority))
                    allow_short_anchor = bool(
                        phrase.get("allow_short_anchor", False)
                    )
                    match_scope = str(
                        phrase.get("match_scope", "full_clause")
                    ).strip()
                else:
                    raise ActionDefinitionError(f"Invalid phrase in {path}")
                if not text:
                    raise ActionDefinitionError(f"Empty phrase in {path}")
                if manual_pattern is None:
                    pattern, bindings, analysis, grammar_frame = _compile_template(
                        text,
                        language,
                        slot_definitions=dict(action.get("slots", {})),
                        backends=backends,
                        settings=settings,
                        allow_short_anchor=allow_short_anchor,
                        match_scope=match_scope,
                    )
                    pattern_mode = "lemma-slots"
                else:
                    pattern = manual_pattern
                    bindings = dict(phrase.get("slot_bindings", {}))
                    protected = _SLOT.sub("NERDUSHSLOTTOKEN", text)
                    analysis = _analysis(
                        _backend_for(
                            language,
                            backends,
                            protected,
                            settings=settings,
                        ).tokens
                    )
                    pattern_mode = "manual"
                    grammar_frame = (
                        dict(phrase.get("grammar_frame"))
                        if isinstance(phrase.get("grammar_frame"), dict)
                        else None
                    )
                if not isinstance(pattern, list) or not pattern or not all(
                    isinstance(token, dict) for token in pattern
                ):
                    raise ActionDefinitionError(f"Invalid compatibility pattern in {path}")
                # grammar_v5 executes the UD frame, not the retained linear
                # compatibility pattern. Conflict detection must therefore
                # compare the same contract the runtime matcher consumes.
                signature = json.dumps(
                    grammar_frame, ensure_ascii=False, sort_keys=True
                )
                signature_key = (language, signature)
                rule_id = f"{action_id}:{language}:{number}"
                rank = (
                    source_priority,
                    action_priority,
                    phrase_priority,
                    len(pattern),
                )
                existing = signatures.get(signature_key)
                if existing is not None:
                    if existing[0] == action_id and settings.matcher_mode == "grammar_v5":
                        conflicts.append(
                            {
                                "language": language,
                                "action_id": action_id,
                                "rule_id": rule_id,
                                "conflicts_with": existing[1],
                                "status": "equivalent_same_action",
                                "winner": existing[1],
                            }
                        )
                        deduplicated_rules += 1
                        continue
                    if existing[0] != action_id:
                        conflict = {
                            "language": language,
                            "action_id": action_id,
                            "rule_id": rule_id,
                            "conflicts_with": existing[1],
                            "status": "unresolved" if rank == existing[2] else "resolved",
                            "winner": (
                                ""
                                if rank == existing[2]
                                else rule_id if rank > existing[2] else existing[1]
                            ),
                        }
                        conflicts.append(conflict)
                        if rank == existing[2]:
                            unresolved_conflicts.append(conflict)
                else:
                    signatures[signature_key] = (action_id, rule_id, rank)
                source_text = text
                source_file = str(path.relative_to(hash_root))
                fingerprint_payload = {
                    "action_id": action_id,
                    "language": language,
                    "phrase_set": phrase_set,
                    "source_text": source_text,
                    "grammar_frame": grammar_frame,
                }
                rule_fingerprint = hashlib.sha256(
                    json.dumps(
                        fingerprint_payload,
                        ensure_ascii=False,
                        sort_keys=True,
                    ).encode()
                ).hexdigest()
                rule_payload = {
                    "rule_id": rule_id,
                    "path_id": action_id,
                    "action_id": action_id,
                    "destination": "deterministic_action",
                    "language": language,
                    "source": source,
                    "phrase_set": phrase_set,
                    "source_priority": source_priority,
                    "action_priority": action_priority,
                    "phrase_priority": phrase_priority,
                    "priority": action_priority,
                    "pattern_mode": pattern_mode,
                    "source_text": source_text,
                    "source_file": source_file,
                    "source_position": number,
                    "rule_fingerprint": rule_fingerprint,
                    "pattern": pattern,
                    "grammar_frame": grammar_frame,
                    "slot_bindings": bindings,
                    "policy": dict(action.get("policy", {})),
                }
                if (
                    settings.matcher_mode != "grammar_v5"
                    or settings.emit_compilation_analysis
                ):
                    rule_payload["analysis"] = analysis
                rules.append(rule_payload)
                emitted += 1
            phrase_counts[action_id][language] = emitted

    if unresolved_conflicts:
        details = ", ".join(
            f"{item['rule_id']}={item['conflicts_with']}"
            for item in unresolved_conflicts[:10]
        )
        raise ActionDefinitionError(f"Unresolved cross-action NLP pattern conflicts: {details}")
    rules.sort(
        key=lambda rule: (
            str(rule["language"]),
            -int(rule["source_priority"]),
            -int(rule["action_priority"]),
            -int(rule["phrase_priority"]),
            -len(rule["pattern"]),
            str(rule["action_id"]),
            str(rule["rule_id"]),
        )
    )
    compiled = {
        "schema": CATALOG_SCHEMA,
        "rules_version": settings.rules_version,
        "source_hash": source_hash.hexdigest(),
        "compiler": {
            "schema_version": 10,
            "stanza_version": _installed_package_version("stanza"),
            "stanza_resources_version": settings.stanza_resources_version,
            "normative_syntax": UD_STANDARD,
            "syntax_standards": _syntax_standards(settings),
            "grammar_frame_schema": GRAMMAR_FRAME_SCHEMA_V5,
            "matcher_mode": settings.matcher_mode,
            "analysis_emitted": (
                settings.matcher_mode != "grammar_v5"
                or settings.emit_compilation_analysis
            ),
        },
        "linguistic_backends": {
            language: _backend_metadata(language, backends, settings)
            for language in sorted(required_languages)
        },
        "actions": [actions[action_id] for action_id in sorted(actions)],
        "evidence_rules": evidence_rules,
        "rules": rules,
    }
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(
        yaml.safe_dump(compiled, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    report = {
        "schema": "nerdush-action-compilation-report/v2",
        "rules_version": settings.rules_version,
        "source_hash": compiled["source_hash"],
        "actions": len(actions),
        "rules": len(rules),
        "phrases": phrase_counts,
        "conflicts": conflicts,
        "deduplicated_rules": deduplicated_rules,
        "languages": sorted(required_languages),
        "normative_syntax": compiled["compiler"]["normative_syntax"],
        "syntax_standards": compiled["compiler"]["syntax_standards"],
    }
    if report_file is not None:
        report_file.parent.mkdir(parents=True, exist_ok=True)
        report_file.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return compiled


def _installed_package_version(name: str) -> str:
    """Return reproducibility metadata without making test stubs install Stanza."""

    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "unavailable"


# Produce compile datasets for deterministic request routing.
def compile_datasets(
    source_dir: Path,
    output_file: Path,
    *,
    settings: NlpRoutingSettings | None = None,
) -> dict[str, Any]:
    settings = settings or NlpRoutingSettings()
    rules: list[dict[str, Any]] = []
    source_hash = hashlib.sha256()
    backends: dict[str, LinguisticBackend] = {}
    used_languages: set[str] = set()

    for path in sorted(source_dir.rglob("*.yml")):
        source_hash.update(path.read_bytes())
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError(f"Dataset must be a mapping: {path}")
        path_id = str(raw.get("path_id", "")).strip()
        destination = str(raw.get("destination", "")).strip()
        action_priority = int(raw.get("priority", 0))
        source = str(raw.get("source", "manual")).strip().lower()
        if source not in settings.source_priorities:
            raise ValueError(f"Unknown dataset source {source!r}: {path}")
        source_priority = int(settings.source_priorities[source])
        pattern_mode_default = str(raw.get("pattern_mode", "lemma")).strip().lower()
        if not path_id or not destination:
            raise ValueError(f"Dataset requires path_id and destination: {path}")
        language_default = str(
            raw.get("language") or _language_from_path(path, source_dir)
        ).strip().lower()
        examples = raw.get("examples", [])
        if not isinstance(examples, list) or not examples:
            raise ValueError(f"Dataset requires one or more examples: {path}")

        for number, example in enumerate(examples, start=1):
            if isinstance(example, str):
                text, language, pattern = example, language_default, None
                pattern_mode = pattern_mode_default
                phrase_priority = 0
            elif isinstance(example, dict):
                text = str(example.get("text", "")).strip()
                language = str(
                    example.get("language") or language_default
                ).strip().lower()
                pattern = example.get("pattern")
                phrase_priority = int(example.get("priority", 0))
                pattern_mode = str(
                    example.get("pattern_mode") or pattern_mode_default
                ).strip().lower()
            else:
                raise TypeError(f"Invalid example in {path}")
            if not text or not language:
                raise ValueError(f"Example requires text and language: {path}")
            if not settings.stanza_model_packages.get(language, "").strip():
                raise ValueError(
                    f"No Stanza model is configured for dataset language: {language}"
                )
            if pattern is None:
                pattern, analysis = _pattern_for(
                    text,
                    language,
                    pattern_mode=pattern_mode,
                    backends=backends,
                    settings=settings,
                )
            else:
                pattern_mode = "manual"
                analysis = _analysis(
                    _backend_for(
                        language, backends, text, settings=settings
                    ).tokens
                )
            if (
                not isinstance(pattern, list)
                or not pattern
                or not all(isinstance(token, dict) for token in pattern)
            ):
                raise ValueError(f"Invalid compatibility pattern in {path}")
            used_languages.add(language)
            rules.append(
                {
                    "rule_id": f"{path_id}:{language}:{number}",
                    "path_id": path_id,
                    "destination": destination,
                    "language": language,
                    "source": source,
                    "source_priority": source_priority,
                    "action_priority": action_priority,
                    "phrase_priority": phrase_priority,
                    "priority": action_priority,
                    "pattern_mode": pattern_mode,
                    "pattern": pattern,
                    "analysis": analysis,
                    "evidence_profile": str(raw.get("evidence_profile", "none")),
                    "tool_group": str(raw.get("tool_group", "none")),
                    "delegation_policy": str(
                        raw.get("delegation_policy", "disallowed")
                    ),
                    "policy": (
                        dict(raw.get("policy"))
                        if isinstance(raw.get("policy"), dict)
                        else {}
                    ),
                }
            )

    rules.sort(
        key=lambda rule: (
            str(rule["language"]),
            -int(rule["source_priority"]),
            -int(rule["action_priority"]),
            -int(rule["phrase_priority"]),
            -len(rule["pattern"]),
            str(rule["path_id"]),
            str(rule["rule_id"]),
        )
    )
    compiled = {
        "rules_version": settings.rules_version,
        "source_hash": source_hash.hexdigest(),
        "linguistic_backends": {
            language: _backend_metadata(language, backends, settings)
            for language in sorted(used_languages)
        },
        "rules": rules,
    }
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(
        yaml.safe_dump(compiled, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return compiled


# Run the command-line entry point for this module.
def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compile controlled NLP datasets into Stanza UD grammar frames."
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source-dir", type=Path)
    parser.add_argument("--actions-dir", type=Path)
    parser.add_argument("--tool-catalog", type=Path)
    parser.add_argument("--report-file", type=Path)
    parser.add_argument(
        "--force",
        action="store_true",
        help="Recompile even when the persistent catalog manifest matches.",
    )
    args = parser.parse_args()

    settings = load_nlp_routing_settings(args.config)
    ensure_stanza_models(
        model_dir=settings.stanza_model_dir,
        resources_version=settings.stanza_resources_version,
        packages={
            language: settings.stanza_model_packages[language]
            for language in sorted(settings.supported_languages)
        },
        processors={
            language: settings.stanza_processors_by_language[language]
            for language in sorted(settings.supported_languages)
        },
        allow_download=settings.stanza_auto_download,
    )
    output_file = Path(settings.selected_compiled_rules_file)
    if not output_file.is_absolute():
        output_file = args.config.parent / output_file

    # Produce configured path for deterministic request routing.
    def configured_path(value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() else args.config.parent / path

    source_dir = args.source_dir or configured_path(settings.datasets_dir)
    actions_dir = args.actions_dir or configured_path(settings.actions_dir)
    tool_catalog = args.tool_catalog or configured_path(settings.tool_catalog_file)
    report_file = args.report_file or configured_path(
        settings.selected_compilation_report_file
    )
    if settings.rules_version == "v2":
        manifest_file = configured_path(
            settings.selected_compilation_manifest_file
        )
        status = ensure_compiled_catalog(
            source_dir=source_dir,
            actions_dir=actions_dir,
            output_file=output_file,
            tool_catalog_file=tool_catalog,
            report_file=report_file,
            manifest_file=manifest_file,
            model_manifest_file=(
                Path(settings.stanza_model_dir)
                / STANZA_MODEL_MANIFEST_FILENAME
            ),
            settings=settings,
            compiler=compile_action_catalog,
            force=args.force,
        )
        result = yaml.safe_load(output_file.read_text(encoding="utf-8"))
        cache_state = "rebuilt" if status.refreshed else "hit"
    else:
        result = compile_datasets(source_dir, output_file, settings=settings)
        cache_state = "not-applicable"
    print(
        f"compiled_rules={len(result['rules'])} output={output_file} "
        f"cache={cache_state}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
