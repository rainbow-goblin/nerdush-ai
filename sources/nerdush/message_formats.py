"""Load message appearance from YAML, independently of evidence and delivery logic."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from string import Formatter
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class MonitoringFormat(BaseModel):
    """Display choices; monitoring state semantics remain in the source adapter."""

    model_config = ConfigDict(extra="forbid")
    layout: Literal["blockquote", "grid"]
    columns: list[Literal["state", "host", "age", "details"]]
    state_marker: str = Field(min_length=1)
    icons: dict[str, str]
    include_service: bool

    @model_validator(mode="after")
    def complete_columns_and_icons(self):
        """Reject incomplete policy at startup rather than during a reply."""
        if len(self.columns) != 4 or set(self.columns) != {
            "state",
            "host",
            "age",
            "details",
        }:
            raise ValueError(
                "Monitoring columns must contain state, host, age and details once"
            )
        if set(self.icons) != {"ok", "warn", "crit", "unknown"}:
            raise ValueError("Monitoring icons require ok, warn, crit and unknown")
        if any(not value.strip() for value in self.icons.values()):
            raise ValueError("Monitoring icons must be nonempty")
        return self


class NativeColumnStyle(BaseModel):
    """Exact display aliases; no selection, question parsing or value inference."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    label: str | None = Field(default=None, min_length=1)
    value_aliases: dict[str, str] = Field(default_factory=dict)


class TableRendering(BaseModel):
    """YAML policy for every table, including ordinary model-authored Markdown."""

    model_config = ConfigDict(extra="forbid")
    layout: Literal["auto", "blockquote", "grid"]
    grid_max_columns: int = Field(ge=1)
    healthy_column_order: list[str]
    details_priority_weight: float = Field(ge=1)
    deduplicate_columns: bool
    merge_alias_labels: bool = True
    column_alias_separator: str = Field(min_length=1)
    equivalent_columns: list[list[str]] = Field(default_factory=list)
    multirow_grid: bool
    contextual_constants: bool
    model_tables_contextual_constants: bool = False
    preserve_columns_purposes: list[str] = Field(default_factory=list)
    preserved_columns_layout: Literal["auto", "blockquote", "grid"] = "grid"
    coverage_detail: Literal["summary", "full"] = "summary"
    field_coverage: Literal["always", "diagnosis"] = "always"
    predicate_counts: Literal["always", "diagnosis"] = "always"
    diagnostic_columns: list[str] = Field(default_factory=list)
    exact_byte_fields: list[str] = Field(default_factory=list)
    default_display_units: dict[str, str] = Field(default_factory=dict)
    primary_compact_fields: list[str] = Field(default_factory=list)
    nested_cell_chars: int = Field(default=160, ge=32)
    native_columns: dict[str, NativeColumnStyle] = Field(default_factory=dict)
    column_roles: dict[str, list[str]]
    states: dict[str, dict[str, Literal["ok", "warn", "crit", "unknown"]]]

    @model_validator(mode="after")
    def complete_roles(self):
        """Catch missing role/state domains once during catalogue loading."""
        if set(self.column_roles) != {
            "state",
            "host_state",
            "host",
            "identity",
            "age",
            "details",
            "service",
        }:
            raise ValueError("Table column role policy is incomplete")
        if len(set(self.healthy_column_order)) != len(
            self.healthy_column_order
        ) or not set(self.healthy_column_order) <= set(self.column_roles):
            raise ValueError("Healthy column order requires distinct known roles")
        if set(self.states) != {"services", "hosts"}:
            raise ValueError("Table state mappings require services and hosts")
        aliases = [
            value.strip().casefold()
            for values in self.column_roles.values()
            for value in values
        ]
        if not all(aliases) or len(aliases) != len(set(aliases)):
            raise ValueError("Table column roles must have unique nonempty aliases")
        return self


