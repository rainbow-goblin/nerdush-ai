"""Render normalized answers from retained results without infrastructure execution.

The result reader exposes only already-retained evidence. Query planning, data
filters, joins, and aggregates belong to InfrastructureQueryService. Unit
conversion and column layout here affect display only, never the stored values.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, localcontext
from typing import Protocol
from zoneinfo import ZoneInfo

from nerdush.config import PresentationSettings
from nerdush.infrastructure_query.declaration import InfrastructureDeclaration
from nerdush.message_formats import MessageFormats
from nerdush.presentation.delivery import NestedTable, RenderedAnswer, TablePolicy
from nerdush.presentation.observations import observation_notes
from nerdush.presentation.records import profile_record_view, projected_semantics, record_view
from nerdush.presentation.overview import overview_projection
from nerdush.presentation.selection import selected_row_references
from nerdush.presentation.profiles import display_columns, field_policy, profile_columns, validate_profile_selections
from nerdush.presentation.units import BYTE_FACTORS as _BYTE_FACTORS
from nerdush.presentation.units import RATE_FACTORS, compact_rate
from nerdush.topology2.query import QueryError

logger = logging.getLogger(__name__)


class RetainedResultReader(Protocol):
    """The presentation layer may only read results that execution retained."""

    def result(self, reference: str, *, scope: str) -> dict:
        """Return the full saved projection without contacting an infrastructure source."""
        ...


def validate_renderer_capabilities(declaration: InfrastructureDeclaration) -> None:
    """Check operator mappings against implemented handlers once at startup."""
    presentation_handlers = {"auto", "text", "table", "list", "code", "card", "steps"}
    block_handlers = {"text", "code", "steps"}
    if not set(declaration.forms.presentation.renderer_capabilities.values()) <= presentation_handlers:
        raise ValueError("Unsupported presentation renderer handler")
    if not set(declaration.forms.blocks.renderer_capabilities.values()) <= block_handlers:
        raise ValueError("Unsupported answer block renderer handler")


def _structured(value: object) -> object:
    # Recursive serialized edges may arrive as JSON strings rather than records.
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _reference(value: object) -> bool:
    return isinstance(value, str) and value.startswith(("graph/", "asset:sha256:", "entity:v1:"))


def _visible(
    value: object, show_references: bool, formats: MessageFormats
) -> object:
    value = _structured(value)
    if isinstance(value, dict):
        if (isinstance(value.get("label"), str)
                and isinstance(value.get("properties"), dict)
                and set(value) <= {"label", "key", "properties"}):
            properties = dict(value["properties"])
            if isinstance(value.get("key"), str) and (show_references or not _reference(value["key"])):
                properties.setdefault("key", value["key"])
            return _visible(properties, show_references, formats)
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
            r"(?:graph/|asset:sha256:|entity:v1:)[^\s,;\)\]\}\"]+",
            lambda _: formats.render("answers.reference_hidden"),
            value,
        )
    return value


def _scalar(value: object, formats: MessageFormats) -> str:
    if value is None or value == "":
        return formats.unknown_value
    if isinstance(value, dict) and set(value) == {"decimal"}:
        return str(value["decimal"])
    text = str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _code(text: str, language: str, formats: MessageFormats) -> str:
    fence = "`" * max(3, 1 + max((len(m.group()) for m in re.finditer(r"`+", text)), default=0))
    return formats.render("answers.code", fence=fence, language=language, text=text)


def _complex(value: object) -> bool:
    return isinstance(value, (dict, list, tuple)) and not (
        isinstance(value, dict) and set(value) == {"decimal"}
    )


class _Values:
    """Format all projected values; never selects a sample or modifies retained evidence."""

    def __init__(self, settings: PresentationSettings, language: str, column_type):
        self.settings = settings
        self.column_type = column_type
        self.diagnostics = []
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
        self.column_semantics = {}
        self.detail_headers = ()
        self.detail_rows = ()
        self.table_title = ""
        self.detail_members = False
        self.profile_owner = None
        self.profile_owner_heading = False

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
                    label=_scalar(key, self.formats),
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

    def cell(self, value: object, column: object, *, summarize: bool = False) -> str:
        semantic = self.column_semantics.get(column.key, {})
        if value is not None and value in semantic.get("unknown_values", []):
            self.unknown = True
            return self.formats.unknown_value
        if getattr(column, "format", None) == "records":
            # Explicit structured display uses the existing complete child-table
            # delivery, without choosing a candidate or summarizing members.
            return self.compact(value, summarize=False)
        if getattr(column, "format", None) == "ipv4_cidr":
            from nerdush.presentation.addresses import ipv4_cidr
            try:
                addresses = ipv4_cidr(value)
                return "<br>".join(addresses) if addresses else self.compact(None)
            except (ValueError, TypeError):
                self.diagnostics.append(self.formats.label("observations.invalid_display_unit", self.language).format(label=column.label))
                return self.compact(value, summarize=False)
        if getattr(column, "format", None) in {"integer", "timestamp", "duration"} and value is not None:
            try:
                raw = value.get("decimal") if isinstance(value, dict) else value
                number = Decimal(str(raw))
                if not number.is_finite():
                    raise InvalidOperation
                if column.format == "integer":
                    if number != number.to_integral_value():
                        raise InvalidOperation
                    return str(int(number))
                if column.format == "duration":
                    if number < 0:
                        raise InvalidOperation
                    return self.formats.age(int(number))
                formatting = self.settings.value_formats["timestamp"]
                return datetime.fromtimestamp(float(number), ZoneInfo(formatting["timezone"])).strftime(formatting["pattern"])
            except (InvalidOperation, ValueError, TypeError, OverflowError, OSError, KeyError):
                self.diagnostics.append(self.formats.label("observations.invalid_display_unit", self.language).format(label=column.label))
                return self.compact(value, summarize=False)
        source_unit = semantic.get("unit")
        registry = self.settings.quantity_units
        if column.unit is None and source_unit in registry:
            column = column.model_copy(update={'unit': registry[source_unit]['canonical'],
                'display_unit': column.display_unit or self.formats.table_rendering.default_display_units.get(source_unit)})
        elif column.unit in registry and registry[column.unit]['canonical'] != column.unit:
            column = column.model_copy(update={'unit': registry[column.unit]['canonical']})
        display_unit = self.formats.table_rendering.default_display_units.get(source_unit)
        if column.unit is None and display_unit:
            column = column.model_copy(update={"unit": source_unit, "display_unit": display_unit})
        if column.unit in RATE_FACTORS and column.display_unit == "compact_rate" and value is not None:
            try:
                return compact_rate(value, column.unit)
            except (InvalidOperation, ValueError, TypeError, KeyError):
                self.diagnostics.append(self.formats.label("observations.invalid_display_unit", self.language).format(label=column.label))
                return self.compact(value, summarize=summarize)
        if column.unit == "bytes" and value is not None:
            raw = value.get("decimal") if isinstance(value, dict) else value
            try:
                with localcontext() as context:
                    context.prec = max(28, len(str(raw)) + 10)
                    quantity = Decimal(str(raw))
                    if not quantity.is_finite():
                        raise InvalidOperation
                    field = self.column_semantics.get(column.key, {}).get("field", column.key.rsplit(".", 1)[-1])
                    if field in self.formats.table_rendering.exact_byte_fields:
                        if quantity != quantity.to_integral_value():
                            raise InvalidOperation
                        return format(quantity.to_integral_value(), "f")
                    unit = column.display_unit or self.settings.quantity_default_display_unit
                    if unit == "bytes":
                        return self.formats.render(
                            "answers.quantity",
                            value=format(quantity, "f"),
                            unit="bytes",
                        )
                    amount = quantity / _BYTE_FACTORS[unit]
                    rounded = format(amount, "." + str(self.precision.get(
                        column.key, getattr(column, 'decimal_places', None)
                        if getattr(column, 'decimal_places', None) is not None
                        else self.settings.quantity_decimal_places)) + "f")
                    rounded = (
                        rounded.rstrip("0").rstrip(".") if "." in rounded else rounded
                    )
                    # Never turn a positive observation into an apparent zero.
                    if amount and Decimal(rounded) == 0:
                        if column.display_unit is None:
                            unit, rounded = 'bytes', format(quantity, 'f')
                        else:
                            rounded = format(amount, "f").rstrip("0").rstrip(".")
                    displayed = self.formats.render(
                        "answers.quantity", value=rounded, unit=unit
                    )
                    return self.formats.render("answers.quantity_exact", value=displayed,
                                              bytes=format(quantity, "f")) if column.key in self.exact_columns else displayed
            except (InvalidOperation, ValueError, TypeError, KeyError):
                self.diagnostics.append(
                    self.formats.label("observations.invalid_display_unit", self.language).format(
                        label=column.label
                    )
                )
                return self.compact(value, summarize=summarize)
        if column.unit in registry and column.unit != 'bytes' and value is not None:
            try:
                source = registry[column.unit]
                target = registry.get(column.display_unit or column.unit)
                if target is None or target['dimension'] != source['dimension']:
                    raise ValueError('incompatible quantity display unit')
                raw = value.get('decimal') if isinstance(value, dict) else value
                with localcontext() as context:
                    context.prec = max(28, len(str(raw)) + 16)
                    amount = Decimal(str(raw)) * Decimal(str(source['scale'])) / Decimal(str(target['scale']))
                    if not amount.is_finite():
                        raise InvalidOperation
                    rendered = format(amount, '.' + str(self.precision.get(
                        column.key, getattr(column, 'decimal_places', None)
                        if getattr(column, 'decimal_places', None) is not None
                        else self.settings.quantity_decimal_places)) + 'f')
                    if amount and Decimal(rendered)==0:
                        rendered = format(amount, 'f')
                    if '.' in rendered:
                        rendered = rendered.rstrip('0').rstrip('.')
                return rendered + (' ' + target['symbol'] if target['symbol'] else '')
            except (InvalidOperation, ValueError, TypeError, KeyError):
                self.diagnostics.append(self.formats.label('observations.invalid_display_unit', self.language).format(label=column.label))
        if not _complex(value) and value is not None:
            semantic = self.column_semantics.get(column.key, {})
            # An explicit YAML value format keeps enum meaning independent
            # of query aliases, using the same localized value-label registry.
            domain = (self.settings.value_labels.get(getattr(column, "format", None))
                      or self.settings.value_labels.get(column.key)
                      or self.settings.value_labels.get(semantic.get("kind", "") + "." + semantic.get("field", ""))
                      or self.settings.value_labels.get(semantic.get("field", ""), {}))
            labels = domain.get(str(value), {})
            if labels:
                return _scalar(labels.get(self.language, labels.get("en", str(value))), self.formats)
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
                item, self.formats.render("answers.path", path=path, label=_scalar(key, self.formats))
            )
        ]


def _default_columns(
    keys: list[str], settings: PresentationSettings, language: str, column_type
) -> list[object]:
    # The schema and built-in query projections encode byte units in this suffix.
    # Other numeric fields are never assigned a unit by looking at their values.
    formats = settings.message_formats
    return [
        column_type(
            key=key,
            label=(
                settings.field_labels.get(key, {}).get(language)
                or settings.field_labels.get(key, {}).get("en")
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
    columns: list[object], rows: list[dict], show_references: bool
) -> list[object]:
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


def _monitoring_rows(rows: list[dict], columns: list[object]) -> list[dict] | None:
    """Recognize one coherent record projection without discarding other columns."""
    def matches(row):
        return (
            "state" in row
            and any(key in row for key in ("host", "host_name", "name"))
            and any(key in row for key in ("output", "plugin_output"))
        )

    if all(matches(row) for row in rows):
        represented = {"state", "host", "host_name", "name", "output", "plugin_output",
                       "service", "description", "age", "age_seconds", "last_state_change", "last_check", "kind"}
        return rows if all(column.key in represented for column in columns) else None
    if len(columns) != 1:
        return None
    key = columns[0].key
    records = []
    for row in rows:
        if set(row) != {key}:
            return None
        value = _structured(row[key])
        if not (isinstance(value, dict) and isinstance(value.get("label"), str)
                and isinstance(value.get("properties"), dict)):
            return None
        record = value["properties"]
        nested, _ = record_view([record])
        record = nested[0]
        if not matches(record):
            return None
        records.append(record)
    return records


def _nested_tables(value, title, values):
    """Move an oversized structured cell into complete child tables.

    Only container structure controls this view. No fields, observations or
    repeated records are removed and no child becomes another parent row.
    """
    records = list(value) if isinstance(value, (list, tuple)) else [value]
    records = [item if isinstance(item, dict) else {"value": item} for item in records]
    keys = list(dict.fromkeys(key for item in records for key in item))
    columns = _default_columns(keys, values.settings, values.language, values.column_type)
    children, rows = [], []
    for number, record in enumerate(records, 1):
        cells = []
        for column in columns:
            item = record.get(column.key)
            text = values.cell(item, column)
            if _complex(item) and len(text) > values.formats.table_rendering.nested_cell_chars:
                children.extend(_nested_tables(item, f"{title} / {number} / {column.label}", values))
                text = values.formats.render("answers.nested_count", count=len(item) if isinstance(item, (list, tuple)) else 1)
            cells.append(text)
        rows.append(tuple(cells))
    return [NestedTable(title, tuple(column.label for column in columns), tuple(rows)), *children]


def _render_rows(
    rows: list[dict], columns: list[object], presentation: object, values: _Values
) -> str:
    """Render every projected value using structure/form, without relevance heuristics."""
    if not rows:
        return values.formats.label("observations.no_rows", values.language)
    if not columns:
        return values.formats.render("answers.hidden_rows", count=len(rows))
    # A resolved YAML profile owns its columns, including requested exceptions.
    # Compatibility row-shape detection must not rebuild that declaration.
    monitoring = None if values.detail_rows or values.profile_owner is not None else _monitoring_rows(rows, columns)
    if monitoring is not None:
        rows = monitoring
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
        values.table_policies.append(TablePolicy(headers, len(rows), title=values.table_title,
                                                preserve_columns=presentation.preserve_columns))
        return values.formats.separators["line"].join(lines)
    constants = tuple(i for i, c in enumerate(columns)
                      if len(rows) > 1 and all(row.get(c.key) == rows[0].get(c.key) for row in rows)
                      and rows[0].get(c.key) is not None
                      and values.column_semantics.get(c.key, {}).get("field", c.key.rsplit(".", 1)[-1])
                          not in values.formats.table_rendering.primary_compact_fields
                      and rows[0].get(c.key) not in values.column_semantics.get(c.key, {}).get("unknown_values", []))
    values.exact_columns, values.precision = set(), {}
    for c in columns:
        if c.unit != "bytes":
            continue
        declared_precision = getattr(c, 'decimal_places', None)
        first = values.settings.quantity_decimal_places if declared_precision is None else declared_precision
        last = max(first, values.settings.quantity_max_decimal_places) if declared_precision is None else first
        for precision in range(first, last + 1):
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
            if declared_precision is not None:
                continue
            values.exact_columns.add(c.key)
    if presentation.purpose in values.formats.table_rendering.preserve_columns_purposes:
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
                    label=_scalar(column.label, values.formats),
                    value=values.cell(row.get(column.key), column),
                )
                for column in columns
            )
            for row in rows
        )
    if kind != "table" and (presentation.purpose == "details" or (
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
                    lines.extend(values.details(value, _scalar(column.label, values.formats)))
                else:
                    lines.append(
                        values.formats.render(
                            "answers.field",
                            label=_scalar(column.label, values.formats),
                            value=values.cell(value, column),
                        )
                    )
        return values.formats.separators["line"].join(lines)
    if kind == "table":
        def table_cell(row, column, nested):
            """Keep scalar collections legible without wrapping a CIDR between its parts."""
            value = row.get(column.key)
            primary_unknown = values.unknown
            if getattr(column, "format", None) and column.format != "records":
                return values.cell(value, column)
            if isinstance(value, (list, tuple)) and value and not any(_complex(item) for item in value):
                return "<br>".join(values.cell(item, column) for item in value)
            text = values.cell(value, column, summarize=presentation.purpose != "details")
            if _complex(value) and len(text) > values.formats.table_rendering.nested_cell_chars:
                # Unobserved detail cells do not introduce primary missing-value
                # notices. The retained child tables still contain every field.
                nested.extend(_nested_tables(value, column.label, values))
                values.unknown = primary_unknown
                return values.formats.render("answers.nested_count", count=len(value) if isinstance(value, (list, tuple)) else 1)
            return text

        rendered_rows, nested_tables = [], []
        for row in rows:
            nested = []
            rendered_rows.append([table_cell(row, column, nested) for column in columns])
            nested_tables.append(tuple(nested))

        values.table_policies.append(TablePolicy(tuple(c.label for c in columns), len(rows), constants,
                                                True,
                                                values.detail_headers, values.detail_rows,
                                                tuple(i for i, c in enumerate(columns)
                                                      if getattr(c, "compact", None) is not False
                                                      or (presentation.purpose != "details" and
                                                          values.column_semantics.get(c.key, {}).get(
                                                              "field", c.key.rsplit(".", 1)[-1])
                                                          in values.formats.table_rendering.primary_compact_fields)),
                                                tuple(getattr(c, "tooltip", None) for c in columns),
                                                values.table_title, presentation.preserve_columns or presentation.purpose in values.formats.table_rendering.preserve_columns_purposes,
                                                (next((i for i, c in enumerate(columns) if c.key == values.profile_owner), -1)
                                                 if values.profile_owner is not None else next((i for i, c in enumerate(columns)
                                                      if values.column_semantics.get(c.key, {}).get("kind") in {None, "Host", "SemanticHost"}
                                                      and values.column_semantics.get(c.key, {}).get("field") in {None, "name", "host"}
                                                      and not values.column_semantics.get(c.key, {}).get("derived")
                                                      and values.formats.column_role(c.key) == "host"), -1)),
                                                values.detail_members, tuple(nested_tables),
                                                owner_heading=values.profile_owner_heading))
        lines = [
            values.formats.render(
                "answers.table_row",
                cells=values.formats.table["cell_separator"].join(
                    _scalar(c.label, values.formats) for c in columns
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
                    cells
                ),
            )
            for cells in rendered_rows
        )
        return values.formats.separators["line"].join(lines)
    return values.formats.separators["line"].join(
        values.formats.render(
            "answers.list_item",
            text=values.formats.separators["inline"].join(
                values.formats.render(
                    "answers.inline_field",
                    label=_scalar(c.label, values.formats),
                    value=values.cell(
                        row.get(c.key), c, summarize=presentation.purpose != "details"
                    ),
                )
                for c in columns
            ),
        )
        for row in rows
    )


def scalar_fact_paths(result: dict) -> list[str]:
    """Publish canonical metadata paths and unambiguous singleton aliases."""
    paths = []

    def visit(value, path):
        if isinstance(value, dict) and set(value) != {"decimal"}:
            for key, item in value.items():
                visit(item, path + "." + key)
        elif not isinstance(value, list):
            paths.append(path)

    visit(result.get("facts", {}), "facts")
    rows = result.get("rows", [])
    if len(rows) == 1:
        for key, value in rows[0].items():
            if key.split(".", 1)[0] not in result and (
                not isinstance(value, (dict, list)) or isinstance(value, dict) and set(value) == {"decimal"}
            ):
                paths.append(key)
    return paths


def fact_value(result: dict, path: str):
    """Resolve a declared scalar path, including projected keys containing literal dots."""
    rows = result.get("rows", [])
    # A singleton projection has an unambiguous scalar alias. Never choose an
    # arbitrary row of a multirow selection or shadow a result metadata path.
    if path.split(".", 1)[0] not in result and len(rows) == 1 and path in rows[0]:
        value = rows[0][path]
        if isinstance(value, (dict, list)) and not (isinstance(value, dict) and set(value) == {"decimal"}):
            raise QueryError("fact_requires_scalar_value")
        return value
    value, parts = result, path.split(".")
    while parts:
        remaining = ".".join(parts)
        if isinstance(value, dict) and remaining in value:
            value, parts = value[remaining], []
        elif isinstance(value, dict):
            # Projected column names can contain dots before a fact operation.
            size = next((size for size in range(len(parts) - 1, 0, -1)
                         if ".".join(parts[:size]) in value), 1)
            value, parts = value[".".join(parts[:size])], parts[size:]
        elif isinstance(value, list) and parts[0].isdecimal():
            value = value[int(parts.pop(0))]
        else:
            raise QueryError("fact_requires_scalar_path")
    if isinstance(value, (dict, list)) and not (isinstance(value, dict) and set(value) == {"decimal"}):
        raise QueryError("fact_requires_scalar_value")
    return value


def _result_has_gaps(result: dict) -> bool:
    """Read the query standard's assessments without inferring absence from rows."""
    if "execution_status" in result:
        coverage = result.get("coverage", {})
        return bool(result.get("issues")) or result["execution_status"] != "complete" or any(
            coverage.get(domain) != "complete" for domain in ("objects", "fields", "predicates")
        )
    # Previously saved selections predate the standard's independent metadata.
    return not result.get("query_complete", False)


