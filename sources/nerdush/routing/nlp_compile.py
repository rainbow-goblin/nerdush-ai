from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import re
import subprocess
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

_LITERAL_TOKEN = re.compile(r"^(?:[A-Za-z]+)?\d[\w.:/_-]*$|^(?:\d+[\w.:/_-]*)$")
_SLOT = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _language_from_path(path: Path, root: Path) -> str:
    relative = path.relative_to(root)
    return relative.parts[0].lower() if len(relative.parts) > 1 else ""


def _is_literal(token: object) -> bool:
    text = str(token["text"]) if isinstance(token, dict) else str(token.text)
    return bool(
        (
            bool(getattr(token, "like_num", False))
            if not isinstance(token, dict)
            else text.isdigit()
        )
        or _LITERAL_TOKEN.fullmatch(text)
        or text.startswith(("/", "--"))
        or "." in text
        or "_" in text
    )


def _spacy_doc(
    text: str,
    language: str,
    models: dict[str, object],
    language_models: dict[str, str],
):
    import spacy

    model_name = language_models.get(language, "").strip()
    if not model_name:
        raise ValueError(f"No full SpaCy model is configured for language: {language}")
    nlp = models.get(language)
    if nlp is None:
        try:
            nlp = spacy.load(model_name)
        except Exception as exc:
            raise RuntimeError(
                f"Full SpaCy model is unavailable for {language}: {model_name}"
            ) from exc
        models[language] = nlp
    return nlp(text)


def _hebrew_tokens(
    text: str,
    *,
    settings: NlpRoutingSettings,
) -> list[dict[str, str]]:
    script = Path(__file__).with_name("hebspacy_worker.py")
    payload = json.dumps(
        {
            "text": text,
            "model": settings.hebrew_model,
            "prepare": False,
        },
        ensure_ascii=False,
    )
    try:
        completed = subprocess.run(
            [settings.hebrew_worker_python, str(script)],
            input=payload,
            text=True,
            capture_output=True,
            timeout=settings.hebrew_worker_timeout_seconds,
            check=False,
        )
    except OSError as exc:
        raise RuntimeError("Hebrew linguistic worker is unavailable") from exc
    if completed.returncode != 0:
        raise RuntimeError("Hebrew linguistic worker failed during compilation")
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Hebrew linguistic worker returned invalid JSON") from exc
    tokens = result.get("tokens") if isinstance(result, dict) else None
    if not isinstance(tokens, list) or not all(
        isinstance(token, dict)
        and all(
            isinstance(token.get(field), str) and token[field].strip()
            for field in ("text", "lemma", "pos")
        )
        for token in tokens
    ):
        raise RuntimeError("Hebrew linguistic worker returned invalid morphology")
    return [dict(token) for token in tokens]


def _is_punctuation(token: object) -> bool:
    return bool(
        getattr(token, "is_space", False)
        or getattr(token, "is_punct", False)
        or (isinstance(token, dict) and token.get("pos") == "PUNCT")
    )


def _lemma_constraint(lemma: str) -> dict[str, dict[str, str]]:
    """Match morphology independently of sentence-initial capitalization."""

    return {"LEMMA": {"REGEX": f"(?i)^{re.escape(lemma)}$"}}


def _lemma_pattern(tokens: list[dict[str, str]] | object) -> list[dict[str, Any]]:
    pattern: list[dict[str, Any]] = []
    for token in tokens:
        if _is_punctuation(token):
            continue
        text = str(token["text"]) if isinstance(token, dict) else str(token.text)
        lemma = str(token["lemma"]) if isinstance(token, dict) else str(token.lemma_)
        if not text or not lemma:
            raise RuntimeError("Full linguistic model returned an empty token or lemma")
        pattern.append(
            {"LOWER": text.lower()} if _is_literal(token) else _lemma_constraint(lemma)
        )
    if not pattern:
        raise ValueError("Example contains no matchable linguistic tokens")
    return pattern


def _pattern_for(
    text: str,
    language: str,
    *,
    pattern_mode: str,
    models: dict[str, object],
    settings: NlpRoutingSettings,
) -> list[dict[str, Any]]:
    if language == "he":
        tokens: object = _hebrew_tokens(text, settings=settings)
    else:
        tokens = _spacy_doc(text, language, models, settings.language_models)

    if pattern_mode == "exact":
        return [
            {
                "LOWER": (
                    str(token["text"]).lower()
                    if isinstance(token, dict)
                    else token.lower_
                )
            }
            for token in tokens
            if not _is_punctuation(token)
        ]
    if pattern_mode != "lemma":
        raise ValueError(f"Unsupported pattern_mode: {pattern_mode}")
    return _lemma_pattern(tokens)


