"""Turn semantic content and a form declaration into the delivered answer."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, localcontext
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from nerdush.config import PresentationSettings
from nerdush.message_formats import MessageFormats, default_message_formats
from nerdush.presentation.delivery import RenderedAnswer, TablePolicy
from nerdush.presentation.observations import observation_notes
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
    result_groupings: dict[str, dict] = Field(default_factory=dict)
    kind: Literal["auto", "text", "table", "list", "code", "card", "steps"] = "auto"
    language: str = Field(default="", pattern=r"^[A-Za-z0-9_+-]*$")
    result_refs: list[str] = Field(default_factory=list)
    columns: list[Column] = Field(default_factory=list)
    summary_columns: dict[str, list[Column]] = Field(default_factory=dict)
    purpose: Literal["overview", "list", "comparison", "diagnosis", "details"] = (
        "overview"
    )
    include_rows: bool = True
    show_references: bool = False
    delivery: Literal["page", "all"] = "page"
    preserve_columns: bool = False
    query: str | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_detail(cls, value):
        """Accept older turn declarations while advertising only the current contract."""
        if isinstance(value, dict) and "detail" in value:
            value = dict(value)
            detail = value.pop("detail")
            value.setdefault(
                "purpose",
                {"summary": "overview", "full": "details"}.get(detail, detail),
            )
        return value

    @model_validator(mode="after")
    def complete_selection(self):
        """A declared complete list/detail request always includes its selected rows."""
        if self.purpose in {"list", "details"}:
            self.include_rows = True
        return self


class AnswerBlock(BaseModel):
    """Semantic content blocks; the bot owns all Markdown and code fences."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["text", "code", "steps"] = "text"
    text: str = ""
    language: str = Field(default="", pattern=r"^[A-Za-z0-9_+-]*$")
    items: list[str] = Field(default_factory=list)


class AnswerFact(Column):
    """A scalar statement resolved from tool data, never a model-supplied number."""

    result_ref: str


class AnswerContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paragraphs: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)
    blocks: list[AnswerBlock] = Field(default_factory=list)
    facts: list[AnswerFact] = Field(default_factory=list)


class AnswerDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: AnswerContent
    presentation: Presentation = Field(default_factory=Presentation)


