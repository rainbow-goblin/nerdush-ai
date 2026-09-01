from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import yaml

from nerdush.config import NlpRoutingSettings, load_nlp_routing_settings

_LITERAL_TOKEN = re.compile(r"^(?:[A-Za-z]+)?\d[\w.:/_-]*$|^(?:\d+[\w.:/_-]*)$")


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


def _lemma_pattern(tokens: list[dict[str, str]] | object) -> list[dict[str, str]]:
    pattern: list[dict[str, str]] = []
    for token in tokens:
        if _is_punctuation(token):
            continue
        text = str(token["text"]) if isinstance(token, dict) else str(token.text)
        lemma = str(token["lemma"]) if isinstance(token, dict) else str(token.lemma_)
        if not text or not lemma:
            raise RuntimeError("Full linguistic model returned an empty token or lemma")
        pattern.append({"LOWER": text.lower()} if _is_literal(token) else {"LEMMA": lemma})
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
) -> list[dict[str, str]]:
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
    parser.add_argument("--source-dir", type=Path, required=True)
    args = parser.parse_args()

    settings = load_nlp_routing_settings(args.config)
    output_file = Path(settings.compiled_rules_file)
    if not output_file.is_absolute():
        output_file = args.config.parent / output_file
    result = compile_datasets(args.source_dir, output_file, settings=settings)
    print(f"compiled_rules={len(result['rules'])} output={output_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
