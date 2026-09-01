"""JSON-lines worker for the isolated HebSpaCy runtime."""

from __future__ import annotations

import json
import sys
from typing import Any


def _result(text: str, model_name: str) -> dict[str, Any]:
    import hebspacy  # noqa: F401 - registers HebSpaCy pipeline components
    import spacy

    nlp = spacy.load(model_name)
    doc = nlp(text)
    return {
        "tokens": [token.text for token in doc if not token.is_space],
        "entities": [
            {"label": entity.label_, "start": entity.start, "end": entity.end}
            for entity in doc.ents
        ],
        "model": model_name,
    }


def main() -> int:
    payload = json.loads(sys.stdin.read())
    if not isinstance(payload, dict):
        raise ValueError("HebSpaCy worker input must be a JSON object")
    text = str(payload.get("text", ""))
    model_name = str(payload.get("model", "he_ner_news_trf"))
    print(json.dumps(_result(text, model_name), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
