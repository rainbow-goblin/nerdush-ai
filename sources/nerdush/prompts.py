from __future__ import annotations

from pathlib import Path
from typing import Any
import hashlib
import json

import yaml


def prompt_component(
    source: str,
    content: str,
    *,
    kind: str = "generated",
    source_text: str | None = None,
) -> dict:
    """Describe the exact rendered bytes at assembly time, without rereading files."""
    encoded = content.encode("utf-8")
    result = {
        "source": source,
        "kind": kind,
        "content": content,
        "utf8_bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
    }
    if source_text is not None:
        result["source_sha256"] = hashlib.sha256(
            source_text.encode("utf-8")
        ).hexdigest()
    return result


def load_prompt_file(
    path: Path, *, _stack: tuple[Path, ...] = (), components: list[dict] | None = None
) -> str:
    """Render only explicit YAML prompt text and ordered includes.

    Only the optional field_preferences mapping is rendered alongside prose.
    Tool schemas and runtime messages remain with their explicit consumers,
    avoiding repeated declarations and accidental YAML injection.
    """
    path = path.resolve()
    if path in _stack:
        raise ValueError(f"Cyclic prompt include: {path}")
    source_text = path.read_text(encoding="utf-8")
    document = yaml.safe_load(source_text)
    if not isinstance(document, dict) or "prompt" not in document:
        raise ValueError(f"Prompt file must contain a top-level prompt: {path}")
    includes = document.get("includes", [])
    if not isinstance(includes, list) or any(
        not isinstance(item, str) or not item.strip() for item in includes
    ):
        raise ValueError(f"Prompt includes must be a list of file paths: {path}")
    rendered = render_prompt(document["prompt"])
    if "field_preferences" in document:
        preferences = render_field_preferences(document["field_preferences"])
        if preferences:
            rendered += "\n\n" + preferences
    if components is not None:
        components.append(
            prompt_component(
                str(path), rendered, kind="yaml_prompt", source_text=source_text
            )
        )
    parts = [rendered]
    parts.extend(
        load_prompt_file(
            path.parent / item, _stack=(*_stack, path), components=components
        )
        for item in includes
    )
    return "\n\n".join(parts)


def render_field_preferences(spec: Any) -> str:
    """Serialize sparse operator annotations without selecting or hiding data.

    The YAML prose defines their meaning for the model. Grouping identical
    annotations only saves prompt space; it supplies no defaults, inherited
    settings, field ranking or query/presentation restrictions.
    """
    if not isinstance(spec, dict):
        raise ValueError("field_preferences must be a mapping")
    groups: dict[str, list[str]] = {}
    for field_id, annotations in spec.items():
        if (not isinstance(field_id, str) or len(field_id.split(".")) != 2
                or not all(part.isidentifier() for part in field_id.split("."))):
            raise ValueError("Field preference IDs must use Kind.field")
        if not isinstance(annotations, dict):
            raise ValueError(f"Field preferences for {field_id} must be a mapping")
        if annotations.keys() - {"display", "importance", "priority", "comment"}:
            raise ValueError(f"Unknown field preference attribute for {field_id}")
        provided = {}
        for attribute, value in annotations.items():
            if value is None or value == "":
                continue
            if attribute == "priority":
                if type(value) is not int or value < 1:
                    raise ValueError(f"Field preference priority for {field_id} must be a positive integer")
            elif not isinstance(value, str):
                raise ValueError(f"Field preference {attribute} for {field_id} must be text")
            provided[attribute] = value
        if provided:
            key = json.dumps(provided, ensure_ascii=False, sort_keys=True)
            groups.setdefault(key, []).append(field_id)
    return "\n".join(
        f"- {annotations}: " + ", ".join(f"`{field_id}`" for field_id in fields)
        for annotations, fields in groups.items()
    )


def compose_prompt_files(
    paths: list[str], *, relative_to: Path, components: list[dict] | None = None
) -> str:
    """Compose configured layers in a deterministic order, preserving their bytes."""
    if not isinstance(paths, list) or any(
        not isinstance(path, str) or not path.strip() for path in paths
    ):
        raise ValueError("Prompt layers must be a list of nonempty file paths")
    return "\n\n".join(
        load_prompt_file(relative_to / path, components=components) for path in paths
    )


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
            if not isinstance(item, str):
                raise ValueError("Prompt text items must be strings; quote YAML text containing ': '")
            text = item.strip()
            if text:
                lines.append(text)
        return lines
    raise ValueError("Prompt text must be a string or a list of strings")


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
            parts.append(
                "\n".join(f"{index}. {item}" for index, item in enumerate(numbered, 1))
            )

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

