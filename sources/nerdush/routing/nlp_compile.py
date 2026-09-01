from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import yaml

from nerdush.linguistic_models import SPACY_LANGUAGE_MODELS

_HEBREW_WORKER_DEFAULT = "/opt/nerdush/hebrew-nlp/bin/python"
_LITERAL_TOKEN = re.compile(r"^(?:[A-Za-z]+)?\d[\w.:/_-]*$|^(?:\d+[\w.:/_-]*)$")


def _language_from_path(path: Path, root: Path) -> str:
    relative = path.relative_to(root)
    return relative.parts[0].lower() if len(relative.parts) > 1 else ""


def _is_literal(token: object) -> bool:
    text = str(token["text"]) if isinstance(token, dict) else str(token.text)
    return bool(
        (bool(getattr(token, "like_num", False)) if not isinstance(token, dict) else text.isdigit())
        or _LITERAL_TOKEN.fullmatch(text)
        or text.startswith(("/", "--"))
        or "." in text
        or "_" in text
    )


def _spacy_doc(text: str, language: str, models: dict[str, object]):
    import spacy

    if language not in SPACY_LANGUAGE_MODELS:
        raise ValueError(f"No full SpaCy model is registered for language: {language}")
    nlp = models.get(language)
    if nlp is None:
        model_name = SPACY_LANGUAGE_MODELS[language]
        try:
            nlp = spacy.load(model_name)
        except Exception as exc:  # noqa: BLE001 - compilation must fail closed
            raise RuntimeError(
                f"Full SpaCy model is unavailable for {language}: {model_name}"
            ) from exc
        models[language] = nlp
    return nlp(text)


