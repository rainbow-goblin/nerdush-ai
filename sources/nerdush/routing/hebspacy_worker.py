"""JSON worker combining HebSpaCy NER and HebPipe linguistic analysis."""

from __future__ import annotations

import importlib.util
import json
import site
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def _hebpipe_script() -> Path:
    candidates = [
        Path(directory) / "hebpipe" / "heb_pipe.py"
        for directory in site.getsitepackages()
    ]
    candidates.extend(
        Path(directory) / "hebpipe" / "heb_pipe.py"
        for directory in (site.getusersitepackages(),)
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise RuntimeError("hebpipe_script_not_found")


def _parse_conllu(path: Path) -> list[dict[str, str]]:
    tokens: list[dict[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        columns = line.split("\t")
        if len(columns) < 6 or "-" in columns[0] or "." in columns[0]:
            continue
        text, lemma, pos, morph = columns[1], columns[2], columns[3], columns[5]
        if not text or lemma in {"", "_"} or pos in {"", "_"}:
            raise RuntimeError("hebpipe_missing_linguistic_annotation")
        tokens.append(
            {
                "text": text,
                "lemma": lemma,
                "pos": pos,
                "morph": "" if morph == "_" else morph,
            }
        )
    return tokens


def _hebpipe_result(text: str, *, prepare: bool) -> list[dict[str, str]]:
    # The input and output are private temporary files. They are never logged or
    # retained after this process exits.
    with tempfile.TemporaryDirectory(prefix="nerdush-hebrew-") as directory:
        workspace = Path(directory)
        input_file = workspace / "input.txt"
        output_dir = workspace / "output"
        output_dir.mkdir()
        input_file.write_text(text or "בדיקה", encoding="utf-8")
        completed = subprocess.run(
            [
                sys.executable,
                str(_hebpipe_script()),
                "-wtpld",
                "-s",
                "auto",
                "--out",
                "conllu",
                "--dirout",
                str(output_dir),
                "--cpu",
                "--quiet",
                str(input_file),
            ],
            input="Y\n" if prepare else "N\n",
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=120,
        )
        if completed.returncode != 0:
            raise RuntimeError("hebpipe_execution_failed")
        outputs = sorted(output_dir.glob("*.conllu"))
        if len(outputs) != 1:
            raise RuntimeError("hebpipe_output_missing")
        tokens = _parse_conllu(outputs[0])
        if text.strip() and not tokens:
            raise RuntimeError("hebpipe_empty_tokens")
        return tokens


def _result(text: str, model_name: str, *, prepare: bool) -> dict[str, Any]:
    import hebspacy  # noqa: F401 - registers HebSpaCy pipeline components
    import spacy

    nlp = spacy.load(model_name)
    doc = nlp(text or "בדיקה")
    tokens = _hebpipe_result(text, prepare=prepare)
    return {
        "tokens": tokens,
        "entities": [
            {"label": entity.label_, "start": entity.start, "end": entity.end}
            for entity in doc.ents
        ],
        "model": model_name,
        "morphology_backend": "hebpipe",
    }


def main() -> int:
    payload = json.loads(sys.stdin.read())
    if not isinstance(payload, dict):
        raise ValueError("Hebrew worker input must be a JSON object")
    text = str(payload.get("text", ""))
    model_name = str(payload.get("model", "he_ner_news_trf"))
    prepare = bool(payload.get("prepare", False))
    print(json.dumps(_result(text, model_name, prepare=prepare), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
