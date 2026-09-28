from __future__ import annotations

from typing import Any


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
