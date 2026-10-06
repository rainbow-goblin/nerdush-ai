"""Load message appearance from YAML, independently of evidence and delivery logic."""

from __future__ import annotations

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


class MessageFormats(BaseModel):
    """Validated templates and five-language labels; no executable template language."""

    model_config = ConfigDict(extra="forbid")
    languages: list[str]
    unknown_value: str = Field(min_length=1)
    templates: dict[str, str]
    labels: dict[str, dict[str, str]]
    monitoring: MonitoringFormat
    table: dict[str, str]

    @model_validator(mode="after")
    def validate_catalog(self):
        """Check the interface once; attribute/index access in placeholders is forbidden."""
        languages = {"en", "ru", "he", "es", "pt"}
        if set(self.languages) != languages:
            raise ValueError("Telegram formats require all five supported languages")
        for key, required in _TEMPLATE_FIELDS.items():
            template = self.templates.get(key)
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
            if fields != required:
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
        return self

    def render(self, key: str, **values: object) -> str:
        """Substitute calculated values; callers own escaping appropriate to their channel."""
        return self.templates[key].format(**values)

    def label(self, key: str, language: str) -> str:
        """Use English for unsupported delivery languages, without a model call."""
        return self.labels[key].get(language, self.labels[key]["en"])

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
        Path(__file__).resolve().parents[1] / "presentation" / "telegram.yml"
    )


def default_message_formats() -> MessageFormats:
    """Give each settings object an independent copy of the YAML-backed policy."""
    return _bundled_formats().model_copy(deep=True)


# Renderer interface, not appearance defaults. Actual text and markup live in YAML.
_TEMPLATE_FIELDS = {
    "monitoring.title": {"age", "host", "state"},
    "monitoring.detail_line": {"text"},
    "monitoring.service_details": {"output", "service"},
    "monitoring.counts": {"services", "hosts", "hosts_label", "services_label"},
    "age.days": {"hours", "days"},
    "age.hours": {"hours", "minutes"},
    "age.minutes": {"minutes"},
    "paging.caption": {"of_label", "total", "last", "rows_label", "first"},
    "paging.panel_suffix": {"panel", "panels_label", "panels"},
    "paging.grid": {"caption", "rows", "header"},
    "paging.full_text": {"label", "column", "row"},
    "paging.clip_suffix": {"count"},
    "paging.notice": {
        "shown_label",
        "question",
        "shown",
        "remaining",
        "total",
        "noun",
        "total_label",
        "remaining_label",
    },
    "paging.next_button": {"label", "count"},
    "answers.field": {"label", "value"},
    "answers.inline_field": {"label", "value"},
    "answers.row_number": {"number"},
    "answers.table_row": {"cells"},
    "answers.list_item": {"text"},
    "answers.step": {"number", "text"},
    "answers.code": {"language", "fence", "text"},
    "answers.empty_rows": set(),
    "answers.hidden_rows": {"count"},
    "answers.issues": {"text"},
    "commands.hello": {"version", "commands", "redis_status"},
    "commands.redis_ok": set(),
    "commands.redis_error": {"error"},
    "commands.new": {"session_id"},
    "commands.end": {"session_id"},
    "commands.no_active": set(),
    "commands.status_inactive": set(),
    "commands.timestamp": {"age", "timestamp"},
    "commands.cache_unmeasured": set(),
    "commands.cache": {"hits", "ratio", "requests"},
    "commands.prompt_unmeasured": set(),
    "commands.prompt_volume": {
        "last_dynamic_kib",
        "measured_calls",
        "llm_calls",
        "stable_kib",
        "dynamic_kib",
        "last_stable_kib",
    },
    "commands.active_none": set(),
    "commands.active_count": {"count"},
    "commands.active_request": {
        "started_at",
        "request_id",
        "state",
        "operation",
        "age_seconds",
    },
    "commands.status": {
        "observed",
        "last_cached",
        "cache_class",
        "prompt_tokens",
        "uncached_tokens",
        "turn_count",
        "last_completion",
        "cache_ratio",
        "active_requests",
        "updated_at",
        "last_model",
        "last_total",
        "state",
        "total_tokens",
        "last_prompt",
        "cached_tokens",
        "last_ratio",
        "llm_calls",
        "completion_tokens",
        "failed",
        "understanding_cache",
        "prompt_volume",
        "session_id",
        "created_at",
    },
    "elapsed.seconds": {"seconds"},
    "elapsed.minutes": {"seconds", "minutes"},
    "elapsed.hours": {"seconds", "hours", "minutes"},
}
_LABEL_KEYS = {
    "monitoring.host",
    "monitoring.details",
    "paging.rows",
    "paging.remaining",
    "paging.panels",
    "paging.next",
    "monitoring.age",
    "monitoring.services",
    "answers.not_reported",
    "answers.incomplete",
    "paging.full_text",
    "answers.unknown_note",
    "paging.expired",
    "paging.shown",
    "paging.all",
    "paging.blocks",
    "paging.of",
    "monitoring.actionable",
    "monitoring.hosts",
    "monitoring.unchecked",
    "paging.question",
    "paging.total",
    "paging.table_rows",
}
