from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TypeVar

from nerdush.observability import record_resilience_event

from .progress import progress_operation

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class FailureDisposition:
    code: str
    retryable: bool


class RequestDeadlineExceeded(TimeoutError):
    """The request no longer has a safe execution budget."""

    code = "request_deadline_exceeded"

    # Initialize RequestDeadlineExceeded from the supplied settings and collaborators.
    def __init__(self, operation: str) -> None:
        super().__init__(self.code)
        self.operation = str(operation)[:96]


class OperationDeadlineExceeded(RequestDeadlineExceeded):
    """A bounded operation exhausted its own or the request deadline."""


class RetryableToolFailure(RuntimeError):
    """A sanitized tool envelope represents an allow-listed transient failure."""


@dataclass(frozen=True, slots=True)
class RequestDeadline:
    expires_monotonic: float

    # Start the requested value.
    @classmethod
    def start(cls, timeout_seconds: float) -> RequestDeadline:
        return cls(time.monotonic() + max(0.001, float(timeout_seconds)))

    # Produce remaining seconds for the agent's evidence workflow.
    def remaining_seconds(self) -> float:
        return max(0.0, self.expires_monotonic - time.monotonic())

    # Produce child timeout for the agent's evidence workflow.
    def child_timeout(self, configured_seconds: float | None) -> float:
        remaining = self.remaining_seconds()
        if remaining <= 0:
            raise RequestDeadlineExceeded("request")
        if configured_seconds is None:
            return remaining
        return min(remaining, max(0.001, float(configured_seconds)))


_current_deadline: ContextVar[RequestDeadline | None] = ContextVar(
    "nerdush_request_deadline",
    default=None,
)


# Produce request deadline scope for the agent's evidence workflow.
@contextmanager
def request_deadline_scope(
    timeout_seconds: float | None,
) -> Iterator[RequestDeadline | None]:
    deadline = (
        RequestDeadline.start(timeout_seconds)
        if timeout_seconds is not None and timeout_seconds > 0
        else None
    )
    token = _current_deadline.set(deadline)
    try:
        yield deadline
    finally:
        _current_deadline.reset(token)


# Produce current request deadline for the agent's evidence workflow.
def current_request_deadline() -> RequestDeadline | None:
    return _current_deadline.get()


# Produce effective timeout for the agent's evidence workflow.
def effective_timeout(configured_seconds: float | None) -> float | None:
    deadline = current_request_deadline()
    if deadline is None:
        return configured_seconds
    return deadline.child_timeout(configured_seconds)


def classify_failure(exc: BaseException, *, component: str) -> FailureDisposition:
    """Classify only explicit transient failures as retryable."""

    if isinstance(exc, RequestDeadlineExceeded):
        return FailureDisposition("request_deadline_exceeded", False)
    if isinstance(exc, RetryableToolFailure):
        return FailureDisposition("transient_tool_failure", True)
    if isinstance(exc, asyncio.CancelledError):
        return FailureDisposition("cancelled", False)
    if isinstance(exc, (AssertionError, TypeError, ValueError)):
        return FailureDisposition("programming_or_policy_error", False)

    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        if status_code == 429:
            return FailureDisposition("rate_limited", True)
        if status_code in {408, 409, 425} or status_code >= 500:
            return FailureDisposition("transient_provider_or_transport", True)
        return FailureDisposition("non_retryable_http_error", False)

    name = type(exc).__name__.casefold()
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return FailureDisposition("transient_timeout_or_connection", True)
    if isinstance(exc, OSError) and component in {"provider", "tool", "redis", "node"}:
        return FailureDisposition("transient_transport", True)
    if any(
        marker in name
        for marker in (
            "ratelimit",
            "resourceexhausted",
            "serviceunavailable",
            "unavailable",
            "apiconnection",
            "apitimeout",
            "connectionerror",
            "timeouterror",
            "busyloading",
        )
    ):
        return FailureDisposition("transient_provider_or_transport", True)
    if isinstance(exc, RuntimeError) and component == "provider":
        message = str(exc).casefold()
        if any(
            marker in message
            for marker in (
                "rate limit",
                "timeout",
                "connection",
                "temporarily unavailable",
                "provider unavailable",
                "service unavailable",
            )
        ):
            return FailureDisposition("transient_provider_or_transport", True)
    if isinstance(exc, RuntimeError) and component in {"tool", "node"}:
        message = str(exc).casefold()
        if any(
            marker in message
            for marker in (
                "timed out",
                "connection refused",
                "connection reset",
                "connection closed",
                "connection setup",
                "temporarily unavailable",
            )
        ):
            return FailureDisposition("transient_transport", True)
    return FailureDisposition("non_retryable_error", False)


# Produce bounded sleep for the agent's evidence workflow.
async def _bounded_sleep(seconds: float, *, operation: str) -> None:
    timeout = effective_timeout(None)
    delay = max(0.0, float(seconds))
    if timeout is not None and delay >= timeout:
        raise RequestDeadlineExceeded(operation)
    await asyncio.sleep(delay)


def rate_limit_retry_delay(exc: BaseException) -> float | None:
    """Use a provider's numeric retry hint instead of retrying immediately."""

    if getattr(exc, "status_code", None) != 429 and "ratelimit" not in type(exc).__name__.casefold():
        return None
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {}) or {}
    for key, divisor in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        try:
            value = headers.get(key)
            if value is not None and float(value) >= 0:
                return float(value) / divisor + 0.05
        except (AttributeError, TypeError, ValueError):
            continue
    match = re.search(
        r"please try again in\s+(\d+(?:\.\d+)?)\s*(ms|s|seconds?)\b",
        str(exc),
        flags=re.IGNORECASE,
    )
    if match:
        return float(match.group(1)) / (1000.0 if match.group(2).lower() == "ms" else 1.0) + 0.05
    return None


