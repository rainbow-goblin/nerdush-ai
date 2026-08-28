from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from nerdush.observability.orchestration import (
    record_evidence,
)
from nerdush.observability.orchestration import (
    record_tool_call as record_orchestration_tool_call,
)


@dataclass(slots=True)
class ToolCacheEntry:
    evidence_id: str
    name: str
    arguments: dict[str, Any]
    key: str
    payload: str
    payload_chars: int
    baseline_chars: int
    encoding: str
    fetched_at: float
    fetched_monotonic: float
    visible_to_model: bool = False


@dataclass(slots=True)
class ToolCallRecord:
    name: str
    arguments: dict[str, Any]
    key: str
    origin: str
    evidence_id: str
    cache_hit: bool
    returned_reference: bool
    result_chars: int
    baseline_result_chars: int
    duration_ms: int


@dataclass(slots=True)
class ToolRequestState:
    request_id: str
    user_text: str = ""
    entries: dict[str, ToolCacheEntry] = field(default_factory=dict)
    calls: list[ToolCallRecord] = field(default_factory=list)
    next_evidence_number: int = 1


_current_state: ContextVar[ToolRequestState | None] = ContextVar(
    "nerdush_tool_request_state", default=None
)
_current_origin: ContextVar[str] = ContextVar(
    "nerdush_tool_call_origin", default="agent"
)
_mandatory_delegation: ContextVar[bool] = ContextVar(
    "nerdush_mandatory_delegation", default=False
)


def _normalize(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _normalize(value[key]) for key in sorted(value, key=str)}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    if isinstance(value, set):
        return sorted((_normalize(item) for item in value), key=lambda item: repr(item))
    return value