def _template_pattern_for(
    text: str,
    language: str,
    *,
    slot_definitions: dict[str, Any],
    models: dict[str, object],
    settings: NlpRoutingSettings,
) -> tuple[
    list[dict[str, Any]],
    dict[str, dict[str, Any]],
    list[dict[str, Any]],
]:
    """Compile a natural-language template while retaining typed slot positions."""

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

    markers = {name: f"NERDUSHSLOT{number}TOKEN" for number, name in enumerate(names)}
    protected = _SLOT.sub(lambda match: markers[match.group(1)], text)
    if language == "he":
        tokens: object = _hebrew_tokens(protected, settings=settings)
    else:
        tokens = _spacy_doc(protected, language, models, settings.language_models)

    marker_to_slot = {marker: name for name, marker in markers.items()}
    pattern: list[dict[str, Any]] = []
    bindings: dict[str, dict[str, Any]] = {}
    analysis: list[dict[str, Any]] = []
    seen_markers: set[str] = set()
    for token in tokens:
        if _is_punctuation(token):
            continue
        token_text = str(token["text"]) if isinstance(token, dict) else str(token.text)
        slot_name = marker_to_slot.get(token_text)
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
                }
            )
            seen_markers.add(slot_name)
            continue
        lemma = str(token["lemma"]) if isinstance(token, dict) else str(token.lemma_)
        if not lemma:
            raise RuntimeError("Full linguistic model returned an empty lemma")
        pattern.append(
            {"LOWER": token_text.lower()}
            if _is_literal(token)
            else _lemma_constraint(lemma)
        )
        analysis.append(
            {
                "text": token_text,
                "lemma": lemma,
                "pos": (
                    str(token.get("pos", ""))
                    if isinstance(token, dict)
                    else str(token.pos_)
                ),
                "morph": (
                    str(token.get("morph", ""))
                    if isinstance(token, dict)
                    else str(token.morph)
                ),
                "dep": "" if isinstance(token, dict) else str(token.dep_),
            }
        )
    if seen_markers != set(names):
        raise RuntimeError("Full linguistic model split or removed a slot marker")
    if not pattern:
        raise ValueError("Phrase contains no matchable tokens")
    return pattern, bindings, analysis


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
    models: dict[str, object] = {}
    conflicts: list[dict[str, str]] = []
    signatures: dict[tuple[str, str], tuple[str, str]] = {}
    phrase_counts: dict[str, dict[str, int]] = {}

    hash_root = actions_dir.parent
    for path in sorted([*actions_dir.glob("*.yml"), *source_dir.rglob("*.yml"), tool_catalog_file]):
        source_hash.update(str(path.relative_to(hash_root)).encode())
        source_hash.update(path.read_bytes())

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
            phrases = dataset.get("phrases")
            if not isinstance(phrases, list) or not phrases:
                raise ActionDefinitionError(f"Dataset requires phrases: {path}")
            emitted = 0
            for number, phrase in enumerate(phrases, start=1):
                if isinstance(phrase, str):
                    text = phrase.strip()
                    manual_pattern = None
                elif isinstance(phrase, dict):
                    text = str(phrase.get("text", "")).strip()
                    manual_pattern = phrase.get("pattern")
                else:
                    raise ActionDefinitionError(f"Invalid phrase in {path}")
                if not text:
                    raise ActionDefinitionError(f"Empty phrase in {path}")
                if manual_pattern is None:
                    pattern, bindings, analysis = _template_pattern_for(
                        text,
                        language,
                        slot_definitions=dict(action.get("slots", {})),
                        models=models,
                        settings=settings,
                    )
                    pattern_mode = "lemma-slots"
                else:
                    pattern = manual_pattern
                    bindings = dict(phrase.get("slot_bindings", {}))
                    analysis = list(phrase.get("analysis", []))
                    pattern_mode = "manual"
                if not isinstance(pattern, list) or not pattern or not all(
                    isinstance(token, dict) for token in pattern
                ):
                    raise ActionDefinitionError(f"Invalid SpaCy pattern in {path}")
                signature = json.dumps(pattern, ensure_ascii=False, sort_keys=True)
                signature_key = (language, signature)
                existing = signatures.get(signature_key)
                if existing is not None:
                    if existing[0] != action_id:
                        conflicts.append(
                            {
                                "language": language,
                                "action_id": action_id,
                                "rule_id": f"{action_id}:{language}:{number}",
                                "conflicts_with": existing[1],
                            }
                        )
                    continue
                rule_id = f"{action_id}:{language}:{number}"
                signatures[signature_key] = (action_id, rule_id)
                rules.append(
                    {
                        "rule_id": rule_id,
                        "path_id": action_id,
                        "action_id": action_id,
                        "destination": "deterministic_action",
                        "language": language,
                        "priority": int(action.get("priority", 0)),
                        "pattern_mode": pattern_mode,
                        "pattern": pattern,
                        "slot_bindings": bindings,
                        "analysis": analysis,
                        "policy": dict(action.get("policy", {})),
                    }
                )
                emitted += 1
            phrase_counts[action_id][language] = emitted

    if conflicts:
        details = ", ".join(
            f"{item['rule_id']}={item['conflicts_with']}" for item in conflicts[:10]
        )
        raise ActionDefinitionError(f"Cross-action NLP pattern conflicts: {details}")
    rules.sort(
        key=lambda rule: (
            str(rule["language"]),
            -int(rule["priority"]),
            str(rule["action_id"]),
            str(rule["rule_id"]),
        )
    )
    compiled = {
        "schema": CATALOG_SCHEMA,
        "rules_version": settings.rules_version,
        "source_hash": source_hash.hexdigest(),
        "compiler": {
            "schema_version": 2,
            "spacy_version": importlib.metadata.version("spacy"),
        },
        "linguistic_backends": {
            language: (
                {
                    "backend": f"{settings.hebrew_morphology_backend}+{settings.hebrew_backend}",
                    "morphology_model": settings.hebrew_morphology_model,
                    "ner_model": settings.hebrew_model,
                }
                if language == "he"
                else {
                    "backend": "spacy",
                    "model": settings.language_models[language],
                    "model_version": str(getattr(models.get(language), "meta", {}).get("version", "")),
                }
            )
            for language in sorted(required_languages)
        },
        "actions": [actions[action_id] for action_id in sorted(actions)],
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
        "languages": sorted(required_languages),
    }
    if report_file is not None:
        report_file.parent.mkdir(parents=True, exist_ok=True)
        report_file.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return compiled


