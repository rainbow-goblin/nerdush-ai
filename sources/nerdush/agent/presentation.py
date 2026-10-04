"""Turn semantic content and a form declaration into the delivered answer."""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from nerdush.topology2.query import GraphQueryService, QueryError


class Column(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str
    label: str


class Presentation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["text", "table", "list", "code"] = "text"
    language: str = Field(default="", pattern=r"^[A-Za-z0-9_+-]*$")
    result_refs: list[str] = Field(default_factory=list)
    columns: list[Column] = Field(default_factory=list)


class AnswerContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paragraphs: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)


class AnswerDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: AnswerContent
    presentation: Presentation = Field(default_factory=Presentation)

    @model_validator(mode="after")
    def plain_content(self):
        """Layout belongs to this renderer; raw code is a separate declaration."""
        for text in [*self.content.paragraphs, *self.content.caveats]:
            if "```" in text:
                raise ValueError("content_must_not_contain_fences")
            if self.presentation.kind != "code" and re.search(
                r"(?m)^\s*(?:#{1,6}\s|[-*+]\s|\d+\.\s)|\|\s*:?-{3,}|</?[A-Za-z][^>]*>|\*\*[^*]+\*\*",
                text,
            ):
                raise ValueError("content_must_be_plain_text")
        return self


def parse_draft(text: str) -> AnswerDraft:
    """Accept the JSON contract; never pass model-authored markup to delivery."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    return AnswerDraft.model_validate_json(text)


def _cell(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, dict) and set(value) == {"decimal"}:
        return str(value["decimal"])
    if isinstance(value, (list, tuple)) and all(
        not isinstance(item, (dict, list, tuple)) for item in value
    ):
        # Ordinary address/model lists are display values, not JSON documents.
        return ", ".join(_cell(item) for item in value) if value else "—"
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text.replace("|", "\\|").replace("\n", " ")


def render_answer(draft: AnswerDraft, service: GraphQueryService, *, scope: str) -> str:
    """Render full graph selections with exact values, without another model call."""
    blocks = list(draft.content.paragraphs)
    if draft.presentation.kind == "code":
        blocks = [f"```{draft.presentation.language}\n" + "\n\n".join(blocks) + "\n```"]
    elif draft.presentation.kind == "list":
        blocks = ["\n".join("- " + paragraph for paragraph in blocks)]
    for reference in dict.fromkeys(draft.presentation.result_refs):
        result = service.result(reference, scope=scope)
        rows = result["rows"]
        keys = list(dict.fromkeys(key for row in rows for key in row))
        columns = draft.presentation.columns or [Column(key=k, label=k) for k in keys]
        if any(column.key not in keys for column in columns) and rows:
            raise QueryError("presentation_column_not_in_result")
        if rows:
            if draft.presentation.kind == "table":
                lines = [
                    "| " + " | ".join(_cell(c.label) for c in columns) + " |",
                    "| " + " | ".join("---" for _ in columns) + " |",
                ]
                lines.extend(
                    "| " + " | ".join(_cell(row.get(c.key)) for c in columns) + " |"
                    for row in rows
                )
            else:
                lines = [
                    "- "
                    + "; ".join(
                        f"{_cell(c.label)}: {_cell(row.get(c.key))}" for c in columns
                    )
                    for row in rows
                ]
            blocks.append("\n".join(lines))
        else:
            blocks.append("topology2: 0 rows")
        for name, summary in result.get("summaries", {}).items():
            if not summary:
                continue
            keys = list(dict.fromkeys(key for row in summary for key in row))
            lines = [
                name,
                "| " + " | ".join(_cell(key) for key in keys) + " |",
                "| " + " | ".join("---" for _ in keys) + " |",
            ]
            lines.extend(
                "| " + " | ".join(_cell(row.get(key)) for key in keys) + " |"
                for row in summary
            )
            blocks.append("\n".join(lines))
        # The source's coverage is always emitted, even if the model omits caveats.
        if not result.get("query_complete", False):
            blocks.append(
                "Incomplete topology2 coverage: "
                + json.dumps(result.get("coverage", {}), ensure_ascii=False)
            )
            if result.get("issues"):
                blocks.append(
                    "topology2 issues: "
                    + json.dumps(result["issues"], ensure_ascii=False)
                )
    blocks.extend(draft.content.caveats)
    return "\n\n".join(block for block in blocks if block).strip()
