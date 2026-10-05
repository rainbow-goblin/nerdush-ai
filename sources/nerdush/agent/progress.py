from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal, TypeAlias
from uuid import uuid4

from langgraph.config import get_stream_writer

ProgressPhase: TypeAlias = Literal[
    "queued",
    "loading_context",
    "routing",
    "resolving_target",
    "collecting_evidence",
    "delegating",
    "generating_response",
    "validating",
    "persisting",
    "completed",
    "model_call",
    "model_fallback",
    "retry_wait",
    "sql_prepare",
    "sql_execute",
    "sql_result",
    "live_cache",
    "live_refresh",
    "live_publish",
    "source_read",
    "answer_check",
    "delivering",
]
ProgressStatus: TypeAlias = Literal["started", "completed", "failed"]

PROGRESS_SCHEMA = "nerdush.progress.v2"
_PHASES = {
    "queued",
    "loading_context",
    "routing",
    "resolving_target",
    "collecting_evidence",
    "delegating",
    "generating_response",
    "validating",
    "persisting",
    "completed",
}
_STATUSES = {"started", "completed", "failed"}
_PHASES.update({"model_call", "model_fallback", "retry_wait", "sql_prepare",
                "sql_execute", "sql_result", "live_cache", "live_refresh", "live_publish",
                "source_read", "answer_check", "delivering"})

_NODE_PHASES: dict[str, ProgressPhase] = {
    "load_context": "loading_context",
    "detect_language": "loading_context",
    "route_request": "routing",
    "route_llm": "routing",
    "present_answer": "generating_response",
    "understand_request": "routing",
    "resolve_target": "resolving_target",
    "collect_evidence": "collecting_evidence",
    "plan_context": "collecting_evidence",
    "delegate": "delegating",
    "report_provenance": "loading_context",
    "plan_response": "generating_response",
    "prepare_prompt": "generating_response",
    "respond": "generating_response",
    "clarify_request": "generating_response",
    "execute_action": "generating_response",
    "sanitize_output": "generating_response",
    "persist": "persisting",
}


@dataclass(frozen=True, slots=True)
class ProgressEvent:
    """Bounded, content-free progress signal safe for adapter consumption."""

    request_id: str
    phase: ProgressPhase
    status: ProgressStatus
    emitted_at: float
    node: str = ""
    detail: str = ""
    current: int = 0
    total: int = 0
    operation_id: str = ""
    elapsed_seconds: float = 0.0
    metadata: dict[str, str | int | float | bool] = field(default_factory=dict)

    # Create the requested value.
    @classmethod
    def create(
        cls,
        *,
        request_id: str,
        phase: ProgressPhase,
        status: ProgressStatus = "started",
        node: str = "",
        detail: str = "",
        current: int = 0,
        total: int = 0,
        operation_id: str = "",
        elapsed_seconds: float = 0.0,
        metadata: Mapping | None = None,
        emitted_at: float | None = None,
    ) -> ProgressEvent:
        bounded_current = max(0, min(int(current), 10_000))
        bounded_total = max(0, min(int(total), 10_000))
        if bounded_total and bounded_current > bounded_total:
            bounded_current = bounded_total
        return cls(
            request_id=str(request_id)[:128],
            phase=phase,
            status=status,
            emitted_at=time.time() if emitted_at is None else emitted_at,
            node=str(node)[:64],
            detail=str(detail)[:128],
            current=bounded_current,
            total=bounded_total,
            operation_id=str(operation_id)[:64],
            elapsed_seconds=max(0.0, float(elapsed_seconds)),
            metadata={str(k)[:64]: (v[:128] if isinstance(v, str) else v)
                      for k, v in (metadata or {}).items()
                      if isinstance(v, (str, int, float, bool))},
        )

    # Produce as dict for the agent's evidence workflow.
    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": PROGRESS_SCHEMA,
            "request_id": self.request_id,
            "phase": self.phase,
            "status": self.status,
            "emitted_at": self.emitted_at,
            "node": self.node,
            "detail": self.detail,
            "current": self.current,
            "total": self.total,
            "operation_id": self.operation_id,
            "elapsed_seconds": self.elapsed_seconds,
            "metadata": self.metadata,
        }

    # Produce from payload for the agent's evidence workflow.
    @classmethod
    def from_payload(cls, payload: object) -> ProgressEvent | None:
        if not isinstance(payload, Mapping):
            return None
        if payload.get("schema") != PROGRESS_SCHEMA:
            return None
        phase = str(payload.get("phase", ""))
        status = str(payload.get("status", ""))
        if phase not in _PHASES or status not in _STATUSES:
            return None
        try:
            emitted_at = float(payload.get("emitted_at", 0.0))
            current = int(payload.get("current", 0))
            total = int(payload.get("total", 0))
            elapsed = float(payload.get("elapsed_seconds", 0))
        except (TypeError, ValueError):
            return None
        if (
            not math.isfinite(emitted_at)
            or emitted_at <= 0
            or current < 0
            or total < 0
            or current > 10_000
            or total > 10_000
            or (total and current > total)
            or not math.isfinite(elapsed)
            or elapsed < 0
        ):
            return None
        metadata = payload.get("metadata", {})
        if not isinstance(metadata, Mapping):
            return None
        return cls.create(
            request_id=str(payload.get("request_id", ""))[:128],
            phase=phase,  # type: ignore[arg-type]
            status=status,  # type: ignore[arg-type]
            emitted_at=emitted_at,
            node=str(payload.get("node", ""))[:64],
            detail=str(payload.get("detail", ""))[:128],
            current=current,
            total=total,
            operation_id=str(payload.get("operation_id", "")),
            elapsed_seconds=elapsed,
            metadata=metadata,
        )


