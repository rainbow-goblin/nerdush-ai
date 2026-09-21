"""Request-local, content-free lifecycle progress for user-facing adapters."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import time
from typing import Literal

ProgressStatus = Literal["started", "completed", "paused", "failed"]


@dataclass(frozen=True, slots=True)
class LifecycleProgress:
    request_key: str
    phase: str
    status: ProgressStatus
    emitted_at: float


ProgressCallback = Callable[[LifecycleProgress], None]
_CALLBACK: ContextVar[ProgressCallback | None] = ContextVar(
    "nerdush_lifecycle_progress", default=None)


@contextmanager
def progress_scope(callback: ProgressCallback) -> Iterator[None]:
    """Bind one advisory progress consumer to the current request context."""

    token = _CALLBACK.set(callback)
    try:
        yield
    finally:
        _CALLBACK.reset(token)


def emit_progress(request_key: str, phase: str, status: ProgressStatus) -> None:
    """Publish bounded metadata; progress failure must never fail the request."""

    callback = _CALLBACK.get()
    if callback is None:
        return
    try:
        callback(
            LifecycleProgress(
                request_key=request_key[:256],
                phase=phase[:64],
                status=status,
                emitted_at=time(),
            )
        )
    except Exception:  # Progress is advisory and cannot own request success.
        return
