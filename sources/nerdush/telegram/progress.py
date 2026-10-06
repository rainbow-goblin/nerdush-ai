"""Render measured execution events using the operator's multilingual YAML catalog."""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, replace

from nerdush.agent.progress import ProgressEvent
from nerdush.config import TelegramActivitySettings


@dataclass
class ProgressRow:
    """One operation, retained independently from the transport update queue."""

    event: ProgressEvent
    started_at: float


class ProgressTimeline:
    """Track bounded operation timings and display only the current status line.

    The same Telegram draft changes with each stage, tool call and retry. Internal
    rows preserve start times across coalesced updates, never a visible checklist.
    Only metadata keys declared in YAML can appear in the user-facing view.
    """

    def __init__(
        self, settings: TelegramActivitySettings, language: str = "en"
    ) -> None:
        self.settings = settings
        self.catalog = settings.progress_catalog
        self.language = language.split("-")[0]
        self.started_at = time.monotonic()
        self.rows: OrderedDict[str, ProgressRow] = OrderedDict()
        self.omitted = 0
        self.finished = False
        self.current_row: ProgressRow | None = None

    def text(self, translations: dict | str) -> str:
        """Select a localized catalog value without consulting an LLM."""
        if isinstance(translations, str):
            return translations
        return translations.get(self.language, translations.get("en", ""))

    def publish(self, event: ProgressEvent) -> None:
        """Merge an operation start/end before any rate-limited transport edit."""
        language = event.metadata.get("language")
        if language in self.catalog.get("languages", []):
            self.language = str(language)
        key = event.operation_id or f"{event.phase}:{event.node}"
        if event.phase == "completed":
            self.finished = True
            # A request abort closes pending operations, not successful stages.
            for row in self.rows.values():
                if row.event.status == "started":
                    row.event = replace(
                        row.event,
                        status=event.status,
                        elapsed_seconds=time.monotonic() - row.started_at,
                    )
        elif event.phase != "queued":
            self.finished = False
            queued = self.rows.get("queued:")
            if queued and queued.event.status == "started":
                queued.event = replace(
                    queued.event,
                    status="completed",
                    elapsed_seconds=time.monotonic() - queued.started_at,
                )
        existing = self.rows.get(key)
        if existing:
            existing.event = event
        else:
            self.rows[key] = ProgressRow(
                event, time.monotonic() - event.elapsed_seconds
            )
        self.current_row = self.rows[key]
        while len(self.rows) > self.settings.progress_history_rows:
            # Active operations remain visible even during many short child calls.
            removable = next(
                (k for k, r in self.rows.items() if r.event.status != "started"), None
            )
            if removable is None:
                break
            del self.rows[removable]
            self.omitted += 1

    def _value(self, value: object) -> str:
        """Render scalar runtime values; raw content and multiline values stay out."""
        if isinstance(value, bool):
            return self.text(self.catalog.get("yes" if value else "no", {}))
        if isinstance(value, float):
            return (
                self.catalog.get("templates", {})
                .get("float", "{value:.2f}")
                .format(value=value)
            )
        return " ".join(str(value).split())[:128]

    def _row(self, row: ProgressRow, now: float) -> str:
        """Render an operation icon, status, safe details and measured duration."""
        event = row.event
        stages = self.catalog.get("stages", {})
        stage = stages.get(event.node, stages.get(event.phase, {}))
        label = self.text(stage.get("label", {})) or event.node or event.phase
        status = self.catalog.get("statuses", {}).get(event.status, "")
        if event.phase == "model_call" and event.metadata.get("attempt", 1) > 1:
            icon = self.catalog.get("retry_icon", "")
        else:
            icon = stage.get("icon", "")
        elapsed = (
            event.elapsed_seconds if event.status != "started" else now - row.started_at
        )
        metadata = dict(event.metadata)
        if (
            event.phase == "retry_wait"
            and event.status == "started"
            and "delay_seconds" in metadata
        ):
            metadata["remaining_seconds"] = max(
                0.0, float(metadata["delay_seconds"]) - elapsed
            )
        details = []
        for key, translations in self.catalog.get("fields", {}).items():
            if key in metadata:
                value = metadata[key]
                if key == "reason":
                    value = (
                        self.text(self.catalog.get("reasons", {}).get(str(value), {}))
                        or value
                    )
                details.append(self.text(translations).format(value=self._value(value)))
        if event.current:
            key = "counter" if event.total else "position"
            fallback = "{current}/{total}" if event.total else "#{current}"
            details.append(
                self.catalog.get("templates", {})
                .get(key, fallback)
                .format(current=event.current, total=event.total)
            )
        details.append(
            self.text(self.catalog.get("duration", {})).format(seconds=elapsed)
        )
        template = self.catalog.get("templates", {}).get(
            "row", "{status} {icon} {label} · {details}"
        )
        return template.format(
            status=status,
            icon=icon,
            label=label,
            details=self.catalog.get("details_separator", " · ").join(details),
        )

    def render(self) -> str:
        """Replace the previous stage with one line, without history or a footer."""
        if self.current_row is None:
            return ""
        text = self._row(self.current_row, time.monotonic())
        return text.strip()[: self.settings.progress_max_chars]