ProgressCallback: TypeAlias = Callable[[ProgressEvent], None]
_CURRENT_PROGRESS_CALLBACK: ContextVar[ProgressCallback | None] = ContextVar(
    "nerdush_progress_callback",
    default=None,
)
_PROGRESS_REQUEST_ID: ContextVar[str] = ContextVar("nerdush_progress_request_id", default="")


@contextmanager
def progress_operation(phase: ProgressPhase, *, node: str = "",
                       request_id: str = "", **metadata) -> Iterator[dict]:
    """Observe one real operation; callers may add measured completion metadata.

    The same id joins start/end across parallel tools and worker threads. Only
    structured runtime metadata belongs here, never prompts, SQL or credentials.
    """
    from nerdush.observability import current_request_id

    request_id = request_id or current_request_id() or _PROGRESS_REQUEST_ID.get()
    token = _PROGRESS_REQUEST_ID.set(request_id)
    operation_id = uuid4().hex
    started = time.perf_counter()
    if request_id:
        emit_graph_progress(ProgressEvent.create(request_id=request_id, phase=phase,
                            node=node, operation_id=operation_id, metadata=metadata))
    status = "completed"
    try:
        yield metadata
    except BaseException as exc:
        status = "failed"
        metadata["error"] = type(exc).__name__
        raise
    finally:
        _PROGRESS_REQUEST_ID.reset(token)
        if request_id:
            emit_graph_progress(ProgressEvent.create(
                request_id=request_id, phase=phase, node=node,
                status="failed" if metadata.get("error") else status,
                operation_id=operation_id, elapsed_seconds=time.perf_counter() - started,
                metadata=metadata))


@contextmanager
def progress_callback_scope(callback: ProgressCallback | None) -> Iterator[None]:
    """Bridge progress across nested graphs invoked without subgraph streaming."""

    token = _CURRENT_PROGRESS_CALLBACK.set(callback)
    try:
        yield
    finally:
        _CURRENT_PROGRESS_CALLBACK.reset(token)


# Produce progress phase for node for the agent's evidence workflow.
def progress_phase_for_node(name: str) -> ProgressPhase | None:
    return _NODE_PHASES.get(name)


def emit_graph_progress(event: ProgressEvent) -> None:
    """Publish through LangGraph custom streaming without affecting execution."""

    callback = _CURRENT_PROGRESS_CALLBACK.get()
    if callback is not None:
        try:
            callback(event)
        except Exception:  # noqa: BLE001 - progress is strictly advisory
            return
        return
    try:
        writer = get_stream_writer()
        writer(event.as_dict())
    except (KeyError, RuntimeError):
        # Direct node calls in tests and non-streaming graph invocations have no
        # active custom writer. Progress is advisory and must never fail work.
        return


def split_stream_part(part: Any) -> tuple[str, object]:
    """Accept LangGraph v1 tuple and v2 StreamPart formats."""

    if isinstance(part, tuple) and len(part) == 2:
        return str(part[0]), part[1]
    if isinstance(part, Mapping):
        return str(part.get("type", "")), part.get("data")
    return "", None
