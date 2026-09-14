from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from nerdush.observability.orchestration import (
    record_evidence,
    record_evidence_manifest,
)
from nerdush.observability.orchestration import (
    record_tool_call as record_orchestration_tool_call,
)


@dataclass(slots=True)
class ToolCacheEntry:
    evidence_id: str
    evidence_ref: str
    name: str
    arguments: dict[str, Any]
    normalized_arguments: dict[str, Any]
    source: str
    target: str
    status: str
    payload_hash: str
    origin: str
    key: str
    payload: str
    payload_chars: int
    baseline_chars: int
    encoding: str
    fetched_at: float
    fresh_until: float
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
    evidence_ttl_seconds: float = 120.0
    entries: dict[str, ToolCacheEntry] = field(default_factory=dict)
    calls: list[ToolCallRecord] = field(default_factory=list)
    next_evidence_number: int = 1
    progress_active_tools: int = 0
    progress_completed_tools: int = 0
    model_tool_calls: int = 0
    model_tool_keys: dict[str, int] = field(default_factory=dict)
    max_model_tool_calls: int = 6
    max_identical_model_tool_calls: int = 1
    reserved_evidence_part_tool_calls: int = 0
    loaded_evidence_part_refs: set[str] = field(default_factory=set)
    # Set once by _detect_language_node partway through the same request; the
    # scope below spans the full graph run, so this is "xx" only for the brief
    # window before that node runs.
    detected_language: str = "xx"
    evidence_data_paths: tuple[str, ...] = ()
    evidence_sections: tuple[str, ...] = ()


_current_state: ContextVar[ToolRequestState | None] = ContextVar(
    "nerdush_tool_request_state", default=None
)
_current_origin: ContextVar[str] = ContextVar(
    "nerdush_tool_call_origin", default="agent"
)
_mandatory_delegation: ContextVar[bool] = ContextVar(
    "nerdush_mandatory_delegation", default=False
)
# Separate from _current_origin: "action-dsl" origin covers both actions that
# feed an LLM (consult_model reads $steps evidence) and fully deterministic
# ones (allow_llm: false, renderer-only). The model-result character budget
# in tool_serialization exists to keep an LLM prompt bounded; applying it to
# an action a model will never see corrupts data a renderer needs to be
# complete, replacing it with a lossy structural summary it cannot use.
_evidence_may_reach_model: ContextVar[bool] = ContextVar(
    "nerdush_evidence_may_reach_model", default=True
)
_internal_tool_call: ContextVar[bool] = ContextVar(
    "nerdush_internal_tool_call", default=False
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
    evidence_ttl_seconds: float = 120.0,
    max_model_tool_calls: int = 6,
    max_identical_model_tool_calls: int = 1,
    reserved_evidence_part_tool_calls: int = 0,
) -> Iterator[ToolRequestState]:
    state = ToolRequestState(
        request_id=request_id,
        user_text=str(user_text),
        evidence_ttl_seconds=max(0.0, float(evidence_ttl_seconds)),
        max_model_tool_calls=max(1, int(max_model_tool_calls)),
        max_identical_model_tool_calls=max(1, int(max_identical_model_tool_calls)),
        reserved_evidence_part_tool_calls=max(
            0, int(reserved_evidence_part_tool_calls)
        ),
    )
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
def deterministic_evidence_scope() -> Iterator[None]:
    """Mark that tool results in this scope will never be shown to a model.

    Used around a fully deterministic action's (allow_llm: false) tool
    steps, so _execute_tool can serialize results losslessly instead of
    applying the LLM prompt-size budget meant for consult_model evidence.
    """

    token = _evidence_may_reach_model.set(False)
    try:
        yield
    finally:
        _evidence_may_reach_model.reset(token)


def evidence_may_reach_model() -> bool:
    return _evidence_may_reach_model.get()


@contextmanager
def internal_tool_scope() -> Iterator[None]:
    """Mark a collector call made by an aggregating tool, not by a model.

    An aggregating tool (inspect_infrastructure, query_infrastructure) invokes
    collectors through _invoke_internal and immediately parses their payload
    back into a dict to assemble a larger structure. That intermediate payload
    is never shown to a model: only the aggregate is.

    Applying the model prompt budget to it therefore discards values before the
    aggregator has had any chance to filter them, and the aggregate is then
    bounded a second time on the way out. Evidence recording, caching and
    logging stay unchanged inside this scope -- only the lossy size fuse is
    lifted.
    """

    token = _internal_tool_call.set(True)
    try:
        yield
    finally:
        _internal_tool_call.reset(token)