def canonical_arguments(arguments: dict[str, Any]) -> str:
    return json.dumps(
        _normalize(arguments),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def tool_cache_key(name: str, arguments: dict[str, Any]) -> str:
    return f"{name}:{canonical_arguments(arguments)}"


def argument_fingerprint(name: str, arguments: dict[str, Any]) -> str:
    raw = tool_cache_key(name, arguments).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


@contextmanager
def tool_request_scope(
    request_id: str,
    *,
    user_text: str = "",
) -> Iterator[ToolRequestState]:
    state = ToolRequestState(request_id=request_id, user_text=str(user_text))
    token = _current_state.set(state)
    try:
        yield state
    finally:
        _current_state.reset(token)


@contextmanager
def tool_call_origin(origin: str) -> Iterator[None]:
    token = _current_origin.set(origin)
    try:
        yield
    finally:
        _current_origin.reset(token)


@contextmanager
def mandatory_delegation_call() -> Iterator[None]:
    """Mark a runtime-enforced consultation without exposing a tool argument."""

    token = _mandatory_delegation.set(True)
    try:
        yield
    finally:
        _mandatory_delegation.reset(token)


def delegation_is_mandatory() -> bool:
    return _mandatory_delegation.get()


def current_origin() -> str:
    return _current_origin.get()


def current_tool_state() -> ToolRequestState | None:
    return _current_state.get()


def lookup_entry(name: str, arguments: dict[str, Any]) -> ToolCacheEntry | None:
    state = current_tool_state()
    if state is None:
        return None
    return state.entries.get(tool_cache_key(name, arguments))


def entry_age_seconds(
    entry: ToolCacheEntry, *, now_monotonic: float | None = None
) -> float:
    import time

    now = time.monotonic() if now_monotonic is None else now_monotonic
    return max(0.0, now - entry.fetched_monotonic)


def entry_is_fresh(
    entry: ToolCacheEntry,
    freshness_seconds: float | None,
    *,
    now_monotonic: float | None = None,
) -> bool:
    if freshness_seconds is None:
        return True
    return entry_age_seconds(entry, now_monotonic=now_monotonic) <= freshness_seconds


def remember_entry(
    *,
    name: str,
    arguments: dict[str, Any],
    payload: str,
    payload_chars: int,
    baseline_chars: int,
    encoding: str,
    visible_to_model: bool,
    replace_existing: bool = False,
) -> ToolCacheEntry | None:
    state = current_tool_state()
    if state is None:
        return None
    key = tool_cache_key(name, arguments)
    existing = state.entries.get(key)
    if existing is not None and not replace_existing:
        return existing
    import time

    entry = ToolCacheEntry(
        evidence_id=f"E{state.next_evidence_number}",
        name=name,
        arguments=dict(arguments),
        key=key,
        payload=payload,
        payload_chars=payload_chars,
        baseline_chars=baseline_chars,
        encoding=encoding,
        fetched_at=time.time(),
        fetched_monotonic=time.monotonic(),
        visible_to_model=visible_to_model,
    )
    state.next_evidence_number += 1
    state.entries[key] = entry
    record_evidence(
        evidence_id=entry.evidence_id,
        tool=entry.name,
        visible=entry.visible_to_model,
    )
    return entry


def mark_visible(name: str, arguments: dict[str, Any]) -> ToolCacheEntry | None:
    entry = lookup_entry(name, arguments)
    if entry is not None:
        entry.visible_to_model = True
        record_evidence(evidence_id=entry.evidence_id, tool=entry.name, visible=True)
    return entry


def record_call(
    *,
    name: str,
    arguments: dict[str, Any],
    evidence_id: str,
    cache_hit: bool,
    returned_reference: bool,
    result_chars: int,
    baseline_result_chars: int,
    duration_ms: int,
) -> None:
    state = current_tool_state()
    if state is None:
        return
    state.calls.append(
        ToolCallRecord(
            name=name,
            arguments=dict(arguments),
            key=tool_cache_key(name, arguments),
            origin=current_origin(),
            evidence_id=evidence_id,
            cache_hit=cache_hit,
            returned_reference=returned_reference,
            result_chars=result_chars,
            baseline_result_chars=baseline_result_chars,
            duration_ms=duration_ms,
        )
    )
    record_orchestration_tool_call(
        name=name,
        key=tool_cache_key(name, arguments),
        cache_hit=cache_hit,
        returned_reference=returned_reference,
    )


def request_snapshot() -> dict[str, Any]:
    state = current_tool_state()
    if state is None:
        return {"request_id": "", "calls": [], "entries": []}
    return {
        "request_id": state.request_id,
        "calls": [
            {
                "name": call.name,
                "arguments": dict(call.arguments),
                "key": call.key,
                "origin": call.origin,
                "evidence_id": call.evidence_id,
                "cache_hit": call.cache_hit,
                "returned_reference": call.returned_reference,
                "result_chars": call.result_chars,
                "baseline_result_chars": call.baseline_result_chars,
                "duration_ms": call.duration_ms,
            }
            for call in state.calls
        ],
        "entries": [
            {
                "evidence_id": entry.evidence_id,
                "name": entry.name,
                "arguments": dict(entry.arguments),
                "key": entry.key,
                "payload_chars": entry.payload_chars,
                "baseline_chars": entry.baseline_chars,
                "encoding": entry.encoding,
                "fetched_at": entry.fetched_at,
                "age_seconds": round(entry_age_seconds(entry), 3),
                "visible_to_model": entry.visible_to_model,
            }
            for entry in state.entries.values()
        ],
    }


_SAFE_LOG_ARGUMENTS = {
    "host",
    "service",
    "limit",
    "hard_state_only",
    "unacknowledged_only",
    "exclude_downtime",
    "minutes",
    "problems_only",
    "group",
    "group_kind",
    "profile",
    "operation",
    "selector",
    "table",
}


def loggable_arguments(
    arguments: dict[str, Any], *, content_enabled: bool
) -> dict[str, Any]:
    """Expose operational scalar arguments while respecting content logging policy.

    Free-form user text, evidence, prompts, and similar fields remain redacted unless
    explicit content logging is enabled. This gives useful exact operational values
    for Check_MK calls without turning TOOL_START into a general conversation log.
    """

    result: dict[str, Any] = {}
    for key, value in arguments.items():
        if content_enabled or key in _SAFE_LOG_ARGUMENTS:
            if isinstance(value, str) and len(value) > 512:
                result[key] = value[:512] + "…"
            else:
                result[key] = value
        else:
            result[key] = "<redacted>"
    return result