def compile_datasets(
    source_dir: Path,
    output_file: Path,
    *,
    settings: NlpRoutingSettings | None = None,
) -> dict[str, Any]:
    settings = settings or NlpRoutingSettings()
    rules: list[dict[str, Any]] = []
    source_hash = hashlib.sha256()
    models: dict[str, object] = {}
    used_languages: set[str] = set()

    for path in sorted(source_dir.rglob("*.yml")):
        source_hash.update(path.read_bytes())
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError(f"Dataset must be a mapping: {path}")
        path_id = str(raw.get("path_id", "")).strip()
        destination = str(raw.get("destination", "")).strip()
        priority = int(raw.get("priority", 0))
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
            elif isinstance(example, dict):
                text = str(example.get("text", "")).strip()
                language = str(
                    example.get("language") or language_default
                ).strip().lower()
                pattern = example.get("pattern")
                pattern_mode = str(
                    example.get("pattern_mode") or pattern_mode_default
                ).strip().lower()
            else:
                raise TypeError(f"Invalid example in {path}")
            if not text or not language:
                raise ValueError(f"Example requires text and language: {path}")
            if language != "he" and not settings.language_models.get(language, "").strip():
                raise ValueError(
                    f"No full SpaCy model is configured for dataset language: {language}"
                )
            if pattern is None:
                pattern = _pattern_for(
                    text,
                    language,
                    pattern_mode=pattern_mode,
                    models=models,
                    settings=settings,
                )
            else:
                pattern_mode = "manual"
            if (
                not isinstance(pattern, list)
                or not pattern
                or not all(isinstance(token, dict) for token in pattern)
            ):
                raise ValueError(f"Invalid SpaCy pattern in {path}")
            used_languages.add(language)
            rules.append(
                {
                    "rule_id": f"{path_id}:{language}:{number}",
                    "path_id": path_id,
                    "destination": destination,
                    "language": language,
                    "priority": priority,
                    "pattern_mode": pattern_mode,
                    "pattern": pattern,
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
            -int(rule["priority"]),
            str(rule["path_id"]),
            str(rule["rule_id"]),
        )
    )
    compiled = {
        "rules_version": settings.rules_version,
        "source_hash": source_hash.hexdigest(),
        "linguistic_backends": {
            language: (
                {
                    "backend": (
                        f"{settings.hebrew_morphology_backend}+"
                        f"{settings.hebrew_backend}"
                    ),
                    "model": settings.hebrew_morphology_model,
                }
                if language == "he"
                else {
                    "backend": "spacy",
                    "model": settings.language_models[language],
                }
            )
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


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compile controlled NLP routing datasets into SpaCy Matcher rules."
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source-dir", type=Path)
    parser.add_argument("--actions-dir", type=Path)
    parser.add_argument("--tool-catalog", type=Path)
    parser.add_argument("--report-file", type=Path)
    args = parser.parse_args()

    settings = load_nlp_routing_settings(args.config)
    output_file = Path(settings.compiled_rules_file)
    if not output_file.is_absolute():
        output_file = args.config.parent / output_file
    def configured_path(value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() else args.config.parent / path

    source_dir = args.source_dir or configured_path(settings.datasets_dir)
    actions_dir = args.actions_dir or configured_path(settings.actions_dir)
    tool_catalog = args.tool_catalog or configured_path(settings.tool_catalog_file)
    report_file = args.report_file or configured_path(settings.compilation_report_file)
    if settings.rules_version == "v2":
        result = compile_action_catalog(
            source_dir,
            actions_dir,
            output_file,
            tool_catalog_file=tool_catalog,
            report_file=report_file,
            settings=settings,
        )
    else:
        result = compile_datasets(source_dir, output_file, settings=settings)
    print(f"compiled_rules={len(result['rules'])} output={output_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