def _coverage_summary(result: dict, values: _Values, columns: list, *, details=False) -> list[str]:
    """Render assessed gaps once; previews and internal metadata are not user gaps."""
    coverage = result.get("coverage", {})
    lines = []
    def notice(key, **parameters):
        lines.append(values.formats.label("answers." + key, values.language).format(**parameters))
    def caption(key):
        selected = next((column.label for column in columns if column.key == key), None)
        field = result.get("column_semantics", {}).get(key, {}).get("field", key)
        labels = values.settings.field_labels.get(key) or values.settings.field_labels.get(field, {})
        return selected or labels.get(values.language, labels.get("en", key))
    if result.get("execution_status") in {"partial", "failed"}:
        notice("execution_incomplete")
    if coverage.get("objects") in {"partial", "unknown"}:
        lldp_only = bool(result.get("issues")) and all(issue.get("code") == "unresolved_lldp_peer"
                                                       for issue in result["issues"])
        notice("coverage_links" if lldp_only else "coverage_objects")
    counts = coverage.get("field_counts") or coverage.get("matched_field_counts") or {}
    explicit_field_assessment = bool(columns and counts)
    if columns:
        selected = {column.key for column in columns}
        counts = {key: count for key, count in counts.items() if key in selected}
    for key, count in counts.items() if details or values.formats.table_rendering.field_coverage == "always" else ():
        missing = count.get("missing", count.get("unknown", 0))
        uncertain = count.get("uncertain", 0)
        total = count.get("known", 0) + count.get("unknown", 0)
        if missing:
            notice("coverage_missing", label=caption(key), count=missing, total=total)
        if uncertain:
            notice("coverage_uncertain", label=caption(key), count=uncertain, total=total)
    for key, count in coverage.get("aggregate_operands", {}).items():
        if count.get("unknown") and (not columns or key in {column.key for column in columns}):
            notice("coverage_aggregate", label=caption(key), count=count["unknown"])
    if coverage.get("fields") in {"partial", "unknown"} and not any(
            count.get("unknown") for count in counts.values()) and not coverage.get("aggregate_operands") and not explicit_field_assessment:
        notice("coverage_fields")
    if coverage.get("unknown_filters"):
        if details or values.formats.table_rendering.predicate_counts == "always":
            notice("coverage_predicates", count=coverage.get("unknown_filters", 0))
        else:
            notice("coverage_predicates_unknown")
    elif coverage.get("predicates") in {"partial", "unknown"}:
        notice("coverage_predicates_unknown")
    for problem in result.get("issues", []) if details or values.formats.observation_display.get("show_source_diagnostics", False) else []:
        message = problem.get("message") or problem.get("reason") or problem.get("error") or problem.get("code")
        if message:
            notice("source_issue", source=problem.get("source", result.get("source", "query")), message=message)
    return list(dict.fromkeys(lines))