async def retry_async(
    operation: Callable[[], Awaitable[T]],
    *,
    operation_name: str,
    component: str,
    max_attempts: int,
    initial_delay_seconds: float,
    max_delay_seconds: float,
    timeout_seconds: float | None = None,
    completion_check: Callable[[], bool] | None = None,
    retry_predicate: Callable[[BaseException], bool] | None = None,
    rate_limit_max_delay_seconds: float | None = None,
    jitter: bool = True,
) -> T:
    """Run one explicitly allow-listed idempotent operation with bounded retry."""

    attempts = max(1, int(max_attempts))
    safe_name = str(operation_name)[:96]
    for attempt in range(1, attempts + 1):
        try:
            timeout = effective_timeout(timeout_seconds)
            if timeout is None:
                return await operation()
            try:
                async with asyncio.timeout(timeout):
                    return await operation()
            except TimeoutError as exc:
                deadline = current_request_deadline()
                if deadline is not None and deadline.remaining_seconds() <= 0:
                    raise RequestDeadlineExceeded(safe_name) from exc
                raise
        except asyncio.CancelledError:
            raise
        except RequestDeadlineExceeded:
            record_resilience_event(
                kind="deadline",
                component=component,
                operation=safe_name,
                attempt=attempt,
                reason="request_deadline_exceeded",
            )
            raise
        except Exception as exc:
            disposition = classify_failure(exc, component=component)
            allowed = (
                retry_predicate(exc)
                if retry_predicate is not None
                else disposition.retryable
            )
            completed = bool(completion_check and completion_check())
            if completed:
                record_resilience_event(
                    kind="retry_suppressed",
                    component=component,
                    operation=safe_name,
                    attempt=attempt,
                    reason="completion_observed",
                )
            if (
                isinstance(exc, TimeoutError)
                and timeout_seconds is not None
                and (attempt >= attempts or not allowed or completed)
            ):
                record_resilience_event(
                    kind="deadline",
                    component=component,
                    operation=safe_name,
                    attempt=attempt,
                    reason="operation_deadline_exceeded",
                )
                raise OperationDeadlineExceeded(safe_name) from exc
            if attempt >= attempts or not allowed or completed:
                raise

            delay = min(
                max(0.0, float(max_delay_seconds)),
                max(0.0, float(initial_delay_seconds)) * (2 ** (attempt - 1)),
            )
            if jitter and delay:
                delay *= random.uniform(0.75, 1.25)
            if rate_limit_max_delay_seconds is not None:
                hint = rate_limit_retry_delay(exc)
                if hint is not None:
                    delay = max(delay, min(hint, max(0.0, rate_limit_max_delay_seconds)))
            record_resilience_event(
                kind="retry",
                component=component,
                operation=safe_name,
                attempt=attempt,
                reason=disposition.code,
                delay_ms=round(delay * 1000, 3),
            )
            logger.warning(
                "RESILIENCE_RETRY %s",
                json.dumps(
                    {
                        "operation": safe_name,
                        "component": component,
                        "attempt": attempt,
                        "reason": disposition.code,
                        "delay_ms": round(delay * 1000, 3),
                    },
                    sort_keys=True,
                ),
            )
            with progress_operation("retry_wait", operation=safe_name, attempt=attempt + 1,
                                    reason=disposition.code, delay_seconds=round(delay, 3)):
                await _bounded_sleep(delay, operation=safe_name)

    raise RuntimeError("retry loop exhausted without returning or raising")


@asynccontextmanager
async def bounded_acquire(
    primitive,
    *,
    operation_name: str,
    timeout_seconds: float | None,
):
    """Acquire a lock/semaphore without applying the timeout to its body."""

    safe_name = str(operation_name)[:96]
    timeout = effective_timeout(timeout_seconds)
    try:
        with progress_operation("queued", node="queue_wait", operation=safe_name):
            if timeout is None:
                await primitive.acquire()
            else:
                await asyncio.wait_for(primitive.acquire(), timeout=timeout)
    except TimeoutError as exc:
        record_resilience_event(
            kind="deadline",
            component="queue",
            operation=safe_name,
            attempt=1,
            reason="request_deadline_exceeded",
        )
        raise RequestDeadlineExceeded(safe_name) from exc
    try:
        yield
    finally:
        primitive.release()


def deadline_failure_answer(user_text: str) -> str:
    """Return a deterministic timeout result in the user's script."""

    text = str(user_text)
    if re.search(r"[\u0590-\u05ff]", text):
        return "הבקשה חרגה ממגבלת הזמן הבטוחה והופסקה: `request_deadline_exceeded`."
    if re.search(r"[\u0400-\u04ff]", text):
        return "Запрос превысил безопасный лимит времени и был остановлен: `request_deadline_exceeded`."
    lowered = text.casefold()
    if any(token in lowered for token in (" português", "portugues", " responda ")):
        return "A solicitação excedeu o limite de tempo seguro e foi interrompida: `request_deadline_exceeded`."
    if any(token in lowered for token in (" español", "espanol", " responde ")):
        return "La solicitud superó el límite de tiempo seguro y fue detenida: `request_deadline_exceeded`."
    return "The request exceeded its safe execution deadline and was stopped: `request_deadline_exceeded`."
