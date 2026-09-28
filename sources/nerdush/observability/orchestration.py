# Record route, evidence, and graph-node events for request diagnostics.

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from .request_timing import RequestTiming

logger = logging.getLogger("nerdush.orchestration")

BASELINE_SCHEMA_VERSION = 8
ORCHESTRATION_PROFILE = "sanitized_output_v1"


@dataclass(slots=True)
class OrchestrationTrace:
    """Bounded, content-free request trace used for migration comparisons."""

    request_id: str
    node_outcomes: list[dict[str, str]] = field(default_factory=list)
    model_attempts: list[dict[str, object]] = field(default_factory=list)
    model_call_sequence: int = 0
    tool_call_counts: Counter[str] = field(default_factory=Counter)
    tool_key_counts: Counter[str] = field(default_factory=Counter)
    tool_cache_hits: int = 0
    tool_reference_returns: int = 0
    evidence_tools: dict[str, str] = field(default_factory=dict)
    visible_evidence_ids: set[str] = field(default_factory=set)
    evidence_records: list[dict[str, object]] = field(default_factory=list)
    prefix_hash: str = ""
    prefix_message_count: int = 0
    route_decision: dict[str, object] = field(default_factory=dict)
    understanding: dict[str, object] = field(default_factory=dict)
    final_response: dict[str, object] = field(default_factory=dict)
    resilience_events: list[dict[str, object]] = field(default_factory=list)


_trace: ContextVar[OrchestrationTrace | None] = ContextVar(
    "nerdush_orchestration_trace", default=None
)


# Produce orchestration trace context for request diagnostics.
@contextmanager
def orchestration_trace_context(request_id: str) -> Iterator[OrchestrationTrace]:
    trace = OrchestrationTrace(request_id=request_id)
    token = _trace.set(trace)
    try:
        yield trace
    finally:
        _trace.reset(token)


# Produce current orchestration trace for request diagnostics.
def current_orchestration_trace() -> OrchestrationTrace | None:
    return _trace.get()


# Record node outcome.
def record_node_outcome(
    *,
    name: str,
    outcome: str,
    error_type: str = "",
) -> None:
    trace = _trace.get()
    if trace is None:
        return
    if len(trace.node_outcomes) >= 32:
        return
    trace.node_outcomes.append(
        {
            "name": name,
            "outcome": outcome,
            "error_type": error_type,
        }
    )


# Record model attempt.
def record_model_attempt(
    *,
    label: str,
    model: str,
    connection: str,
    outcome: str,
    error_type: str = "",
    model_call_index: int = 0,
    candidate_index: int = 0,
) -> None:
    trace = _trace.get()
    if trace is None:
        return
    trace.model_attempts.append(
        {
            "label": label,
            "model": model,
            "connection": connection,
            "outcome": outcome,
            "error_type": error_type,
            "model_call_index": max(0, int(model_call_index)),
            "candidate_index": max(0, int(candidate_index)),
        }
    )


def begin_model_call() -> int:
    """Allocate one request-local model-call index for all fallback attempts."""

    trace = _trace.get()
    if trace is None:
        return 0
    trace.model_call_sequence += 1
    return trace.model_call_sequence


# Record tool call.
def record_tool_call(
    *,
    name: str,
    key: str,
    cache_hit: bool,
    returned_reference: bool,
) -> None:
    trace = _trace.get()
    if trace is None:
        return
    trace.tool_call_counts[name] += 1
    trace.tool_key_counts[key] += 1
    trace.tool_cache_hits += int(cache_hit)
    trace.tool_reference_returns += int(returned_reference)


# Record evidence.
def record_evidence(*, evidence_id: str, tool: str, visible: bool) -> None:
    trace = _trace.get()
    if trace is None:
        return
    trace.evidence_tools[evidence_id] = tool
    if visible:
        trace.visible_evidence_ids.add(evidence_id)


def record_evidence_manifest(records: list[dict[str, object]]) -> None:
    """Record bounded provenance/freshness metadata without targets or payloads."""

    trace = _trace.get()
    if trace is None:
        return
    trace.evidence_records = [
        {
            key: record.get(key)
            for key in (
                "evidence_id",
                "evidence_ref",
                "source",
                "tool",
                "collected_at",
                "fresh_until",
                "status",
                "payload_hash",
                "origin",
                "visibility",
            )
        }
        for record in records[:64]
    ]


# Record prefix.
def record_prefix(*, prefix_hash: str, message_count: int) -> None:
    trace = _trace.get()
    if trace is None:
        return
    trace.prefix_hash = prefix_hash
    trace.prefix_message_count = max(0, int(message_count))


def record_route_decision(decision: dict[str, object]) -> None:
    """Record only the typed, content-free shadow-routing observation."""

    trace = _trace.get()
    if trace is not None:
        trace.route_decision = dict(decision)


def record_understanding_provenance(**fields: object) -> None:
    """Retain content-free classifier/cache provenance for the turn receipt."""

    trace = _trace.get()
    if trace is not None:
        trace.understanding = dict(fields)