def render_answer(
    draft: object,
    service: RetainedResultReader,
    *,
    scope: str,
    settings: PresentationSettings,
    language: str = "en",
    declaration: InfrastructureDeclaration,
) -> str:
    """Deliver the retained projection and summaries without sampling their contents."""
    values = _Values(settings, language, declaration.standard.models["Column"])
    validate_profile_selections(draft, service, settings.profile_catalog, values.column_type, scope=scope)
    presentation = draft.presentation.model_copy(update={
        "kind": declaration.forms.presentation.renderer_capabilities[draft.presentation.kind],
        "result_refs": selected_row_references(draft),
    })
    blocks = list(draft.content.paragraphs)
    emitted_observation_notes = set()
    emitted_coverage_notes = set()
    overview_notice_emitted = False
    observation_contexts = []
    selected_refs = []
    if presentation.kind == "code":
        blocks = [
            values.formats.render(
                "answers.code",
                fence="```",
                language=presentation.language,
                text=values.formats.separators["block"].join(blocks),
            )
        ]
    elif presentation.kind == "list":
        blocks = [
            values.formats.separators["line"].join(
                values.formats.render("answers.list_item", text=paragraph)
                for paragraph in blocks
            )
        ]
    elif presentation.kind == "steps":
        blocks = [
            values.formats.separators["line"].join(
                values.formats.render("answers.step", number=i, text=paragraph)
                for i, paragraph in enumerate(blocks, 1)
            )
        ]
    for block in draft.content.blocks:
        kind = declaration.forms.blocks.renderer_capabilities[block.kind]
        if kind == "code":
            blocks.append(_code(block.text or values.formats.separators["line"].join(block.items),
                                block.language, values.formats))
            if block.text:
                blocks.extend(block.items)
        elif kind == "steps":
            if block.text:
                blocks.append(block.text)
            blocks.append(
                values.formats.separators["line"].join(
                    values.formats.render("answers.step", number=i, text=item)
                    for i, item in enumerate(block.items, 1)
                )
            )
        else:
            blocks.append(block.text)
            blocks.extend(block.items)
    fact_lines = []
    seen_facts = set()
    for fact in draft.content.facts:
        try:
            result = service.result(fact.result_ref, scope=scope)
            value = fact_value(result, fact.key)
            parts = fact.key.split(".", 2)
            key = parts[2] if len(parts) == 3 and parts[0] == "rows" and parts[1].isdecimal() else fact.key
            metadata = result.get("column_semantics", {}).get(key, {})
            policy = field_policy(settings.profile_catalog, metadata)
            requested_fact = getattr(fact, "requested", False)
            if _reference(value) and not (presentation.show_references or requested_fact):
                continue
            if (policy.get("placement") == "hidden"
                    or policy.get("placement") == "on_request" and not requested_fact
                    or policy.get("placement") == "diagnostic" and not requested_fact and presentation.purpose != "diagnosis"):
                continue
            identity = policy.get("equivalent") or ((metadata.get("kind"), metadata.get("field"))
                                                    if metadata.get("kind") and metadata.get("field") else None)
            identity = (metadata["object_scope"], identity) if metadata.get("object_scope") and identity is not None else ("column", key)
            token = (fact.result_ref, parts[1] if len(parts) == 3 and parts[0] == "rows" else "0",
                     str(identity), fact.unit, fact.display_unit, type(value).__name__, str(value))
            if identity is not None and value is not None and token in seen_facts:
                continue
            seen_facts.add(token)
            labels = policy.get("labels", {})
            if getattr(fact, "display", None) == "code":
                # A code fact is source-bound: preserve the original scalar,
                # including delimiters and newlines, rather than table escaping.
                text = value if isinstance(value, str) else values.cell(value, fact)
                fact_lines.append(values.formats.render("answers.fact",
                    label=labels.get(language, labels.get("en", fact.label)),
                    value=values.formats.separators["block"] + _code(text, "", values.formats)))
                continue
            fact_lines.append(values.formats.render("answers.fact", label=labels.get(language, labels.get("en", fact.label)),
                                                   value=values.cell(value, fact)))
        except (QueryError, KeyError, IndexError, TypeError, ValueError):
            blocks.append(
                values.formats.label("observations.fact_reference_unavailable"
                    if presentation.purpose in {"diagnosis", "details"} else "observations.fact_unavailable", language).format(
                    label=fact.label, reference=fact.result_ref, key=fact.key
                )
            )
    if fact_lines:
        blocks.append(values.formats.join("line", fact_lines))
    references = dict.fromkeys([*presentation.result_refs,
                                *(fact.result_ref for fact in draft.content.facts)])
    for reference in references:
        try:
            result = service.result(reference, scope=scope)
        except (QueryError, KeyError, ValueError, TypeError):
            if reference not in presentation.result_refs:
                # The fact already has its own unavailable notice above.
                # A broken scalar ref must not add a duplicate raw ID warning.
                continue
            blocks.append(
                values.formats.label("observations.result_reference_unavailable", language).format(
                    reference=reference
                )
            )
            continue
        selected_refs.append(result.get("result_ref", reference))
        resolved_profile = None
        values.column_semantics = dict(result.get("column_semantics", {}))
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
                         for row in record_view(result.get("rows", []), result.get("column_semantics", {}))[0]]})
        for note in observation_notes(result, values.formats, language, diagnosis=presentation.purpose in {"diagnosis", "details"}):
            if note not in emitted_observation_notes:
                emitted_observation_notes.add(note)
        # The declared row view uses the complete retained projection, regardless
        # of preview size. A fact reference alone does not request a table.
        if reference in presentation.result_refs and presentation.include_rows:
            rows = result.get("rows", [])
            values.detail_headers, values.detail_rows = (), ()
            # A sole record projection exposes its real fields to display
            # selections; source rows and their original lineage stay retained.
            view, _ = record_view(rows, result.get("column_semantics", {}))
            requested = presentation.result_columns.get(reference, presentation.columns)
            profile_selection = getattr(presentation, "result_profiles", {}).get(reference)
            automatic_record = not requested and any(
                spec.get("record_fields") and not spec.get("record_kind")
                for spec in result.get("column_semantics", {}).values())
            profile_keys = set()
            if profile_selection is not None:
                rows, profile_keys, values.column_semantics = profile_record_view(result, profile_selection)
            elif view is not rows and (automatic_record or requested and all(
                    any(column.key in row for row in view) for column in requested)):
                rows = view
                values.column_semantics = projected_semantics(result)
            keys = list(dict.fromkeys(key for row in rows for key in row))
            keys.extend(sorted(profile_keys - set(keys)))
            selected_keys = result.get("display_columns") or keys
            defaults = _default_columns(selected_keys, values.settings, language, values.column_type)
            resolved_profile = None
            values.profile_owner = None
            values.profile_owner_heading = False
            if profile_selection is not None:
                resolved_profile = profile_columns(profile_selection, settings.profile_catalog, rows,
                    set(keys) or set(result.get("columns", [])), purpose=presentation.purpose,
                    language=language, column_type=values.column_type, metadata=values.column_semantics)
                columns = list(resolved_profile.primary)
                values.profile_owner = resolved_profile.owner_key or False
                values.profile_owner_heading = resolved_profile.owner_heading
            elif reference in presentation.result_columns:
                columns = presentation.result_columns[reference] or defaults
            elif presentation.columns:
                columns = [column for column in presentation.columns if column.key in keys]
                if len(columns) != len(presentation.columns):
                    # Shared display preferences must not fabricate cells in
                    # heterogeneous projections or hide their distinct fields.
                    columns = [*columns, *(column for column in defaults if column.key not in {item.key for item in columns})]
            else:
                columns = defaults
            if resolved_profile is None and settings.profile_catalog is not None:
                columns = list(display_columns(columns, (), rows, values.column_semantics,
                    settings.profile_catalog, purpose=presentation.purpose, language=language)[0])
            if any(column.key not in keys for column in columns) and rows:
                columns = [column for column in columns if column.key in keys] or _default_columns(selected_keys, values.settings, language, values.column_type)
                blocks.append(values.formats.label("observations.missing_columns", language))
            diagnostic_columns = (set(values.formats.table_rendering.diagnostic_columns)
                                  if resolved_profile is None and presentation.purpose != "details"
                                  and not presentation.preserve_columns else set())
            meaningful = [column for column in columns if column.key not in diagnostic_columns]
            columns = meaningful or columns
            # One retained row remains one displayed entity. A child table is
            # selected explicitly through UNWIND, never inferred from its cells.
            # Expanding a record introduces child fields after the top-level
            # selection. Apply the same policy to their declared field names.
            def is_diagnostic(key):
                return (key in diagnostic_columns or
                        values.column_semantics.get(key, {}).get('field', key.rsplit('.', 1)[-1]) in diagnostic_columns)
            meaningful = [column for column in columns if not is_diagnostic(column.key)]
            columns = meaningful or columns
            full_view = rows
            columns = _display_columns(
                columns, rows, presentation.show_references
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
                if duplicate is not None and values.formats.table_rendering.deduplicate_columns and resolved_profile is None:
                    if values.formats.table_rendering.merge_alias_labels:
                        duplicate.label += values.formats.table_rendering.column_alias_separator + column.label
                else:
                    kept.append(column.model_copy())
            columns = kept
            if presentation.purpose != "details" and resolved_profile is None:
                source_keys = {column.key for column in columns}
                rows, columns, expanded = overview_projection(rows, columns, values.settings, language, values.column_type,
                                                              values.column_semantics)
                if expanded and not overview_notice_emitted:
                    blocks.append(values.formats.label("answers.record_overview", language))
                    overview_notice_emitted = True
                overview_gaps = []
                for column in columns:
                    missing = sum(row.get(column.key) is None for row in rows)
                    if column.key not in source_keys and missing:
                        overview_gaps.append(values.formats.label("answers.coverage_missing", language).format(
                            label=column.label, count=missing, total=len(rows)))
                if overview_gaps:
                    # One coverage block leaves the first-page message budget for rows.
                    blocks.append(values.formats.separators["line"].join(overview_gaps))
            # Saved map aggregates may acquire typed transport envelopes. Their
            # list index is not an endpoint identity or a requested map field.
            rows = [{key: [item["properties"] if isinstance(item, dict)
                           and isinstance(item.get("label"), str) and isinstance(item.get("properties"), dict)
                           and set(item) <= {"label", "key", "properties"} else item for item in value]
                     if values.column_semantics.get(key, {}).get("map_values") and isinstance(value, list) else value
                     for key, value in row.items()} for row in rows]
            rows = [
                _visible(row, presentation.show_references, values.formats)
                for row in rows
            ]
            values.table_title = presentation.result_titles.get(reference, "")
            values.detail_members = False
            details = result.get("group_details", {})
            visible_unknown = values.unknown
            if resolved_profile is not None:
                if profile_selection.members is not None:
                    values.detail_members = True
                    source = details["source"]
                    detail_source, detail_keys, detail_metadata = profile_record_view(source, profile_selection.members)
                    member_profile = profile_columns(profile_selection.members, settings.profile_catalog,
                        detail_source, detail_keys, purpose=presentation.purpose, language=language,
                        column_type=values.column_type, metadata=detail_metadata)
                    detail_columns = [*member_profile.primary, *member_profile.details]
                    metadata = values.column_semantics
                    values.column_semantics = detail_metadata
                    rendered_details = [tuple(values.cell(_visible(row.get(column.key), presentation.show_references, values.formats), column)
                                              for column in detail_columns) for row in detail_source]
                    values.column_semantics = metadata
                    values.detail_headers = tuple(column.label for column in detail_columns)
                    values.detail_rows = tuple(tuple(rendered_details[index] for index in members) for members in details["members"])
                elif resolved_profile.details:
                    values.detail_headers = tuple(column.label for column in resolved_profile.details)
                    values.detail_rows = tuple((tuple(values.cell(_visible(row.get(column.key), presentation.show_references,
                        values.formats), column) for column in resolved_profile.details),) for row in full_view)
            elif details and (settings.profile_catalog is None or settings.profile_catalog.selection.implicit_details):
                values.detail_members = True
                source = details["source"]
                detail_source = record_view(source.get("rows", []), source.get("column_semantics", {}))[0]
                detail_keys = list(dict.fromkeys(key for row in detail_source for key in row))
                detail_columns = _display_columns(_default_columns(detail_keys, values.settings, language, values.column_type),
                                                  detail_source, presentation.show_references)
                metadata = values.column_semantics
                values.column_semantics = projected_semantics(source)
                rendered_details = [tuple(values.cell(_visible(row.get(column.key), presentation.show_references, values.formats), column)
                                          for column in detail_columns) for row in detail_source]
                values.column_semantics = metadata
                values.detail_headers = tuple(column.label for column in detail_columns)
                values.detail_rows = tuple(tuple(rendered_details[index] for index in members) for members in details["members"])
            elif rows and (settings.profile_catalog is None or settings.profile_catalog.selection.implicit_details):
                # Primary columns do not restrict the retained Details view.
                # No additional model request or acquisition is needed.
                full_keys = list(dict.fromkeys(key for row in full_view for key in row))
                if len(full_view) == len(rows) and set(full_keys) - {column.key for column in columns}:
                    supplementary_keys = [key for key in full_keys if key not in {column.key for column in columns}
                                          and not is_diagnostic(key)
                                          and not (values.formats.column_role(key) == "host"
                                              and len({str(row.get(key)) for row in full_view}) == 1)]
                    full_columns = _display_columns(_default_columns(supplementary_keys,
                        values.settings, language, values.column_type), full_view, presentation.show_references)
                    common = [column for column in full_columns if len(full_view) > 1
                              and full_view[0].get(column.key) not in (None, "", [], {})
                              and not _complex(full_view[0].get(column.key))
                              and full_view[0].get(column.key) not in values.column_semantics.get(column.key, {}).get("unknown_values", [])
                              and all(row.get(column.key) == full_view[0].get(column.key) for row in full_view)]
                    if common:
                        blocks.append(values.formats.join("line", [values.formats.render("answers.inline_field",
                            label=column.label, value=values.cell(full_view[0][column.key], column)) for column in common]))
                        full_columns = [column for column in full_columns if column not in common]
                    values.detail_headers = tuple(column.label for column in full_columns)
                    values.detail_rows = tuple((tuple(values.cell(_visible(row.get(column.key),
                        presentation.show_references, values.formats), column) for column in full_columns),)
                        for row in full_view)
            # Preparing retained Details must not emit a missing-value legend
            # for cells which are absent from the primary presentation.
            values.unknown = visible_unknown
            if values.table_title:
                blocks.append(values.table_title)
            first_policy = len(values.table_policies)
            row_presentation = (presentation.model_copy(update={"kind": settings.profile_catalog.selection.kind,
                "preserve_columns": resolved_profile.preserve_columns or presentation.preserve_columns})
                if resolved_profile is not None else presentation)
            blocks.append(_render_rows(rows, columns, row_presentation, values))
            nested = [table for policy in values.table_policies[first_policy:]
                      for tables in policy.nested_tables for table in tables]
            logger.info("ANSWER_TABLE result_ref=%s retained_rows=%s rendered_rows=%s columns=%s kind=%s purpose=%s delivery=%s nested_tables=%s nested_rows=%s profile=%s owner=%s headers=%s detail_headers=%s",
                        reference, len(result.get("rows", [])), len(rows), [column.key for column in columns],
                        presentation.kind, presentation.purpose, presentation.delivery, len(nested), sum(len(table.rows) for table in nested),
                        profile_selection.profile if profile_selection is not None else None,
                        resolved_profile.owner_key if resolved_profile is not None else None,
                        [column.label for column in columns], list(values.detail_headers))
            values.detail_headers, values.detail_rows = (), ()
            values.table_title = ""
            values.detail_members = False
            values.profile_owner = None
            values.profile_owner_heading = False
        for name, summary in result.get("summaries", {}).items():
            values.detail_headers, values.detail_rows = (), ()
            if not summary:
                continue
            # Summaries are primarily evidence for the prose.  Render only the
            # aggregate tables the final presentation explicitly selected.
            if name not in presentation.summary_columns:
                continue
            keys = list(dict.fromkeys(key for row in summary for key in row))
            summary_columns = presentation.summary_columns.get(
                name
            ) or _default_columns(keys, values.settings, language, values.column_type)
            if any(column.key not in keys for column in summary_columns):
                summary_columns = [column for column in summary_columns if column.key in keys]
                if not summary_columns:
                    summary_columns = _default_columns(
                        keys, values.settings, language, values.column_type
                    )
                blocks.append(values.formats.label("observations.missing_columns", language))
            summary_columns = _display_columns(
                summary_columns, summary, presentation.show_references
            )
            summary = [
                _visible(row, presentation.show_references, values.formats)
                for row in summary
            ]
            if not summary_columns:
                continue
            blocks.append(
                values.formats.render(
                    "answers.summary",
                    name=name,
                    text=_render_rows(
                        summary, summary_columns, presentation, values
                    ),
                )
            )
        # The source's coverage is always emitted, even if the model omits caveats.
        if _result_has_gaps(result) and values.formats.table_rendering.coverage_detail == "summary":
            notice_columns = presentation.result_columns.get(reference, presentation.columns)
            if reference in getattr(presentation, "result_profiles", {}):
                notice_columns = list(resolved_profile.primary) if resolved_profile is not None else []
            if reference not in presentation.result_refs:
                notice_columns = [fact.model_copy(update={"key": fact.key.removeprefix("rows.0.")})
                                  for fact in draft.content.facts if fact.result_ref == reference]
            notes = _coverage_summary(result, values, notice_columns,
                                      details=presentation.purpose in {"diagnosis", "details"})
            if not notes and result.get("issues"):
                notes = [values.text[1]]
            if notes:
                blocks.append(values.formats.separators["line"].join(note for note in notes if note not in emitted_coverage_notes))
                emitted_coverage_notes.update(notes)
        elif _result_has_gaps(result):
            # Preserve technical diagnostics in the result; ordinary delivery
            # needs one relevant limitation, not raw producer error strings.
            blocks.append(values.text[1])
            if presentation.purpose == "details" and values.formats.table_rendering.coverage_detail == "full":
                blocks.append(values.formats.separators["line"].join(values.details(
                    _visible(result.get("coverage", {}), presentation.show_references, values.formats), "coverage")))
                if result.get("issues"):
                    blocks.append(values.formats.render("answers.issues",
                        text=values.formats.separators["line"].join(values.details(
                            _visible(result["issues"], presentation.show_references, values.formats), "issues"))))
    blocks.extend(sorted(emitted_observation_notes))
    blocks.extend(draft.content.caveats)
    blocks.extend(dict.fromkeys(values.diagnostics))
    if values.unknown:
        blocks.append(values.text[2])
    return RenderedAnswer(
        values.formats.separators["block"].join(block for block in blocks if block).strip(),
        tables=values.table_policies, delivery=presentation.delivery, page_size=presentation.page_size,
        observation_contexts=observation_contexts, observation_notes=emitted_observation_notes,
        result_refs=selected_refs, presentation=presentation.model_dump(),
    )



def render_problem_report(
    result: dict, *, settings: PresentationSettings,
    declaration: InfrastructureDeclaration, language: str,
    presentation: dict,
) -> str:
    """Render a fixed command through the same normalized answer standard."""
    from nerdush.topology2.problems import problem_report_text

    reference = result.get("result_ref", "report")

    class Report:
        """Expose already-read command evidence without any source capability."""

        def result(self, selected: str, *, scope: str) -> dict:
            """Read only this command's retained report."""
            if selected != reference:
                raise QueryError("result_expired_or_unknown")
            return result

    draft = declaration.standard.normalize_answer({
        "content": {"paragraphs": problem_report_text(
            result, language, formats=settings.message_formats)},
        "presentation": {**presentation, "result_refs": [reference]},
    })
    return render_answer(draft, Report(), scope="command", settings=settings,
                         language=language, declaration=declaration)