def is_internal_tool_call() -> bool:
    return _internal_tool_call.get()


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


def set_tool_request_evidence_requirements(
    requirements: Mapping[str, object] | None,
) -> None:
    """Record mandatory requirements emitted by the shared UD routing pass."""

    state = _current_state.get()
    if state is None:
        return
    payload = requirements or {}
    raw_paths = payload.get("data_paths", ()) if isinstance(payload, Mapping) else ()
    raw_sections = payload.get("sections", ()) if isinstance(payload, Mapping) else ()
    state.evidence_data_paths = tuple(
        dict.fromkeys(str(value).strip() for value in raw_paths if str(value).strip())
    )
    state.evidence_sections = tuple(
        dict.fromkeys(str(value).strip() for value in raw_sections if str(value).strip())
    )


def set_tool_request_language(language: str) -> None:
    """Record the language detected for this request, once known.

    Called from _detect_language_node partway through the graph run that
    tool_request_scope wraps end to end, so tool calls later in the same
    request (e.g. inspect_infrastructure) can read it back.
    """

    state = _current_state.get()
    if state is not None:
        state.detected_language = str(language or "xx")


def loaded_evidence_part_refs() -> tuple[str, ...]:
    """Return evidence-part references successfully read in this request."""

    state = current_tool_state()
    return tuple(sorted(state.loaded_evidence_part_refs)) if state is not None else ()


def mark_evidence_parts_loaded(refs: Iterator[str]) -> None:
    """Record successfully returned evidence parts for the final completeness gate."""

    state = current_tool_state()
    if state is None:
        return
    state.loaded_evidence_part_refs.update(
        str(ref).strip() for ref in refs if str(ref).strip()
    )


def reserve_model_tool_call(
    name: str,
    arguments: dict[str, Any],
    *,
    max_calls: int | None = None,
    max_identical_calls: int | None = None,
) -> tuple[bool, str]:
    """Reserve one model-visible tool call within the current request.

    Deterministic actions and collector fan-out are deliberately outside this
    budget. The budget stops an agent from repeatedly invoking broad brokers
    after sufficient evidence has already been collected.
    """

    state = current_tool_state()
    if state is None or current_origin() != "agent" or is_internal_tool_call():
        return True, ""
    key = tool_cache_key(name, arguments)
    identical = state.model_tool_keys.get(key, 0)
    call_limit = state.max_model_tool_calls if max_calls is None else max_calls
    identical_limit = (
        state.max_identical_model_tool_calls
        if max_identical_calls is None
        else max_identical_calls
    )
    if identical >= max(1, int(identical_limit)):
        return False, "identical_model_tool_call_limit"
    effective_limit = max(1, int(call_limit))
    if name != "read_evidence_parts":
        normal_call_limit = max(
            0, effective_limit - state.reserved_evidence_part_tool_calls
        )
        if state.model_tool_calls >= normal_call_limit:
            return False, "model_tool_call_reserved_for_evidence_parts"
    if state.model_tool_calls >= effective_limit:
        return False, "model_tool_call_limit"
    state.model_tool_calls += 1
    state.model_tool_keys[key] = identical + 1
    return True, ""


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


_SAFE_EVIDENCE_ARGUMENTS = {
    "address",
    "asset",
    "device",
    "exclude_downtime",
    "group",
    "group_kind",
    "hard_state_only",
    "host",
    "interface",
    "limit",
    "minutes",
    "network_id",
    "operation",
    "problems_only",
    "profile",
    "selector",
    "service",
    "site",
    "table",
    "unacknowledged_only",
}


def _normalized_evidence_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """Return a bounded operational projection, excluding free-form content."""

    projection: dict[str, Any] = {}
    for key in sorted(arguments):
        if key not in _SAFE_EVIDENCE_ARGUMENTS:
            continue
        value = arguments[key]
        if isinstance(value, (str, int, float, bool)) or value is None:
            projection[key] = value[:256] if isinstance(value, str) else value
    return projection