class MessageFormats(BaseModel):
    """Validated templates and five-language labels; no executable template language."""

    model_config = ConfigDict(extra="forbid")
    languages: list[str]
    unknown_value: str = Field(min_length=1)
    templates: dict[str, str]
    labels: dict[str, dict[str, str]]
    monitoring: MonitoringFormat
    table: dict[str, str]
    table_rendering: TableRendering
    separators: dict[str, str]
    tool_catalog: list[dict[str, object]]
    command_menu: list[dict[str, str]]
    observation_display: dict[str, bool] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_catalog(self):
        """Check the interface once; attribute/index access in placeholders is forbidden."""
        languages = {"en", "ru", "he", "es", "pt"}
        if set(self.languages) != languages:
            raise ValueError("Telegram formats require all five supported languages")
        for key in _TEMPLATE_FIELDS:
            if key not in self.templates:
                raise ValueError(f"Missing Telegram template: {key}")
        for key, template in self.templates.items():
            required = _TEMPLATE_FIELDS.get(key)
            if not isinstance(template, str) or not template.strip():
                raise ValueError(f"Missing Telegram template: {key}")
            fields = set()
            for _, name, spec, conversion in Formatter().parse(template):
                if name is not None:
                    if (
                        not name.isidentifier()
                        or conversion is not None
                        or "{" in spec
                        or "}" in spec
                    ):
                        raise ValueError(f"Unsafe Telegram template placeholder: {key}")
                    fields.add(name)
            if required is not None and fields != required:
                raise ValueError(
                    f"Invalid Telegram template fields: {key}; expected {sorted(required)}"
                )
        for key in _LABEL_KEYS:
            translations = self.labels.get(key, {})
            if set(translations) != languages or any(
                not isinstance(v, str) or not v.strip() for v in translations.values()
            ):
                raise ValueError(f"Incomplete Telegram translations: {key}")
        if set(self.table) != {"cell_separator", "separator_cell"} or any(
            not v for v in self.table.values()
        ):
            raise ValueError(
                "Telegram table policy requires cell_separator and separator_cell"
            )
        if set(self.separators) != {
            "line",
            "block",
            "inline",
            "items",
            "grid_cells",
            "grid_border",
            "grid_padding",
            "list_indent",
        } or any(not value for value in self.separators.values()):
            raise ValueError("Telegram separator policy is incomplete")
        if (
            len(self.separators["grid_padding"]) != 1
            or len(self.separators["grid_border"]) != 1
        ):
            raise ValueError("Grid padding and border must be single characters")
        for group in self.tool_catalog:
            if not isinstance(group.get("heading"), str) or not isinstance(
                group.get("tools"), dict
            ):
                raise ValueError("Invalid Telegram tool catalogue")
        for item in self.command_menu:
            if (
                set(item) != {"command", "description"}
                or not re.fullmatch(r"[a-z0-9_]{1,32}", item["command"])
                or not 1 <= len(item["description"]) <= 256
            ):
                raise ValueError("Invalid Telegram command menu")
        return self

    def render(self, template_key: str, **values: object) -> str:
        """Substitute calculated values; callers own escaping appropriate to their channel."""
        template = self.templates.get(template_key)
        if template is None:
            # Standalone/older catalogues use bundled YAML only as a fallback.
            template = _bundled_formats().templates[template_key]
        try:
            return template.format(**values)
        except (KeyError, ValueError, IndexError):
            # Optional/new forms in a custom catalogue may lag behind runtime.
            # Preserve useful data using the bundled YAML appearance fallback.
            return _bundled_formats().templates[template_key].format(**values)

    def label(self, key: str, language: str) -> str:
        """Use English for unsupported delivery languages, without a model call."""
        labels = self.labels.get(key) or _bundled_formats().labels[key]
        return labels.get(language, labels["en"])

    def join(self, kind: str, values) -> str:
        """Compose rendered pieces using the catalogue's spacing policy."""
        return self.separators[kind].join(values)

    def column_role(self, header: str) -> str | None:
        """Resolve a display header using only the configured aliases and localized captions."""
        normalized = header.strip().strip("*_`").casefold()
        if self.table_rendering.column_alias_separator in normalized:
            roles = [
                self.column_role(part)
                for part in normalized.split(
                    self.table_rendering.column_alias_separator
                )
            ]
            return next((role for role in roles if role is not None), None)
        if normalized == self.monitoring.state_marker.casefold():
            return "state"
        for role, names in self.table_rendering.column_roles.items():
            if normalized in {name.casefold() for name in names}:
                return role
        for role in ("host", "age", "details", "service"):
            if normalized in {
                v.casefold() for v in self.labels["monitoring." + role].values()
            }:
                return role
        return None

    def state_icon(self, value: object, *, host_state: bool = False) -> str | None:
        """Keep host/service state meanings distinct and preserve already-rendered icons."""
        normalized = str(value).strip().strip("*_`").casefold()
        for icon in self.monitoring.icons.values():
            if normalized == icon.casefold() or normalized.startswith(
                icon.casefold() + " "
            ):
                return icon
        states = self.table_rendering.states["hosts" if host_state else "services"]
        category = states.get(normalized)
        if category is None:
            for token in re.split(r"\s+", normalized):
                if token in states:
                    category = states[token]
                    break
        return self.monitoring.icons[category] if category else None

    def age(self, seconds: int | None) -> str:
        """Apply the external duration format to an already-calculated elapsed value."""
        if seconds is None:
            return self.unknown_value
        seconds = max(0, seconds)
        key = (
            "age.days"
            if seconds >= 86400
            else "age.hours"
            if seconds >= 3600
            else "age.minutes"
        )
        return self.render(
            key,
            days=seconds // 86400,
            hours=(seconds % 86400) // 3600,
            minutes=(seconds % 3600) // 60,
        )


