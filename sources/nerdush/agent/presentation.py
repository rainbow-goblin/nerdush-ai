"""Turn semantic content and a form declaration into the delivered answer."""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation, localcontext
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from nerdush.config import PresentationSettings
from nerdush.topology2.query import GraphQueryService, QueryError

ByteUnit = Literal["bytes", "KiB", "MiB", "GiB", "TiB", "kB", "MB", "GB", "TB"]
_BYTE_FACTORS = {
    "bytes": 1,
    "KiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "TiB": 1024**4,
    "kB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "TB": 1000**4,
}
_DISPLAY_TEXT = {
    "en": (
        "{count} items",
        "not reported",
        "Incomplete topology2 coverage:",
        "—: value not reported; object absence is not confirmed.",
        "Nested details are summarized. Would you like more detail?",
    ),
    "ru": (
        "{count} элементов",
        "не указано",
        "Неполное покрытие topology2:",
        "—: значение не указано; отсутствие объекта не подтверждено.",
        "Вложенные сведения показаны кратко. Нужны подробности?",
    ),
    "he": (
        "{count} פריטים",
        "לא דווח",
        "כיסוי topology2 חלקי:",
        "—: הערך לא דווח; היעדר האובייקט לא אושר.",
        "הפרטים המקוננים מוצגים בקצרה. להציג פרטים נוספים?",
    ),
    "es": (
        "{count} elementos",
        "no indicado",
        "Cobertura incompleta de topology2:",
        "—: valor no indicado; no se ha confirmado la ausencia del objeto.",
        "Se resumen los detalles anidados. ¿Quieres más detalles?",
    ),
    "pt": (
        "{count} itens",
        "não informado",
        "Cobertura incompleta do topology2:",
        "—: valor não informado; a ausência do objeto não foi confirmada.",
        "Os detalhes aninhados estão resumidos. Deseja mais detalhes?",
    ),
}


class Column(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str
    label: str
    unit: Literal["bytes"] | None = None
    display_unit: ByteUnit | None = None

    @model_validator(mode="after")
    def declared_unit(self):
        if self.display_unit is not None and self.unit is None:
            raise ValueError("display_unit_requires_source_unit")
        return self


class Presentation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["text", "table", "list", "code"] = "text"
    language: str = Field(default="", pattern=r"^[A-Za-z0-9_+-]*$")
    result_refs: list[str] = Field(default_factory=list)
    columns: list[Column] = Field(default_factory=list)
    summary_columns: dict[str, list[Column]] = Field(default_factory=dict)
    detail: Literal["summary", "full"] = "summary"
    show_references: bool = False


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


def _structured(value: object) -> object:
    # Recursive SQL edges may arrive as JSON strings rather than typed STRUCTs.
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _reference(value: object) -> bool:
    return isinstance(value, str) and value.startswith(("graph/", "asset:sha256:"))


def _visible(value: object, show_references: bool) -> object:
    value = _structured(value)
    if isinstance(value, dict):
        return {
            (
                f"item {index}" if _reference(key) and not show_references else key
            ): _visible(item, show_references)
            for index, (key, item) in enumerate(value.items(), 1)
            if show_references
            or (
                key not in {"ref", "parent_ref", "host_ref", "source_ref", "asset"}
                and not _reference(item)
            )
        }
    if isinstance(value, (list, tuple)):
        return [
            _visible(item, show_references)
            for item in value
            if show_references or not _reference(item)
        ]
    if show_references:
        return value
    if _reference(value):
        return None
    if isinstance(value, str):
        return re.sub(r"(?:graph/|asset:sha256:)[^\s,;\)\]\}\"]+", "[reference]", value)
    return value


def _scalar(value: object) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, dict) and set(value) == {"decimal"}:
        return str(value["decimal"])
    text = str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _complex(value: object) -> bool:
    return isinstance(value, (dict, list, tuple)) and not (
        isinstance(value, dict) and set(value) == {"decimal"}
    )