# Record final response.
def record_final_response(**fields: object) -> None:
    trace = _trace.get()
    if trace is not None:
        trace.final_response = dict(fields)


def record_resilience_event(
    *,
    kind: str,
    component: str,
    operation: str,
    attempt: int = 0,
    reason: str = "",
    delay_ms: float = 0.0,
) -> None:
    """Record a bounded, content-free deadline/retry observation."""

    trace = _trace.get()
    if trace is None or len(trace.resilience_events) >= 64:
        return
    trace.resilience_events.append(
        {
            "kind": str(kind)[:32],
            "component": str(component)[:32],
            "operation": str(operation)[:96],
            "attempt": max(0, int(attempt)),
            "reason": str(reason)[:64],
            "delay_ms": max(0.0, float(delay_ms)),
        }
    )


# Assemble a structured trace of the route, collector calls, and response path.
# The baseline supports latency and coverage diagnosis without using log text as
# evidence.
def build_orchestration_baseline(
    *,
    trace: OrchestrationTrace,
    timing: RequestTiming | None,
    usage: dict[str, object],
    success: bool,
    failure_type: str = "",
) -> dict[str, object]:
    timings_ms = {
        phase: round(seconds * 1000, 3)
        for phase, seconds in sorted((timing.phases if timing else {}).items())
    }
    if timing is not None and timing.total_seconds is not None:
        timings_ms["request_total"] = round(timing.total_seconds * 1000, 3)

    attempts = [dict(item) for item in trace.model_attempts]
    repeated_tool_calls = sum(
        max(0, count - 1) for count in trace.tool_key_counts.values()
    )
    token_defaults: dict[str, object] = {
        "calls": 0,
        "prompt_tokens": 0,
        "cached_prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "last_model": "",
        "delegation_usage": {},
    }
    tokens = {
        key: usage.get(key, default)
        for key, default in token_defaults.items()
    }
    resilience_events = [dict(item) for item in trace.resilience_events]
    return {
        "schema_version": BASELINE_SCHEMA_VERSION,
        "orchestration_profile": ORCHESTRATION_PROFILE,
        "request_id": trace.request_id,
        "success": success,
        "failure_type": failure_type,
        "nodes": {
            "outcomes": [dict(item) for item in trace.node_outcomes],
            "completed_count": sum(
                item["outcome"] == "success" for item in trace.node_outcomes
            ),
            "failed_count": sum(
                item["outcome"] == "failed" for item in trace.node_outcomes
            ),
        },
        "models": {
            "attempts": attempts,
            "attempt_count": len(attempts),
            "model_call_count": len(
                {
                    int(item.get("model_call_index", 0))
                    for item in attempts
                    if int(item.get("model_call_index", 0)) > 0
                }
            )
            or (1 if attempts else 0),
            "fallback_count": sum(
                int(item.get("candidate_index", 0)) > 0 for item in attempts
            ),
        },
        "tools": {
            "total_calls": sum(trace.tool_call_counts.values()),
            "by_name": dict(sorted(trace.tool_call_counts.items())),
            "cache_hits": trace.tool_cache_hits,
            "reference_returns": trace.tool_reference_returns,
            "repeated_calls": repeated_tool_calls,
        },
        "evidence": {
            "ids": sorted(trace.evidence_tools),
            "visible_ids": sorted(trace.visible_evidence_ids),
            "tools": dict(sorted(trace.evidence_tools.items())),
            "records": [dict(item) for item in trace.evidence_records],
        },
        "tokens": tokens,
        "cache": {
            "prefix_hash": trace.prefix_hash,
            "prefix_message_count": trace.prefix_message_count,
            "cached_prompt_tokens": tokens["cached_prompt_tokens"],
        },
        "routing": dict(trace.route_decision),
        "timings_ms": timings_ms,
        "persistence": {
            "completed": "persist" in timings_ms,
            "latency_ms": timings_ms.get("persist"),
        },
        "resilience": {
            "events": resilience_events,
            "retry_count": sum(
                item.get("kind") == "retry" for item in resilience_events
            ),
            "deadline_count": sum(
                item.get("kind") == "deadline" for item in resilience_events
            ),
            "persistence_overrun_count": sum(
                item.get("kind") == "persistence_overrun"
                for item in resilience_events
            ),
        },
        "final": dict(trace.final_response),
    }


# Emit orchestration baseline.
def emit_orchestration_baseline(
    *,
    timing: RequestTiming | None,
    usage: dict[str, object],
    success: bool,
    failure_type: str = "",
) -> dict[str, object] | None:
    trace = _trace.get()
    if trace is None:
        return None
    payload = build_orchestration_baseline(
        trace=trace,
        timing=timing,
        usage=usage,
        success=success,
        failure_type=failure_type,
    )
    logger.info(
        "ORCHESTRATION_BASELINE %s",
        json.dumps(payload, ensure_ascii=False, sort_keys=True),
    )
    return payload
