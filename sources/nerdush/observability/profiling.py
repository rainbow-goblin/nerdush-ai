from __future__ import annotations

import importlib
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from nerdush.message_formats import MessageFormats, default_message_formats


ClockType = Literal["wall", "cpu"]


@dataclass(frozen=True, slots=True)
class ProfileStatus:
    enabled: bool
    active: bool
    clock_type: ClockType | None
    started_at: datetime | None
    elapsed_seconds: float
    last_pstat_path: Path | None = None
    last_text_path: Path | None = None


@dataclass(frozen=True, slots=True)
class ProfileReport:
    clock_type: ClockType
    started_at: datetime
    stopped_at: datetime
    duration_seconds: float
    function_count: int
    pstat_path: Path
    text_path: Path
    rows: tuple[str, ...]
    app_rows: tuple[str, ...]


class ProfilerService:
    """Process-wide on-demand Yappi profiling.

    Yappi itself maintains process-global profiler state. This service serializes
    lifecycle operations so concurrent Telegram commands cannot start/stop it in
    conflicting states.
    """

    # Initialize ProfilerService from the supplied settings and collaborators.
    def __init__(
        self,
        *,
        enabled: bool = True,
        output_dir: str | Path = "/opt/nerdush/profiles",
        default_clock: ClockType = "wall",
        default_top: int = 30,
        backend: Any | None = None,
        formats: MessageFormats | None = None,
    ) -> None:
        self.formats = formats or default_message_formats()
        self.enabled = enabled
        self.output_dir = Path(output_dir)
        self.default_clock = default_clock
        self.default_top = default_top
        self._backend = backend
        self._lock = threading.RLock()
        self._active = False
        self._clock_type: ClockType | None = None
        self._started_at: datetime | None = None
        self._started_monotonic: float | None = None
        self._last_report: ProfileReport | None = None

    # Produce yappi for request diagnostics.
    def _yappi(self) -> Any:
        if self._backend is None:
            try:
                self._backend = importlib.import_module("yappi")
            except ModuleNotFoundError as exc:
                raise RuntimeError(
                    "Yappi is not installed; install the configured runtime requirements"
                ) from exc
        return self._backend

    # Start the requested value.
    def start(self, clock_type: ClockType | None = None) -> ProfileStatus:
        with self._lock:
            if not self.enabled:
                raise RuntimeError("Profiling is disabled by configuration")
            if self._active:
                return self.status()

            selected = clock_type or self.default_clock
            if selected not in {"wall", "cpu"}:
                raise ValueError("clock_type must be 'wall' or 'cpu'")

            yappi = self._yappi()
            yappi.clear_stats()
            yappi.set_clock_type(selected)
            yappi.start()
            self._active = True
            self._clock_type = selected
            self._started_at = datetime.now(timezone.utc)
            self._started_monotonic = time.monotonic()
            return self.status()

    # Stop the requested value.
    def stop(self) -> ProfileReport | None:
        with self._lock:
            if not self._active:
                return None

            yappi = self._yappi()
            yappi.stop()
            stopped_at = datetime.now(timezone.utc)
            started_at = self._started_at or stopped_at
            started_monotonic = self._started_monotonic
            duration = (
                max(0.0, time.monotonic() - started_monotonic)
                if started_monotonic is not None
                else 0.0
            )
            clock_type = self._clock_type or self.default_clock
            stats = yappi.get_func_stats()
            stats.sort("ttot", "desc")

            self.output_dir.mkdir(parents=True, exist_ok=True)
            stamp = stopped_at.strftime("%Y%m%dT%H%M%S%fZ")
            base = self.output_dir / f"profile-{stamp}-{clock_type}"
            pstat_path = base.with_suffix(".pstat")
            text_path = base.with_suffix(".txt")
            stats.save(str(pstat_path), type="pstat")

            rows = tuple(
                self._format_rows(stats, limit=None, scope="all", formats=self.formats)
            )
            app_rows = tuple(
                self._format_rows(stats, limit=None, scope="app", formats=self.formats)
            )
            text_path.write_text(
                self._render_text_report(
                    clock_type=clock_type,
                    started_at=started_at,
                    stopped_at=stopped_at,
                    duration_seconds=duration,
                    rows=rows,
                    formats=self.formats,
                ),
                encoding="utf-8",
            )

            report = ProfileReport(
                clock_type=clock_type,
                started_at=started_at,
                stopped_at=stopped_at,
                duration_seconds=duration,
                function_count=len(stats),
                pstat_path=pstat_path,
                text_path=text_path,
                rows=rows,
                app_rows=app_rows,
            )
            self._last_report = report
            self._active = False
            self._clock_type = None
            self._started_at = None
            self._started_monotonic = None
            yappi.clear_stats()
            return report

    # Produce status for request diagnostics.
    def status(self) -> ProfileStatus:
        with self._lock:
            elapsed = 0.0
            if self._active and self._started_monotonic is not None:
                elapsed = max(0.0, time.monotonic() - self._started_monotonic)
            return ProfileStatus(
                enabled=self.enabled,
                active=self._active,
                clock_type=self._clock_type,
                started_at=self._started_at,
                elapsed_seconds=elapsed,
                last_pstat_path=(
                    self._last_report.pstat_path if self._last_report else None
                ),
                last_text_path=(
                    self._last_report.text_path if self._last_report else None
                ),
            )

    # Produce top for request diagnostics.
    def top(
        self,
        limit: int | None = None,
        *,
        scope: str = "app",
    ) -> tuple[str, ...]:
        with self._lock:
            selected = self.default_top if limit is None else limit
            if selected < 1:
                raise ValueError("limit must be greater than zero")
            if scope not in {"app", "all"}:
                raise ValueError("scope must be 'app' or 'all'")

            if self._active:
                stats = self._yappi().get_func_stats()
                stats.sort("ttot", "desc")
                return tuple(
                    self._format_rows(
                        stats, limit=selected, scope=scope, formats=self.formats
                    )
                )

            if self._last_report is None:
                return ()
            if scope == "all":
                return self._last_report.rows[:selected]
            return self._last_report.app_rows[:selected]

    # Format rows for display.
    @staticmethod
    def _format_rows(
        stats: Any,
        limit: int | None,
        scope: str = "all",
        formats: MessageFormats | None = None,
    ) -> list[str]:
        formats = formats or default_message_formats()
        rows: list[str] = []
        iterable = stats
        for stat in iterable:
            module = str(getattr(stat, "module", "") or "")
            if scope == "app" and not ProfilerService._module_is_application(module):
                continue
            index = len(rows) + 1
            name = str(getattr(stat, "name", "") or "<unknown>")
            lineno = getattr(stat, "lineno", 0) or 0
            location = (
                formats.render(
                    "commands.profiling.location", module=module, line=lineno, name=name
                )
                if module
                else name
            )
            rows.append(
                formats.render(
                    "commands.profiling.row",
                    index=index,
                    calls=getattr(stat, "ncall", 0),
                    total=float(getattr(stat, "ttot", 0.0)),
                    own=float(getattr(stat, "tsub", 0.0)),
                    average=float(getattr(stat, "tavg", 0.0)),
                    location=location,
                )
            )
            if limit is not None and len(rows) >= limit:
                break
        return rows

    # Check module is application for request diagnostics.
    @staticmethod
    def _module_is_application(module: str) -> bool:
        normalized = module.replace("\\", "/")
        return (
            normalized.startswith("nerdush/")
            or "/sources/nerdush/" in normalized
            or normalized.endswith("/sources/nerdush")
        )

    # Check row is application for request diagnostics.
    @staticmethod
    def _row_is_application(row: str) -> bool:
        normalized = row.replace("\\", "/")
        return " nerdush/" in normalized or "/sources/nerdush/" in normalized

    # Render text report for the response surface.
    @staticmethod
    def _render_text_report(
        *,
        clock_type: ClockType,
        started_at: datetime,
        stopped_at: datetime,
        duration_seconds: float,
        rows: tuple[str, ...],
        formats: MessageFormats | None = None,
    ) -> str:
        formats = formats or default_message_formats()
        return formats.render(
            "commands.profiling.report",
            clock=clock_type,
            started=started_at.isoformat(),
            stopped=stopped_at.isoformat(),
            duration=duration_seconds,
            count=len(rows),
            text=formats.join("line", rows),
        )