def load_message_formats(path: str | Path) -> MessageFormats:
    """Read and validate a configured UTF-8 YAML catalogue before serving requests."""
    with Path(path).open(encoding="utf-8") as stream:
        return MessageFormats.model_validate(yaml.safe_load(stream))


@lru_cache(maxsize=1)
def _bundled_formats() -> MessageFormats:
    """Load the repository's YAML policy once for standalone renderers and tests."""
    return load_message_formats(
        Path(__file__).resolve().parents[1] / "YAML/presentation" / "telegram.yml"
    )


def default_message_formats() -> MessageFormats:
    """Give each settings object an independent copy of the YAML-backed policy."""
    return _bundled_formats().model_copy(deep=True)


# Renderer interface, not appearance defaults. Actual text and markup live in YAML.
_TEMPLATE_FIELDS = {
    "organization.current": {"label", "name"},
    "organization.menu": {"current", "choice"},
    **{
        f"html.{key}": {"text"}
        for key in (
            "blockquote",
            "heading",
            "bold",
            "italic",
            "strike",
            "code",
            "code_block",
            "task_checked",
            "task_unchecked",
        )
    },
    "html.link": {"url", "text"},
    "html.ordered_item": {"indent", "number", "text"},
    "html.bullet_item": {"indent", "text"},
    "html.rule": set(),
    "grid.cell": {"value", "padding"},
    "grid.separator": {"line"},
    "persona.menu": {"title", "role_label", "role", "style_label", "style"},
    "persona.selected": {"label"},
    "monitoring.title": {"age", "state", "host"},
    "monitoring.detail_line": {"text"},
    "monitoring.service_details": {"output", "service"},
    "monitoring.counts": {"services_label", "services", "hosts_label", "hosts"},
    "age.days": {"hours", "days"},
    "age.hours": {"minutes", "hours"},
    "age.minutes": {"minutes"},
    "paging.caption": {"of_label", "rows_label", "first", "last", "total"},
    "paging.panel_suffix": {"panel", "panels_label", "panels"},
    "paging.grid": {"rows", "header", "caption"},
    "paging.full_text": {"row", "column", "label"},
    "paging.clip_suffix": {"count"},
    "paging.notice": {
        "total_label",
        "shown_label",
        "noun",
        "shown",
        "remaining_label",
        "question",
        "total",
        "remaining",
    },
    "paging.next_button": {"count", "label"},
    "answers.field": {"value", "label"},
    "answers.inline_field": {"value", "label"},
    "answers.row_number": {"number"},
    "answers.table_row": {"cells"},
    "answers.list_item": {"text"},
    "answers.step": {"text", "number"},
    "answers.code": {"text", "language", "fence"},
    "answers.empty_rows": set(),
    "answers.hidden_rows": {"count"},
    "answers.issues": {"text"},
    "commands.hello": {"commands", "redis_status", "version"},
    "commands.redis_ok": set(),
    "commands.redis_error": {"error"},
    "commands.new": {"session_id"},
    "commands.end": {"session_id"},
    "commands.no_active": set(),
    "commands.status_inactive": set(),
    "commands.timestamp": {"age", "timestamp"},
    "commands.prompt_unmeasured": set(),
    "commands.prompt_volume": {
        "dynamic_kib",
        "measured_calls",
        "last_stable_kib",
        "stable_kib",
        "last_dynamic_kib",
        "llm_calls",
    },
    "commands.active_none": set(),
    "commands.active_count": {"count"},
    "commands.active_request": {
        "state",
        "request_id",
        "started_at",
        "age_seconds",
        "operation",
    },
    "commands.status": {
        "continuity",
        "answer_contract",
        "completion_tokens",
        "active_requests",
        "observed",
        "prompt_tokens",
        "updated_at",
        "llm_calls",
        "prompt_volume",
        "last_model",
        "created_at",
        "last_total",
        "session_id",
        "cache_class",
        "turn_count",
        "last_completion",
        "uncached_tokens",
        "failed",
        "cache_ratio",
        "last_cached",
        "cached_tokens",
        "last_ratio",
        "total_tokens",
        "last_prompt",
        "state",
    },
    "commands.continuity": {"archive_status", "segment_no", "revision", "archived_seq", "queued_seq", "covered_seq", "window_start", "pending_seconds", "retrieved", "excerpt_pages"},
    "elapsed.seconds": {"seconds"},
    "elapsed.minutes": {"minutes", "seconds"},
    "elapsed.hours": {"minutes", "hours", "seconds"},
    "monitoring.title_without_age": {"state", "host"},
    "record.title": {"identity", "state", "age"},
    "record.state_prefix": {"state"},
    "record.age_suffix": {"age"},
    "record.field": {"value", "label"},
    "record.details": {"value"},
    "record.named_identity": {"value", "label"},
    "record.literal": {"value", "fence"},
    "tables.ok_summary": {"count", "label"},
    "tables.group_header": {"host"},
    "record.literal_title": {"identity", "state", "age"},
    "paging.table_caption": {"of_label", "rows_label", "first", "last", "total"},
    "tables.context_field": {"label", "value"},
    "tables.column_prefix": {"label", "value", "prefix_label"},
    "tables.omitted_columns": {"label", "columns"},
    "paging.large_notice": {"found_label", "total", "noun", "question"},
}
_LABEL_KEYS = {
    "organization.choose",
    "organization.selected",
    "organization.group",
    "organization.denied",
    "paging.common_prefix",
    "paging.empty_columns",
    "paging.found",
    "paging.large_question",
    "paging.first",
    "paging.large_all",
    "monitoring.actionable",
    "paging.blocks",
    "paging.remaining",
    "paging.question",
    "paging.full_text",
    "monitoring.details",
    "paging.shown",
    "paging.rows",
    "answers.incomplete",
    "answers.not_reported",
    "paging.panels",
    "monitoring.hosts",
    "paging.of",
    "answers.unknown_note",
    "paging.total",
    "paging.next",
    "paging.expired",
    "paging.all",
    "paging.table_rows",
    "monitoring.services",
    "tables.ok_label",
    "monitoring.host",
    "monitoring.service",
    "monitoring.age",
    "monitoring.unchecked",
}