def _evidence_source(name: str) -> str:
    lowered = name.lower()
    if name in {
        "find_monitored_objects",
        "get_critical_services",
        "get_downtime_problems",
        "get_group_problems",
        "get_host_context",
        "get_monitoring_summary",
        "get_problem_hosts",
        "get_problem_services",
        "get_recent_state_changes",
        "get_service_context",
    } or any(token in lowered for token in ("checkmk", "check_mk")):
        return "checkmk"
    if "topolog" in lowered:
        return "topology"
    if "incident" in lowered or "memory" in lowered:
        return "incident_memory"
    if "discover" in lowered or "snmp" in lowered:
        return "network_discovery"
    if "pfsense" in lowered:
        return "pfsense"
    if "netconf" in lowered:
        return "netconf"
    if any(token in lowered for token in ("linux", "shell", "ssh")):
        return "linux"
    if name == "consult_model":
        return "delegation"
    return "tool"


def _evidence_target(arguments: dict[str, Any]) -> str:
    for key in ("host", "asset", "device", "address", "network_id", "site"):
        value = arguments.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip()[:256]
    return ""


def _evidence_status(payload: str) -> str:
    try:
        decoded = json.loads(payload)
    except (TypeError, ValueError):
        return "ok"
    return (
        "error"
        if isinstance(decoded, dict)
        and "error" in decoded
        and decoded["error"] is not None
        else "ok"
    )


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

    fetched_at = time.time()
    normalized_arguments = _normalized_evidence_arguments(arguments)

    entry = ToolCacheEntry(
        evidence_id=f"E{state.next_evidence_number}",
        evidence_ref=f"{state.request_id}:E{state.next_evidence_number}",
        name=name,
        arguments=dict(arguments),
        normalized_arguments=normalized_arguments,
        source=_evidence_source(name),
        target=_evidence_target(normalized_arguments),
        status=_evidence_status(payload),
        payload_hash=hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        origin=current_origin(),
        key=key,
        payload=payload,
        payload_chars=payload_chars,
        baseline_chars=baseline_chars,
        encoding=encoding,
        fetched_at=fetched_at,
        fresh_until=fetched_at + state.evidence_ttl_seconds,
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
    _record_current_evidence_manifest()
    return entry


def mark_visible(name: str, arguments: dict[str, Any]) -> ToolCacheEntry | None:
    entry = lookup_entry(name, arguments)
    if entry is not None:
        entry.visible_to_model = True
        record_evidence(evidence_id=entry.evidence_id, tool=entry.name, visible=True)
        _record_current_evidence_manifest()
    return entry


def evidence_manifest() -> list[dict[str, Any]]:
    """Return safe references to live evidence without raw payloads or arguments."""

    state = current_tool_state()
    if state is None:
        return []
    return [
        {
            "evidence_id": entry.evidence_id,
            "evidence_ref": entry.evidence_ref,
            "source": entry.source,
            "tool": entry.name,
            "normalized_arguments": dict(entry.normalized_arguments),
            "target": entry.target,
            "collected_at": entry.fetched_at,
            "fresh_until": entry.fresh_until,
            "status": entry.status,
            "payload_hash": entry.payload_hash,
            "origin": entry.origin,
            "visibility": "model" if entry.visible_to_model else "runtime",
        }
        for entry in list(state.entries.values())[:64]
    ]


def _record_current_evidence_manifest() -> None:
    record_evidence_manifest(
        [record for record in evidence_manifest() if record["tool"] != "consult_model"]
    )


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
        "model_tool_calls": state.model_tool_calls,
        "reserved_evidence_part_tool_calls": state.reserved_evidence_part_tool_calls,
        "loaded_evidence_part_refs": list(loaded_evidence_part_refs()),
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
                "evidence_ref": entry.evidence_ref,
                "name": entry.name,
                "arguments": dict(entry.arguments),
                "normalized_arguments": dict(entry.normalized_arguments),
                "source": entry.source,
                "target": entry.target,
                "status": entry.status,
                "payload_hash": entry.payload_hash,
                "origin": entry.origin,
                "key": entry.key,
                "payload_chars": entry.payload_chars,
                "baseline_chars": entry.baseline_chars,
                "encoding": entry.encoding,
                "fetched_at": entry.fetched_at,
                "fresh_until": entry.fresh_until,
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