def _hebrew_tokens(
    text: str,
    *,
    worker_python: str,
    hebrew_model: str,
) -> list[dict[str, str]]:
    script = Path(__file__).with_name("hebspacy_worker.py")
    payload = json.dumps(
        {"text": text, "model": hebrew_model, "prepare": False},
        ensure_ascii=False,
    )
    try:
        completed = subprocess.run(
            [worker_python, str(script)],
            input=payload,
            text=True,
            capture_output=True,
            timeout=120,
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


def _lemma_pattern(tokens: list[dict[str, str]] | object) -> list[dict[str, str]]:
    pattern: list[dict[str, str]] = []
    for token in tokens:
        if (
            bool(getattr(token, "is_space", False))
            or bool(getattr(token, "is_punct", False))
            or (isinstance(token, dict) and token.get("pos") == "PUNCT")
        ):
            continue
        text = str(token["text"]) if isinstance(token, dict) else str(token.text)
        lemma = str(token["lemma"]) if isinstance(token, dict) else str(token.lemma_)
        if not text or not lemma:
            raise RuntimeError("Full linguistic model returned an empty token or lemma")
        pattern.append({"LOWER": text.lower()} if _is_literal(token) else {"LEMMA": lemma})
    if not pattern:
        raise ValueError("Example contains no matchable linguistic tokens")
    return pattern


def _exact_pattern(text: str, language: str, *, models: dict[str, object]) -> list[dict[str, str]]:
    """Compile a default example with a full model; no blank-language fallback."""

    if language == "he":
        raise ValueError("Hebrew patterns must be compiled through the Hebrew worker")
    return _lemma_pattern(_spacy_doc(text, language, models))


def _pattern_for(
    text: str,
    language: str,
    *,
    pattern_mode: str,
    models: dict[str, object],
    hebrew_worker_python: str,
    hebrew_model: str,
) -> list[dict[str, str]]:
    if pattern_mode == "exact":
        if language == "he":
            tokens: object = _hebrew_tokens(
                text,
                worker_python=hebrew_worker_python,
                hebrew_model=hebrew_model,
            )
        else:
            tokens = _spacy_doc(text, language, models)
        return [
            {
                "LOWER": (
                    str(token["text"]).lower()
                    if isinstance(token, dict)
                    else token.lower_
                )
            }
            for token in tokens
            if not (
                bool(getattr(token, "is_space", False))
                or bool(getattr(token, "is_punct", False))
                or (isinstance(token, dict) and token.get("pos") == "PUNCT")
            )
        ]
    if pattern_mode != "lemma":
        raise ValueError(f"Unsupported pattern_mode: {pattern_mode}")
    if language == "he":
        return _lemma_pattern(
            _hebrew_tokens(
                text,
                worker_python=hebrew_worker_python,
                hebrew_model=hebrew_model,
            )
        )
    return _exact_pattern(text, language, models=models)


def compile_datasets(
    source_dir: Path,
    output_file: Path,
    *,
    rules_version: str,
    hebrew_worker_python: str = _HEBREW_WORKER_DEFAULT,
    hebrew_model: str = "he_ner_news_trf",
) -> dict[str, Any]:
    rules: list[dict[str, Any]] = []
    source_hash = hashlib.sha256()
    models: dict[str, object] = {}
    used_languages: set[str] = set()
    for path in sorted(source_dir.rglob("*.yml")):
        source_hash.update(path.read_bytes())
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Dataset must be a mapping: {path}")
        path_id = str(raw.get("path_id", "")).strip()
        destination = str(raw.get("destination", "")).strip()
        priority = int(raw.get("priority", 0))
        pattern_mode_default = str(raw.get("pattern_mode", "lemma")).strip().lower()
        if not path_id or not destination:
            raise ValueError(f"Dataset requires path_id and destination: {path}")
        language_default = str(raw.get("language") or _language_from_path(path, source_dir)).strip().lower()
        examples = raw.get("examples", [])
        if not isinstance(examples, list) or not examples:
            raise ValueError(f"Dataset requires one or more examples: {path}")
        for number, example in enumerate(examples, start=1):
            if isinstance(example, str):
                text, language, pattern = example, language_default, None
                pattern_mode = pattern_mode_default
            elif isinstance(example, dict):
                text = str(example.get("text", "")).strip()
                language = str(example.get("language") or language_default).strip().lower()
                pattern = example.get("pattern")
                pattern_mode = str(example.get("pattern_mode") or pattern_mode_default).strip().lower()
            else:
                raise ValueError(f"Invalid example in {path}")
            if not text or not language:
                raise ValueError(f"Example requires text and language: {path}")
            if pattern is None:
                pattern = _pattern_for(
                    text,
                    language,
                    pattern_mode=pattern_mode,
                    models=models,
                    hebrew_worker_python=hebrew_worker_python,
                    hebrew_model=hebrew_model,
                )
            else:
                pattern_mode = "manual"
            if not isinstance(pattern, list) or not pattern or not all(isinstance(token, dict) for token in pattern):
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
                    "delegation_policy": str(raw.get("delegation_policy", "disallowed")),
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
        "rules_version": rules_version,
        "source_hash": source_hash.hexdigest(),
        "linguistic_backends": {
            language: (
                {"backend": "hebpipe+hebspacy", "model": "hebpipe-v4"}
                if language == "he"
                else {"backend": "spacy", "model": SPACY_LANGUAGE_MODELS[language]}
            )
            for language in sorted(used_languages)
        },
        "rules": rules,
    }
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(yaml.safe_dump(compiled, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return compiled


def main() -> int:
    parser = argparse.ArgumentParser(description="Compile controlled NLP routing datasets into SpaCy Matcher rules.")
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--output-file", type=Path, required=True)
    parser.add_argument("--rules-version", default="v1")
    parser.add_argument("--hebrew-worker-python", default=_HEBREW_WORKER_DEFAULT)
    parser.add_argument("--hebrew-model", default="he_ner_news_trf")
    args = parser.parse_args()
    result = compile_datasets(
        args.source_dir,
        args.output_file,
        rules_version=args.rules_version,
        hebrew_worker_python=args.hebrew_worker_python,
        hebrew_model=args.hebrew_model,
    )
    print(f"compiled_rules={len(result['rules'])} output={args.output_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