def parse_draft(text: str) -> AnswerDraft:
    """Parse an explicitly structured answer; ordinary prose follows the text path."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    return AnswerDraft.model_validate_json(text)


def _structured(value: object) -> object:
    # Recursive serialized edges may arrive as JSON strings rather than records.
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _reference(value: object) -> bool:
    return isinstance(value, str) and value.startswith(("graph/", "asset:sha256:"))


def _visible(
    value: object, show_references: bool, formats: MessageFormats | None = None
) -> object:
    formats = formats or default_message_formats()
    value = _structured(value)
    if isinstance(value, dict):
        return {
            (
                formats.render("answers.reference_item", number=index)
                if _reference(key) and not show_references
                else key
            ): _visible(item, show_references, formats)
            for index, (key, item) in enumerate(value.items(), 1)
            if show_references
            or (
                key not in {"ref", "parent_ref", "host_ref", "source_ref", "asset"}
                and not _reference(item)
            )
        }
    if isinstance(value, (list, tuple)):
        return [
            _visible(item, show_references, formats)
            for item in value
            if show_references or not _reference(item)
        ]
    if show_references:
        return value
    if _reference(value):
        return None
    if isinstance(value, str):
        return re.sub(
            r"(?:graph/|asset:sha256:)[^\s,;\)\]\}\"]+",
            lambda _: formats.render("answers.reference_hidden"),
            value,
        )
    return value


def _scalar(value: object, formats: MessageFormats | None = None) -> str:
    if value is None or value == "":
        return (formats or default_message_formats()).unknown_value
    if isinstance(value, dict) and set(value) == {"decimal"}:
        return str(value["decimal"])
    text = str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _complex(value: object) -> bool:
    return isinstance(value, (dict, list, tuple)) and not (
        isinstance(value, dict) and set(value) == {"decimal"}
    )


class _Values:
    """Format all projected values; never selects a sample or modifies retained evidence."""

    def __init__(self, settings: PresentationSettings, language: str):
        self.settings = settings
        self.language = language
        self.formats = settings.message_formats
        self.text = tuple(
            self.formats.label("answers." + key, language)
            for key in ("not_reported", "incomplete", "unknown_note")
        )
        self.unknown = False
        self.table_policies = []
        self.exact_columns = set()
        self.precision = {}

    def compact(self, value: object, *, summarize: bool = False) -> str:
        """Inline a projection; group repeated structures outside explicit details."""
        if not _complex(value):
            if value is None or value == "":
                self.unknown = True
            return _scalar(value, self.formats)
        if not value:
            self.unknown = True
            return self.text[0]
        if isinstance(value, dict):
            return self.formats.separators["inline"].join(
                self.formats.render(
                    "answers.compact_field",
                    label=_scalar(key),
                    value=self.compact(item, summarize=summarize),
                )
                for key, item in value.items()
            )
        if summarize and any(_complex(item) for item in value):
            encoded = [
                json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
                for item in value
            ]
            counts = Counter(encoded)
            representatives = {
                encoded_item: item for encoded_item, item in zip(encoded, value)
            }
            groups = []
            for encoded_item in dict.fromkeys(encoded):
                item = representatives[encoded_item]
                rendered = self.compact(item, summarize=True)
                count = counts[encoded_item]
                groups.append(
                    self.formats.render("answers.repeated", count=count, value=rendered)
                    if count > 1
                    else rendered
                )
            return self.formats.separators["inline"].join(groups)
        separator = self.formats.separators[
            "inline" if any(_complex(item) for item in value) else "items"
        ]
        return separator.join(self.compact(item, summarize=summarize) for item in value)

    def cell(self, value: object, column: Column, *, summarize: bool = False) -> str:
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
                        return self.formats.render(
                            "answers.quantity",
                            value=format(quantity, "f"),
                            unit="bytes",
                        )
                    amount = quantity / _BYTE_FACTORS[unit]
                    rounded = format(amount, "." + str(self.precision.get(
                        column.key, self.settings.quantity_decimal_places)) + "f")
                    rounded = (
                        rounded.rstrip("0").rstrip(".") if "." in rounded else rounded
                    )
                    # Never turn a positive observation into an apparent zero.
                    if amount and Decimal(rounded) == 0:
                        rounded = format(amount, "f").rstrip("0").rstrip(".")
                    displayed = self.formats.render(
                        "answers.quantity", value=rounded, unit=unit
                    )
                    return self.formats.render("answers.quantity_exact", value=displayed,
                                              bytes=format(quantity, "f")) if column.key in self.exact_columns else displayed
            except (InvalidOperation, ValueError, TypeError) as exc:
                raise QueryError("presentation_unit_requires_numeric_value") from exc
        if not _complex(value) and value is not None:
            labels = self.settings.value_labels.get(column.key, {}).get(str(value), {})
            if labels:
                return _scalar(labels.get(self.language, labels.get("en", str(value))))
        return self.compact(value, summarize=summarize)

    def details(self, value: object, path: str) -> list[str]:
        if not _complex(value) or not value:
            return [
                self.formats.render(
                    "answers.field", label=path, value=self.compact(value)
                )
            ]
        items = value.items() if isinstance(value, dict) else enumerate(value, 1)
        return [
            line
            for key, item in items
            for line in self.details(
                item, self.formats.render("answers.path", path=path, label=_scalar(key))
            )
        ]


def _default_columns(
    keys: list[str], settings: PresentationSettings | None = None, language: str = "en"
) -> list[Column]:
    # The schema and built-in query projections encode byte units in this suffix.
    # Other numeric fields are never assigned a unit by looking at their values.
    formats = settings.message_formats if settings else default_message_formats()
    return [
        Column(
            key=key,
            label=(
                (
                    settings.field_labels.get(key, {}).get(language)
                    or settings.field_labels.get(key, {}).get("en")
                )
                if settings
                else None
            )
            or (
                formats.render("answers.byte_column", label=key[:-6].replace("_", " "))
                if key.endswith("_bytes")
                else key.replace("_", " ")
            ),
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


def _render_rows(
    rows: list[dict], columns: list[Column], presentation: Presentation, values: _Values
) -> str:
    """Render every projected value using structure/form, without relevance heuristics."""
    if not rows:
        return values.formats.label("observations.no_rows", values.language)
    if not columns:
        return values.formats.render("answers.hidden_rows", count=len(rows))
    monitoring = all(
        "state" in row
        and any(key in row for key in ("host", "host_name", "name"))
        and any(key in row for key in ("output", "plugin_output"))
        for row in rows
    )
    if monitoring:
        formats = values.formats
        policy = formats.monitoring
        headings = {
            "state": policy.state_marker,
            **{
                key: formats.label("monitoring." + key, values.language)
                for key in ("host", "age", "details")
            },
        }
        lines = [
            formats.render(
                "answers.table_row",
                cells=formats.table["cell_separator"].join(
                    headings[key] for key in policy.columns
                )
                + formats.table["cell_separator"]
                + formats.label("monitoring.service", values.language),
            ),
            formats.render(
                "answers.table_row",
                cells=formats.table["cell_separator"].join(
                    formats.table["separator_cell"]
                    for _ in [*policy.columns, "service"]
                ),
            ),
        ]
        for row in rows:
            host_only = row.get("kind") == "hosts" or (
                "name" in row and "host_name" not in row and "service" not in row
            )
            circle = (
                formats.state_icon(row["state"], host_state=host_only)
                or policy.icons["unknown"]
            )
            host = row.get("host", row.get("host_name", row.get("name")))
            age = row.get("age")
            if (
                isinstance(row.get("last_state_change"), (int, float))
                and row["last_state_change"] > 0
            ):
                seconds = max(
                    0, int(datetime.now(UTC).timestamp() - row["last_state_change"])
                )
                age = formats.age(seconds)
            service = row.get("service", row.get("description", ""))
            output = row.get("output", row.get("plugin_output", ""))
            details = str(output or "")
            record = {"state": circle, "host": host, "age": age, "details": details}
            lines.append(
                formats.render(
                    "answers.table_row",
                    cells=formats.table["cell_separator"].join(
                        _scalar(record[key], formats) for key in policy.columns
                    )
                    + formats.table["cell_separator"]
                    + _scalar(service, formats),
                )
            )
        headers = tuple([headings[key] for key in policy.columns] + [formats.label("monitoring.service", values.language)])
        values.table_policies.append(TablePolicy(headers, len(rows)))
        return values.formats.separators["line"].join(lines)
    constants = tuple(i for i, c in enumerate(columns)
                      if len(rows) > 1 and all(row.get(c.key) == rows[0].get(c.key) for row in rows)
                      and rows[0].get(c.key) is not None)
    values.exact_columns, values.precision = set(), {}
    for c in columns:
        if c.unit != "bytes":
            continue
        for precision in range(values.settings.quantity_decimal_places,
                               max(values.settings.quantity_decimal_places, values.settings.quantity_max_decimal_places) + 1):
            values.precision[c.key] = precision
            rendered = {}
            for row in rows:
                raw = row.get(c.key)
                label = values.cell(raw, c)
                identity = json.dumps(raw, sort_keys=True, default=str)
                rendered.setdefault(label, set()).add(identity)
            if not any(len(raws) > 1 for raws in rendered.values()):
                break
        else:
            values.exact_columns.add(c.key)
    if presentation.preserve_columns or presentation.purpose in values.formats.table_rendering.preserve_columns_purposes:
        constants = ()
    kind = presentation.kind
    if kind == "auto":
        kind = (
            "card"
            if presentation.purpose == "diagnosis"
            and len(rows) <= values.settings.card_max_rows
            else "table"
        )
    if kind == "card":
        return values.formats.separators["block"].join(
            values.formats.separators["line"].join(
                values.formats.render(
                    "answers.field",
                    label=_scalar(column.label),
                    value=values.cell(row.get(column.key), column),
                )
                for column in columns
            )
            for row in rows
        )
    if not (kind == "table" and presentation.preserve_columns) and (presentation.purpose == "details" or (
        presentation.purpose == "diagnosis"
        and len(rows) == 1
        and any(_complex(row.get(c.key)) for row in rows for c in columns)
    )):
        lines = []
        for number, row in enumerate(rows, 1):
            lines.append(values.formats.render("answers.row_number", number=number))
            for column in columns:
                value = row.get(column.key)
                if _complex(value):
                    lines.extend(values.details(value, _scalar(column.label)))
                else:
                    lines.append(
                        values.formats.render(
                            "answers.field",
                            label=_scalar(column.label),
                            value=values.cell(value, column),
                        )
                    )
        return values.formats.separators["line"].join(lines)
    if kind == "table":
        values.table_policies.append(TablePolicy(tuple(c.label for c in columns), len(rows), constants,
                                                presentation.preserve_columns or presentation.purpose == "comparison"))
        lines = [
            values.formats.render(
                "answers.table_row",
                cells=values.formats.table["cell_separator"].join(
                    _scalar(c.label) for c in columns
                ),
            ),
            values.formats.render(
                "answers.table_row",
                cells=values.formats.table["cell_separator"].join(
                    values.formats.table["separator_cell"] for _ in columns
                ),
            ),
        ]
        lines.extend(
            values.formats.render(
                "answers.table_row",
                cells=values.formats.table["cell_separator"].join(
                    values.cell(
                        row.get(c.key),
                        c,
                        summarize=presentation.purpose != "details",
                    )
                    for c in columns
                ),
            )
            for row in rows
        )
        return values.formats.separators["line"].join(lines)
    return values.formats.separators["line"].join(
        values.formats.render(
            "answers.list_item",
            text=values.formats.separators["inline"].join(
                values.formats.render(
                    "answers.inline_field",
                    label=_scalar(c.label),
                    value=values.cell(
                        row.get(c.key), c, summarize=presentation.purpose != "details"
                    ),
                )
                for c in columns
            ),
        )
        for row in rows
    )


def fact_value(result: dict, path: str):
    """Resolve a declared scalar path, including projected keys containing literal dots."""
    value, parts = result, path.split(".")
    while parts:
        remaining = ".".join(parts)
        if isinstance(value, dict) and remaining in value:
            value, parts = value[remaining], []
        elif isinstance(value, dict):
            value = value[parts.pop(0)]
        elif isinstance(value, list) and parts[0].isdecimal():
            value = value[int(parts.pop(0))]
        else:
            raise QueryError("fact_requires_scalar_path")
    if isinstance(value, (dict, list)) and not (isinstance(value, dict) and set(value) == {"decimal"}):
        raise QueryError("fact_requires_scalar_value")
    return value


def render_answer(
    draft: AnswerDraft,
    service: GraphQueryService,
    *,
    scope: str,
    settings: PresentationSettings | None = None,
    language: str = "en",
) -> str:
    """Deliver the retained projection and summaries without sampling their contents."""
    values = _Values(settings or PresentationSettings(), language)
    blocks = list(draft.content.paragraphs)
    emitted_observation_notes = set()
    observation_contexts = []
    selected_refs = []
    if draft.presentation.kind == "code":
        blocks = [
            values.formats.render(
                "answers.code",
                fence="```",
                language=draft.presentation.language,
                text=values.formats.separators["block"].join(blocks),
            )
        ]
    elif draft.presentation.kind == "list":
        blocks = [
            values.formats.separators["line"].join(
                values.formats.render("answers.list_item", text=paragraph)
                for paragraph in blocks
            )
        ]
    elif draft.presentation.kind == "steps":
        blocks = [
            values.formats.separators["line"].join(
                values.formats.render("answers.step", number=i, text=paragraph)
                for i, paragraph in enumerate(blocks, 1)
            )
        ]
    for block in draft.content.blocks:
        if block.kind == "code":
            fence = "`" * max(
                3,
                1
                + max(
                    (len(m.group()) for m in re.finditer(r"`+", block.text)), default=0
                ),
            )
            blocks.append(
                values.formats.render(
                    "answers.code",
                    fence=fence,
                    language=block.language,
                    text=block.text,
                )
            )
        elif block.kind == "steps":
            blocks.append(
                values.formats.separators["line"].join(
                    values.formats.render("answers.step", number=i, text=item)
                    for i, item in enumerate(block.items, 1)
                )
            )
        else:
            blocks.append(block.text)
    for fact in draft.content.facts:
        try:
            result = service.result(fact.result_ref, scope=scope)
            value = fact_value(result, fact.key)
            blocks.append(values.formats.render("answers.fact", label=fact.label,
                                               value=values.cell(value, fact)))
        except (QueryError, KeyError, IndexError, TypeError):
            blocks.append(values.formats.label("observations.result_unavailable", language))
    references = dict.fromkeys([*draft.presentation.result_refs,
                                *(fact.result_ref for fact in draft.content.facts)])
    for reference in references:
        try:
            result = service.result(reference, scope=scope)
        except QueryError:
            blocks.append(values.formats.label("observations.result_unavailable", language))
            continue
        selected_refs.append(result.get("result_ref", reference))
        if (
            result.get("source") == "livestatus"
            and result.get("query_language") != "lql"
        ):
            from nerdush.topology2.problems import problem_report_text

            blocks.extend(
                line
                for line in problem_report_text(
                    result, language, formats=values.formats
                )
                if line not in blocks
            )
        if result.get("observations"):
            # Delivery retains only metadata and identities, never another copy
            # of the complete hardware/live data or a source-service reference.
            observation_contexts.append({"source": result.get("source"), "observations": result["observations"],
                "selection_reuse": result.get("selection_reuse"),
                "rows": [{key: value for key, value in row.items() if key in {"host", "host_name", "target", "name"}}
                         for row in result.get("rows", [])]})
        for note in observation_notes(result, values.formats, language):
            if note not in emitted_observation_notes:
                blocks.append(note)
                emitted_observation_notes.add(note)
        # Overview/analysis may deliberately display query summaries only. Missing
        # summaries fall back to selected rows, preserving evidence without repair.
        if reference in draft.presentation.result_refs and (draft.presentation.include_rows or (
            not draft.content.facts and not any(result.get("summaries", {}).values()))):
            rows = result["rows"]
            keys = list(dict.fromkeys(key for row in rows for key in row))
            selected_keys = result.get("display_columns") or keys
            columns = draft.presentation.columns or _default_columns(
                selected_keys, values.settings, language
            )
            if any(column.key not in keys for column in columns) and rows:
                columns = [column for column in columns if column.key in keys] or _default_columns(selected_keys, values.settings, language)
                blocks.append(values.formats.label("observations.missing_columns", language))
            columns = _display_columns(
                columns, rows, draft.presentation.show_references
            )
            # Only declared equivalent properties may merge; equality is tested
            # over the full raw selection, before units/rounding hide differences.
            paths = result.get("column_paths", {})
            kept = []
            for column in columns:
                duplicate = next((existing for existing in kept
                    if ((paths.get(column.key) is not None and paths.get(column.key) == paths.get(existing.key))
                        or any({column.key.casefold(), existing.key.casefold()} <= set(group)
                               for group in values.formats.table_rendering.equivalent_columns))
                    and column.unit == existing.unit and column.display_unit == existing.display_unit
                    and all(row.get(column.key) == row.get(existing.key) for row in rows)
                    and any(row.get(column.key) is not None for row in rows)), None)
                if duplicate is not None and values.formats.table_rendering.deduplicate_columns:
                    duplicate.label += values.formats.table_rendering.column_alias_separator + column.label
                else:
                    kept.append(column.model_copy())
            columns = kept
            rows = [
                _visible(row, draft.presentation.show_references, values.formats)
                for row in rows
            ]
            blocks.append(_render_rows(rows, columns, draft.presentation, values))
        for name, summary in result.get("summaries", {}).items():
            if not summary:
                continue
            # Summaries are primarily evidence for the prose.  Render only the
            # aggregate tables the final presentation explicitly selected.
            if name not in draft.presentation.summary_columns:
                continue
            keys = list(dict.fromkeys(key for row in summary for key in row))
            summary_columns = draft.presentation.summary_columns.get(
                name
            ) or _default_columns(keys, values.settings, language)
            if any(column.key not in keys for column in summary_columns):
                raise QueryError("presentation_summary_column_not_in_result")
            summary_columns = _display_columns(
                summary_columns, summary, draft.presentation.show_references
            )
            summary = [
                _visible(row, draft.presentation.show_references, values.formats)
                for row in summary
            ]
            if not summary_columns:
                continue
            blocks.append(
                values.formats.render(
                    "answers.summary",
                    name=name,
                    text=_render_rows(
                        summary, summary_columns, draft.presentation, values
                    ),
                )
            )
        # The source's coverage is always emitted, even if the model omits caveats.
        if not result.get("query_complete", False):
            if (
                result.get("source") == "livestatus"
                and result.get("query_language") != "lql"
            ):
                continue
            blocks.append(
                values.formats.separators["line"].join(
                    [
                        values.text[1],
                        values.formats.separators["line"].join(
                            values.details(
                                _visible(
                                    result.get("coverage", {}),
                                    draft.presentation.show_references,
                                    values.formats,
                                ),
                                "coverage",
                            )
                        ),
                    ]
                )
            )
            if result.get("issues"):
                blocks.append(
                    values.formats.render(
                        "answers.issues",
                        text=values.formats.separators["line"].join(
                            values.details(
                                _visible(
                                    result["issues"],
                                    draft.presentation.show_references,
                                    values.formats,
                                ),
                                "issues",
                            )
                        ),
                    )
                )
    blocks.extend(draft.content.caveats)
    if values.unknown:
        blocks.append(values.text[2])
    return RenderedAnswer(
        values.formats.separators["block"].join(block for block in blocks if block).strip(),
        tables=values.table_policies, delivery=draft.presentation.delivery,
        observation_contexts=observation_contexts, observation_notes=emitted_observation_notes,
        result_refs=selected_refs, presentation=draft.presentation.model_dump(),
    )


def render_problem_report(
    result: dict, *, settings: PresentationSettings, language: str
) -> str:
    """Fixed Telegram commands use the same content contract and renderer as the model."""
    from nerdush.topology2.problems import problem_report_text

    class Report:
        def result(self, reference: str, *, scope: str) -> dict:
            """Present already-read evidence without any graph or socket access."""
            return result

    draft = AnswerDraft(
        content=AnswerContent(
            paragraphs=problem_report_text(
                result, language, formats=settings.message_formats
            )
        ),
        presentation=Presentation(
            kind="table",
            purpose="diagnosis",
            result_refs=["report"] if result.get("rows") else [],
        ),
    )
    return render_answer(
        draft, Report(), scope="command", settings=settings, language=language
    )