class _Values:
    """One response's bounded display policy; never modifies retained SQL rows."""

    def __init__(self, settings: PresentationSettings, language: str):
        self.settings = settings
        self.language = language
        self.text = _DISPLAY_TEXT.get(language, _DISPLAY_TEXT["en"])
        self.omitted = False
        self.unknown = False

    def count(self, count: int) -> str:
        return self.text[0].format(count=count)

    def compact(self, value: object) -> str:
        if not _complex(value):
            if value is None or value == "":
                self.unknown = True
            return _scalar(value)
        if not value:
            self.unknown = True
            return self.text[1]
        items = (
            list(value.items())
            if isinstance(value, dict)
            else list(enumerate(value, 1))
        )
        preview = []
        for key, item in items[: self.settings.nested_preview_items]:
            if isinstance(item, dict) and all(not _complex(v) for v in item.values()):
                text = "; ".join(
                    f"{_scalar(k)}: {self.compact(v)}" for k, v in item.items()
                )
            elif _complex(item):
                text = self.count(len(item))
                self.omitted = True
            else:
                text = self.compact(item)
            preview.append(
                f"{_scalar(key)}: {text}" if isinstance(value, dict) else text
            )
        text = "; ".join(preview)
        # Keep scalar lists (e.g. addresses) complete. Bound only nested data.
        if isinstance(value, (list, tuple)) and all(not _complex(v) for v in value):
            return ", ".join(self.compact(v) for v in value)
        if len(items) > len(preview) or len(text) > self.settings.nested_preview_chars:
            self.omitted = True
            if len(text) > self.settings.nested_preview_chars:
                return self.count(len(items))
            return text + f"; … (+{len(items) - len(preview)})"
        return text

    def cell(self, value: object, column: Column) -> str:
        if column.unit == "bytes" and value is not None:
            raw = value.get("decimal") if isinstance(value, dict) else value
            try:
                with localcontext() as context:
                    context.prec = max(28, len(str(raw)) + 10)
                    quantity = Decimal(str(raw))
                    if not quantity.is_finite():
                        raise InvalidOperation
                    unit = column.display_unit or "GiB"
                    if unit == "bytes":
                        return f"{quantity:f} bytes"
                    amount = quantity / _BYTE_FACTORS[unit]
                    rounded = f"{amount:.{self.settings.quantity_decimal_places}f}"
                    rounded = (
                        rounded.rstrip("0").rstrip(".") if "." in rounded else rounded
                    )
                    # Never turn a positive observation into an apparent zero.
                    if amount and Decimal(rounded) == 0:
                        rounded = f"{amount:f}".rstrip("0").rstrip(".")
                    return f"{rounded} {unit}"
            except (InvalidOperation, ValueError, TypeError) as exc:
                raise QueryError("presentation_unit_requires_numeric_value") from exc
        return self.compact(value)

    def details(self, value: object, path: str) -> list[str]:
        if not _complex(value) or not value:
            return [f"- {path}: {self.compact(value)}"]
        items = value.items() if isinstance(value, dict) else enumerate(value, 1)
        return [
            line
            for key, item in items
            for line in self.details(item, f"{path} / {_scalar(key)}")
        ]


def _default_columns(keys: list[str]) -> list[Column]:
    # The schema and built-in SQL projections encode byte units in this suffix.
    # Other numeric fields are never assigned a unit by looking at their values.
    return [
        Column(
            key=key,
            label=f"{key[:-6]}, GiB" if key.endswith("_bytes") else key,
            unit="bytes" if key.endswith("_bytes") else None,
        )
        for key in keys
    ]


def _display_columns(
    columns: list[Column], rows: list[dict], show_references: bool
) -> list[Column]:
    if show_references:
        return columns
    return [
        c
        for c in columns
        if c.key not in {"ref", "parent_ref", "host_ref", "source_ref", "asset"}
        and not (
            any(_reference(row.get(c.key)) for row in rows)
            and all(
                row.get(c.key) is None or _reference(row.get(c.key)) for row in rows
            )
        )
    ]


