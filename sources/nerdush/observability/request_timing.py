from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field


@dataclass(slots=True)
class RequestTiming:
    request_id: str
    thread_id: str
    started_monotonic: float
    phases: dict[str, float] = field(default_factory=dict)
    total_seconds: float | None = None
    success: bool | None = None

    # Add the requested value.
    def add(self, phase: str, seconds: float) -> None:
        self.phases[phase] = self.phases.get(phase, 0.0) + max(0.0, seconds)


class RequestTimingRegistry:
    """Small in-process registry for recent per-request latency breakdowns."""

    # Initialize RequestTimingRegistry from the supplied settings and collaborators.
    def __init__(self, max_completed: int = 100) -> None:
        self._lock = threading.RLock()
        self._active: dict[str, RequestTiming] = {}
        self._completed: deque[RequestTiming] = deque(maxlen=max_completed)

    # Start the requested value.
    def start(self, request_id: str, thread_id: str) -> None:
        with self._lock:
            self._active[request_id] = RequestTiming(
                request_id=request_id,
                thread_id=thread_id,
                started_monotonic=time.perf_counter(),
            )

    # Add the requested value.
    def add(self, request_id: str, phase: str, seconds: float) -> None:
        with self._lock:
            item = self._active.get(request_id)
            if item is not None:
                item.add(phase, seconds)

    # Finish the requested value.
    def finish(self, request_id: str, *, success: bool) -> RequestTiming | None:
        with self._lock:
            item = self._active.pop(request_id, None)
            if item is None:
                return None
            item.total_seconds = max(0.0, time.perf_counter() - item.started_monotonic)
            item.success = success
            self._completed.append(item)
            return item

    # Produce recent for request diagnostics.
    def recent(self, limit: int = 10) -> tuple[RequestTiming, ...]:
        if limit < 1:
            raise ValueError("limit must be greater than zero")
        with self._lock:
            return tuple(list(self._completed)[-limit:][::-1])

    def thread_summary(self, thread_id: str) -> dict[str, object]:
        """Include failed requests which never reached turn persistence."""
        with self._lock:
            items = [item for item in self._completed if item.thread_id == thread_id]
            return {
                "observed": len(items),
                "failed": sum(item.success is False for item in items),
                "last_failed_request_id": next(
                    (item.request_id for item in reversed(items) if item.success is False),
                    "",
                ),
            }
