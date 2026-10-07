from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


def load_prompt_file(path: Path, *, _stack: tuple[Path, ...] = ()) -> str:
    """Render only explicit YAML prompt text and ordered includes.

    Other mappings in a prompt file may declare tool schemas or runtime messages.
    They are deliberately not appended: their consumers select the relevant
    declaration, avoiding repeated schemas and accidental YAML injection.
    """
    path = path.resolve()
    if path in _stack:
        raise ValueError(f"Cyclic prompt include: {path}")
    with path.open(encoding="utf-8") as stream:
        document = yaml.safe_load(stream)
    if not isinstance(document, dict) or "prompt" not in document:
        raise ValueError(f"Prompt file must contain a top-level prompt: {path}")
    includes = document.get("includes", [])
    if not isinstance(includes, list) or any(
        not isinstance(item, str) or not item.strip() for item in includes
    ):
        raise ValueError(f"Prompt includes must be a list of file paths: {path}")
    parts = [render_prompt(document["prompt"])]
    parts.extend(
        load_prompt_file(path.parent / item, _stack=(*_stack, path))
        for item in includes
    )
    return "\n\n".join(parts)


def compose_prompt_files(paths: list[str], *, relative_to: Path) -> str:
    """Compose configured layers in a deterministic order, preserving their bytes."""
    if not isinstance(paths, list) or any(
        not isinstance(path, str) or not path.strip() for path in paths
    ):
        raise ValueError("Prompt layers must be a list of nonempty file paths")
    return "\n\n".join(load_prompt_file(relative_to / path) for path in paths)


# Produce as lines for this module's workflow.
def _as_lines(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, list):
        lines: list[str] = []
        for item in value:
            text = str(item).strip()
            if text:
                lines.append(text)
        return lines
    text = str(value).strip()
    return [text] if text else []


def render_prompt(spec: Any) -> str:
    """Render a declarative YAML prompt specification into Markdown for the LLM."""
    if isinstance(spec, str):
        return spec.strip()
    if not isinstance(spec, dict):
        raise ValueError("Prompt must be a string or mapping")

    parts: list[str] = []
    title = str(spec.get("title", "")).strip()
    if title:
        parts.append(f"# {title}")

    parts.extend(_as_lines(spec.get("intro")))

    sections = spec.get("sections", []) or []
    if not isinstance(sections, list):
        raise ValueError("Prompt sections must be a list")

    for section in sections:
        if not isinstance(section, dict):
            raise ValueError("Each prompt section must be a mapping")
        heading = str(section.get("heading", "")).strip()
        if heading:
            parts.append(f"## {heading}")
        parts.extend(_as_lines(section.get("paragraphs")))

        bullets = _as_lines(section.get("bullets"))
        if bullets:
            parts.append("\n".join(f"- {item}" for item in bullets))

        numbered = _as_lines(section.get("numbered"))
        if numbered:
            parts.append("\n".join(f"{index}. {item}" for index, item in enumerate(numbered, 1)))

        code = section.get("code")
        if code is not None:
            code_text = str(code).strip()
            if code_text:
                language = str(section.get("code_language", "")).strip()
                parts.append(f"```{language}\n{code_text}\n```")

    parts.extend(_as_lines(spec.get("footer")))
    rendered = "\n\n".join(part for part in parts if part.strip()).strip()
    if not rendered:
        raise ValueError("Rendered prompt is empty")
    return rendered