def render_answer(
    draft: AnswerDraft,
    service: GraphQueryService,
    *,
    scope: str,
    settings: PresentationSettings | None = None,
    language: str = "en",
) -> str:
    """Render every selected owner, with bounded nested detail unless requested."""
    values = _Values(settings or PresentationSettings(), language)
    blocks = list(draft.content.paragraphs)
    if draft.presentation.kind == "code":
        blocks = [f"```{draft.presentation.language}\n" + "\n\n".join(blocks) + "\n```"]
    elif draft.presentation.kind == "list":
        blocks = ["\n".join("- " + paragraph for paragraph in blocks)]
    for reference in dict.fromkeys(draft.presentation.result_refs):
        result = service.result(reference, scope=scope)
        rows = result["rows"]
        keys = list(dict.fromkeys(key for row in rows for key in row))
        columns = draft.presentation.columns or _default_columns(keys)
        if any(column.key not in keys for column in columns) and rows:
            raise QueryError("presentation_column_not_in_result")
        columns = _display_columns(columns, rows, draft.presentation.show_references)
        rows = [_visible(row, draft.presentation.show_references) for row in rows]
        if rows:
            if not columns:
                lines = [f"topology2: {len(rows)} rows (internal references hidden)"]
            elif draft.presentation.detail == "full":
                lines = []
                for number, row in enumerate(rows, 1):
                    lines.append(f"\n{number}.")
                    for column in columns:
                        value = row.get(column.key)
                        if _complex(value):
                            lines.extend(values.details(value, _scalar(column.label)))
                        else:
                            lines.append(
                                f"- {_scalar(column.label)}: {values.cell(value, column)}"
                            )
            elif draft.presentation.kind == "table":
                lines = [
                    "| " + " | ".join(_scalar(c.label) for c in columns) + " |",
                    "| " + " | ".join("---" for _ in columns) + " |",
                ]
                lines.extend(
                    "| "
                    + " | ".join(values.cell(row.get(c.key), c) for c in columns)
                    + " |"
                    for row in rows
                )
            else:
                lines = [
                    "- "
                    + "; ".join(
                        f"{_scalar(c.label)}: {values.cell(row.get(c.key), c)}"
                        for c in columns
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
            summary_columns = draft.presentation.summary_columns.get(
                name
            ) or _default_columns(keys)
            if any(column.key not in keys for column in summary_columns):
                raise QueryError("presentation_summary_column_not_in_result")
            summary_columns = _display_columns(
                summary_columns, summary, draft.presentation.show_references
            )
            summary = [
                _visible(row, draft.presentation.show_references) for row in summary
            ]
            if not summary_columns:
                continue
            if draft.presentation.detail == "full" and any(
                _complex(row.get(c.key)) for row in summary for c in summary_columns
            ):
                blocks.append(
                    name
                    + "\n"
                    + "\n".join(
                        line
                        for number, row in enumerate(summary, 1)
                        for c in summary_columns
                        for line in (
                            values.details(
                                row.get(c.key), f"{number} / {_scalar(c.label)}"
                            )
                            if _complex(row.get(c.key))
                            else [
                                f"- {number} / {_scalar(c.label)}: {values.cell(row.get(c.key), c)}"
                            ]
                        )
                    )
                )
                continue
            lines = [
                name,
                "| " + " | ".join(_scalar(c.label) for c in summary_columns) + " |",
                "| " + " | ".join("---" for _ in summary_columns) + " |",
            ]
            lines.extend(
                "| "
                + " | ".join(values.cell(row.get(c.key), c) for c in summary_columns)
                + " |"
                for row in summary
            )
            blocks.append("\n".join(lines))
        # The source's coverage is always emitted, even if the model omits caveats.
        if not result.get("query_complete", False):
            blocks.append(
                values.text[2]
                + "\n"
                + "\n".join(
                    values.details(
                        _visible(
                            result.get("coverage", {}),
                            draft.presentation.show_references,
                        ),
                        "coverage",
                    )
                )
            )
            if result.get("issues"):
                blocks.append(
                    "topology2 issues:\n"
                    + "\n".join(
                        values.details(
                            _visible(
                                result["issues"], draft.presentation.show_references
                            ),
                            "issues",
                        )
                    )
                )
    blocks.extend(draft.content.caveats)
    if values.unknown:
        blocks.append(values.text[3])
    if values.omitted:
        blocks.append(values.text[4])
    return "\n\n".join(block for block in blocks if block).strip()
