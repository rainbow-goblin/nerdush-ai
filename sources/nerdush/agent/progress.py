from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, TypeAlias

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
]
ProgressStatus: TypeAlias = Literal["started", "completed", "failed"]

PROGRESS_SCHEMA = "nerdush.progress.v1"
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

_NODE_PHASES: dict[str, ProgressPhase] = {
    "load_context": "loading_context",
    "route_request": "routing",
    "resolve_target": "resolving_target",
    "collect_evidence": "collecting_evidence",
    "prefetch": "collecting_evidence",
    "delegate": "delegating",
    "report_provenance": "loading_context",
    "plan_response": "generating_response",
    "prepare_prompt": "generating_response",
    "respond": "generating_response",
    "validate_result": "validating",
    "repair_final": "validating",
    "fail_closed": "validating",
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

    @classmethod
    def create(
        cls,
        *,
        request_id: str,
        phase: ProgressPhase,
        status: ProgressStatus = "started",
        node: str = "",
        detail: str = "",
    ) -> "ProgressEvent":
        return cls(
            request_id=str(request_id)[:128],
            phase=phase,
            status=status,
            emitted_at=time.time(),
            node=str(node)[:64],
            detail=str(detail)[:128],
        )

    def as_dict(self) -> dict[str, str | float]:
        return {
            "schema": PROGRESS_SCHEMA,
            "request_id": self.request_id,
            "phase": self.phase,
            "status": self.status,
            "emitted_at": self.emitted_at,
            "node": self.node,
            "detail": self.detail,
        }

    @classmethod
    def from_payload(cls, payload: object) -> "ProgressEvent | None":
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
        except (TypeError, ValueError):
            return None
        if not math.isfinite(emitted_at) or emitted_at <= 0:
            return None
        return cls(
            request_id=str(payload.get("request_id", ""))[:128],
            phase=phase,  # type: ignore[arg-type]
            status=status,  # type: ignore[arg-type]
            emitted_at=emitted_at,
            node=str(payload.get("node", ""))[:64],
            detail=str(payload.get("detail", ""))[:128],
        )


ProgressCallback: TypeAlias = Callable[[ProgressEvent], None]


def progress_phase_for_node(name: str) -> ProgressPhase | None:
    return _NODE_PHASES.get(name)


def emit_graph_progress(event: ProgressEvent) -> None:
    """Publish through LangGraph custom streaming without affecting execution."""

    try:
        writer = get_stream_writer()
        writer(event.as_dict())
    except RuntimeError:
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
