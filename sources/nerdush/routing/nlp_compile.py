from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from typing import Any

import yaml


def _language_from_path(path: Path, root: Path) -> str:
    relative = path.relative_to(root)
    return relative.parts[0].lower() if len(relative.parts) > 1 else ""


def _exact_pattern(text: str, language: str) -> list[dict[str, str]]:
    import spacy

    try:
        nlp = spacy.blank(language)
    except Exception:
        nlp = spacy.blank("xx")
    return [{"LOWER": token.lower_} for token in nlp.make_doc(text) if not token.is_space]


def compile_datasets(source_dir: Path, output_file: Path, *, rules_version: str) -> dict[str, Any]:
    rules: list[dict[str, Any]] = []
    source_hash = hashlib.sha256()
    for path in sorted(source_dir.rglob("*.yml")):
        source_hash.update(path.read_bytes())
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Dataset must be a mapping: {path}")
        path_id = str(raw.get("path_id", "")).strip()
        destination = str(raw.get("destination", "")).strip()
        priority = int(raw.get("priority", 0))
        if not path_id or not destination:
            raise ValueError(f"Dataset requires path_id and destination: {path}")
        language_default = str(raw.get("language") or _language_from_path(path, source_dir)).strip().lower()
        examples = raw.get("examples", [])
        if not isinstance(examples, list) or not examples:
            raise ValueError(f"Dataset requires one or more examples: {path}")
        for number, example in enumerate(examples, start=1):
            if isinstance(example, str):
                text, language, pattern = example, language_default, None
            elif isinstance(example, dict):
                text = str(example.get("text", "")).strip()
                language = str(example.get("language") or language_default).strip().lower()
                pattern = example.get("pattern")
            else:
                raise ValueError(f"Invalid example in {path}")
            if not text or not language:
                raise ValueError(f"Example requires text and language: {path}")
            if pattern is None:
                pattern = _exact_pattern(text, language)
            if not isinstance(pattern, list) or not pattern or not all(isinstance(token, dict) for token in pattern):
                raise ValueError(f"Invalid SpaCy pattern in {path}")
            rules.append(
                {
                    "rule_id": f"{path_id}:{language}:{number}",
                    "path_id": path_id,
                    "destination": destination,
                    "language": language,
                    "priority": priority,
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
    compiled = {
        "rules_version": rules_version,
        "source_hash": source_hash.hexdigest(),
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
    args = parser.parse_args()
    result = compile_datasets(args.source_dir, args.output_file, rules_version=args.rules_version)
    print(f"compiled_rules={len(result['rules'])} output={args.output_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
