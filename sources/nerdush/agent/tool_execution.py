"""Shared tool-execution machinery: caching, logging, evidence tracking.

Extracted from agent/tools.py as a prerequisite for splitting
build_agent_tools (2645 lines) into modules grouped by collector family (see
tests/test_agent_tool_visibility.py for the safety net that split must keep
passing). Every tool -- Junos, Linux, Check_MK, and the aggregators the model
sees directly -- calls _execute_tool to get caching, single-flight,
evidence-ledger recording and structured logging uniformly; none of that
behavior is specific to any one collector family, so it moves out before any
single cluster does, exactly as host_locator.py did for the shared host
locator. Without this move first, a cluster module and agent/tools.py would
need to import from each other, which Python cannot resolve.

Nothing here changes what any tool does: every function below is a verbatim
move, not a rewrite.
"""

from __future__ import annotations

import inspect
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from nerdush.agent.paging import estimate_tokens, split_evidence_payload
from nerdush.agent.static_model_view import project_static_model_view
from nerdush.config import ToolLoggingSettings, ToolResultEncoding
from nerdush.data_integrity import assert_payload_hash
from nerdush.observability import current_request_id, redact_log_content
from nerdush.tool_runtime import (
    argument_fingerprint,
    cache_source_enabled,
    collector_source,
    collector_source_enabled,
    current_origin,
    current_tool_state,
    entry_age_seconds,
    entry_is_fresh,
    internal_tool_scope,
    is_internal_tool_call,
    loggable_arguments,
    lookup_entry,
    mark_evidence_parts_loaded,
    mark_visible,
    model_readable,
    record_call,
    remember_entry,
    remember_model_view,
    reserve_model_tool_call,
)
from nerdush.tool_serialization import serialize_tool_result

from .progress import ProgressEvent, emit_graph_progress
from .resilience import classify_failure

logger = logging.getLogger(__name__)

_EVIDENCE_ID_RE = re.compile(r"(?<![A-Za-z0-9_])E\d+(?![A-Za-z0-9_])", re.IGNORECASE)
_DELEGATION_LEVEL_RE = re.compile(r"^E[234]$")


# Check origin exposes evidence for the agent's evidence workflow.
def _origin_exposes_evidence(origin: str) -> bool:
    return origin == "agent" and not is_internal_tool_call()


# Produce json for the agent's evidence workflow.
def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _model_delivery(payload: str, entry, *, origin: str) -> str:
    """Keep authoritative evidence complete; page only the model-visible copy."""

    if entry is not None:
        assert_payload_hash(payload, entry.payload_hash)
    state = current_tool_state()
    if (
        entry is None
        or state is None
        or origin != "agent"
        or is_internal_tool_call()
        or state.model_input_available_tokens is None
    ):
        return payload
    available = state.model_input_available_tokens
    ratio = state.chars_per_token
    # topology2 results must remain entirely independent of legacy static views.
    snapshot = None if entry.name == "query_topology2" else state.static_topology_snapshot
    referenced = None
    if snapshot is not None and entry.name != "read_evidence_parts":
        referenced = project_static_model_view(
            payload, snapshot, evidence_ref=entry.evidence_ref
        )
        if (
            referenced is not None
            and estimate_tokens(referenced.text, chars_per_token=ratio) + 32 <= available
        ):
            entry.model_result_complete = True
            logger.info(
                "STATIC_TOPOLOGY_DEDUP %s",
                _json({
                    "request_id": state.request_id,
                    "tool": entry.name,
                    "status": "referenced",
                    "generation": snapshot.generation,
                    "sha256": snapshot.sha256,
                    "original_chars": len(payload),
                    "delivered_chars": len(referenced.text),
                    "node_refs": referenced.node_refs,
                    "edge_refs": referenced.edge_refs,
                    "field_refs": referenced.field_refs,
                    "evidence_ref": entry.evidence_ref,
                }),
            )
            return referenced.text
    if estimate_tokens(payload, chars_per_token=ratio) + 32 <= available:
        entry.model_result_complete = True
        if snapshot is not None:
            logger.info(
                "STATIC_TOPOLOGY_DEDUP %s",
                _json({
                    "request_id": state.request_id,
                    "tool": entry.name,
                    "status": "original",
                    "reason": "raw_required" if entry.name == "read_evidence_parts" else
                              "no_verified_saving" if referenced is None else
                              "view_exceeds_budget",
                    "original_chars": len(payload),
                    "delivered_chars": len(payload),
                    "evidence_ref": entry.evidence_ref,
                    "sha256": snapshot.sha256,
                }),
            )
        return payload

    parts = split_evidence_payload(payload, state.evidence_part_tokens, ratio)
    reference = entry.evidence_ref
    envelope: dict[str, Any] = {
        "format": "evidence-parts-v1",
        "evidence_id": entry.evidence_id,
        "evidence_ref": reference,
        "source_chars": len(payload),
        "part_count": len(parts),
        "complete": False,
        "instruction": (
            "The complete result is retained. Call query_topology2 with request "
            "{operation:read_result,evidence_refs:<evidence_ref>,start_part:<next part>,max_parts:4}. "
            "Continue using next_part until all required parts are read."
            if entry.name == "query_topology2" else
            "The complete result is retained. Call read_evidence_parts with "
            "evidence_refs=evidence_ref and start_part matching next_ref; "
            "continue using the returned next_part until every part is read."
        ),
    }
    # Include the first part whenever the actual remaining input window fits it.
    first_ref = f"{reference}:part:1"
    with_first = {**envelope, "loaded": [{"ref": first_ref, "result": parts[0]}]}
    if estimate_tokens(_json(with_first), chars_per_token=ratio) + 32 <= available:
        envelope = with_first
        mark_evidence_parts_loaded(iter((first_ref,)))
        next_index = 2
    else:
        next_index = 1
    envelope["next_ref"] = (
        f"{reference}:part:{next_index}" if next_index <= len(parts) else None
    )
    delivered = _json(envelope)
    if snapshot is not None:
        logger.info(
            "STATIC_TOPOLOGY_DEDUP %s",
            _json({
                "request_id": state.request_id,
                "tool": entry.name,
                "status": "partial",
                "reason": "raw_required" if entry.name == "read_evidence_parts" else
                          "no_verified_saving" if referenced is None else
                          "view_exceeds_budget",
                "original_chars": len(payload),
                "delivered_chars": len(delivered),
                "evidence_ref": entry.evidence_ref,
                "sha256": snapshot.sha256,
            }),
        )
    return delivered


def _tool_progress_started(name: str, arguments: dict[str, Any]) -> None:
    """Expose the real inner tool phase without arguments or result content."""

    state = current_tool_state()
    request_id = state.request_id if state is not None else current_request_id()
    if not request_id:
        return
    current = 0
    if state is not None:
        state.progress_active_tools += 1
        current = state.progress_completed_tools + state.progress_active_tools
    if name == "consult_model":
        level = str(arguments.get("level", "")).strip().upper()
        emit_graph_progress(
            ProgressEvent.create(
                request_id=request_id,
                phase="delegating",
                node="tool",
                detail=level if _DELEGATION_LEVEL_RE.fullmatch(level) else "",
            )
        )
        return
    emit_graph_progress(
        ProgressEvent.create(
            request_id=request_id,
            phase="collecting_evidence",
            node="tool",
            current=current,
        )
    )


def _tool_progress_completed(name: str, arguments: dict[str, Any]) -> None:
    """Close one inner phase and return the surface to response generation."""

    state = current_tool_state()
    request_id = state.request_id if state is not None else current_request_id()
    if not request_id:
        return
    if state is not None:
        state.progress_active_tools = max(0, state.progress_active_tools - 1)
        state.progress_completed_tools += 1
    phase = "delegating" if name == "consult_model" else "collecting_evidence"
    level = str(arguments.get("level", "")).strip().upper()
    emit_graph_progress(
        ProgressEvent.create(
            request_id=request_id,
            phase=phase,
            status="completed",
            node="tool",
            detail=(
                level
                if phase == "delegating" and _DELEGATION_LEVEL_RE.fullmatch(level)
                else ""
            ),
            current=(state.progress_completed_tools if state is not None else 0),
        )
    )
    if state is None or state.progress_active_tools == 0:
        emit_graph_progress(
            ProgressEvent.create(
                request_id=request_id,
                phase="generating_response",
                node="tool_agent",
            )
        )


# Produce requested evidence ids for the agent's evidence workflow.
def _requested_evidence_ids(value: str) -> list[str]:
    result: list[str] = []
    for match in _EVIDENCE_ID_RE.finditer(str(value)):
        evidence_id = match.group(0).upper()
        if evidence_id not in result:
            result.append(evidence_id)
    return result


def _deterministic_evidence_bundle(
    evidence_ids: str,
    *,
    max_chars: int,
) -> tuple[str, list[str], list[str]]:
    """Resolve evidence IDs against the request-local store.

    The primary model's free-form evidence argument is deliberately not used as
    infrastructure evidence. If no IDs are supplied, all current non-delegation
    entries are selected in collection order for runtime-enforced escalation.
    """

    state = current_tool_state()
    entries = [
        entry
        for entry in (state.entries.values() if state is not None else [])
        if entry.name != "consult_model" and model_readable(entry)
    ]
    by_id = {entry.evidence_id.upper(): entry for entry in entries}
    requested = _requested_evidence_ids(evidence_ids)
    selected_ids = requested or [entry.evidence_id for entry in entries]
    unknown = [item for item in selected_ids if item.upper() not in by_id]
    if unknown:
        return "", [], unknown

    blocks: list[str] = []
    used: list[str] = []
    remaining = max_chars
    for evidence_id in selected_ids:
        entry = by_id[evidence_id.upper()]
        block = "\n".join(
            [
                f"[{entry.evidence_id}] tool={entry.name}",
                "arguments="
                + json.dumps(
                    entry.arguments,
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ),
                "result=",
                entry.payload,
            ]
        )
        separator = "\n\n" if blocks else ""
        available = remaining - len(separator)
        if available <= 0:
            break
        blocks.append(separator + block[:available])
        used.append(entry.evidence_id)
        remaining -= len(separator) + min(len(block), available)
        if len(block) > available:
            break
    return "".join(blocks), used, []


# Run a registered tool through the shared cache, evidence, budget, and logging boundary.
# Internal and model-visible calls have different delivery rules; the authoritative
# payload remains intact.
async def execute_tool(
    name: str,
    arguments: dict[str, Any],
    operation: Callable[[], object | Awaitable[object]],
    settings: ToolLoggingSettings,
    result_encoding: ToolResultEncoding,
    *,
    cache_enabled: bool = True,
    cache_freshness_seconds: float | None = None,
    force_refresh: bool = False,
) -> str:
    start = time.monotonic()
    origin = current_origin()
    source_class = collector_source(name)
    cache_enabled = cache_enabled and cache_source_enabled()
    fingerprint = argument_fingerprint(name, arguments)
    logged_arguments = loggable_arguments(
        arguments,
        content_enabled=settings.content,
    )
    allowed, budget_error = reserve_model_tool_call(
        name,
        arguments,
        max_calls=None,
        max_identical_calls=None,
    )
    _tool_progress_started(name, arguments)

    if settings.enabled:
        logger.info(
            "TOOL_START %s",
            _json(
                {
                    "name": name,
                    "request_id": current_request_id(),
                    "origin": origin,
                    "arguments": logged_arguments,
                    "argument_fingerprint": fingerprint,
                    "force_refresh": force_refresh,
                }
            ),
        )

    cached = lookup_entry(name, arguments) if cache_enabled else None
    cached_age_seconds = entry_age_seconds(cached) if cached is not None else None
    cache_bypass_reason: str | None = None
    cached_raw_for_model = None
    if cached is not None:
        if force_refresh:
            cache_bypass_reason = "force_refresh"
        elif not entry_is_fresh(cached, cache_freshness_seconds):
            cache_bypass_reason = "stale"
        elif origin == "agent" and not is_internal_tool_call() and not model_readable(cached):
            cached_raw_for_model = cached
            state = current_tool_state()
            views = [
                item for item in (state.entries.values() if state is not None else ())
                if model_readable(item) and cached.evidence_ref in item.source_refs
            ]
            if views:
                cached = views[0]
            else:
                cache_bypass_reason = "model_view_required"

    if allowed and cached is not None and cache_bypass_reason is None:
        assert_payload_hash(cached.payload, cached.payload_hash)
        # If the model has already seen the exact payload in this request, return
        # only a stable reference. Otherwise deliver the cached evidence.
        returned_reference = bool(model_readable(cached) and cached.model_result_complete)
        if returned_reference:
            payload = _json(
                {
                    "cache_hit": True,
                    "evidence_id": cached.evidence_id,
                    "message": (
                        "Exact fresh tool result already supplied earlier in this request; "
                        "reuse that evidence instead of requesting it again."
                    ),
                }
            )
        else:
            payload = _model_delivery(cached.payload, cached, origin=origin)
            if _origin_exposes_evidence(origin):
                mark_visible(name, arguments)

        duration_ms = round((time.monotonic() - start) * 1000)
        record_call(
            name=name,
            arguments=arguments,
            evidence_id=cached.evidence_id,
            cache_hit=True,
            returned_reference=returned_reference,
            result_chars=len(payload),
            baseline_result_chars=cached.baseline_chars,
            duration_ms=duration_ms,
        )
        if settings.enabled:
            logger.info(
                "TOOL_END %s",
                _json(
                    {
                        "name": name,
                        "request_id": current_request_id(),
                        "origin": origin,
                        "duration_ms": duration_ms,
                        "arguments": logged_arguments,
                        "argument_fingerprint": fingerprint,
                        "force_refresh": force_refresh,
                        "evidence_id": cached.evidence_id,
                        "cache_hit": True,
                        "cache_return": (
                            "reference" if returned_reference
                            else "full_replay" if payload == cached.payload
                            else "paged"
                        ),
                        "cache_age_seconds": round(cached_age_seconds or 0.0, 3),
                        "cache_freshness_seconds": cache_freshness_seconds,
                        "fetched_at": cached.fetched_at,
                        "result_chars": len(payload),
                        "cached_result_chars": cached.payload_chars,
                        "baseline_result_chars": cached.baseline_chars,
                        "result_encoding": "cache-ref"
                        if returned_reference
                        else cached.encoding,
                    }
                ),
            )
        _tool_progress_completed(name, arguments)
        return payload

    try:
        if not allowed:
            result = {
                "error": budget_error,
                "tool": name,
                "stop_tool_calls": True,
                "message": (
                    "The model-visible tool budget is exhausted. Use the evidence "
                    "already returned and produce the best bounded final answer now."
                ),
            }
        elif source_class and not collector_source_enabled(source_class):
            logger.info(
                "COLLECTOR_SOURCE_DISABLED request_id=%s tool=%s source=%s",
                current_request_id(), name, source_class,
            )
            result = {
                "error": "collector_source_disabled",
                "tool": name,
                "source_class": source_class,
            }
        else:
            pending = operation()
            result = await pending if inspect.isawaitable(pending) else pending
    except Exception as exc:
        if settings.enabled:
            logger.exception(
                "TOOL_ERROR %s",
                _json(
                    {
                        "name": name,
                        "request_id": current_request_id(),
                        "origin": origin,
                        "arguments": logged_arguments,
                        "argument_fingerprint": fingerprint,
                        "force_refresh": force_refresh,
                    }
                ),
            )
        # Tool failures are evidence failures, not model failures. Returning a
        # bounded envelope keeps the current agent turn alive and prevents each
        # fallback model from repeating the same failing operation.
        disposition = classify_failure(exc, component="tool")
        result = {
            "error": "tool_execution_failed",
            "tool": name,
            "error_type": type(exc).__name__,
            "retryable": disposition.retryable,
        }

    serialized = serialize_tool_result(
        result,
        mode=result_encoding,
    )
    stored_payload = serialized.payload
    if cached_raw_for_model is not None and cache_bypass_reason == "model_view_required":
        entry = remember_model_view(cached_raw_for_model, payload=stored_payload)
    else:
        entry = remember_entry(
            name=name,
            arguments=arguments,
            payload=stored_payload,
            payload_chars=serialized.payload_chars,
            baseline_chars=serialized.baseline_chars,
            encoding=serialized.encoding,
            visible_to_model=_origin_exposes_evidence(origin),
            replace_existing=(cached is not None or name == "query_topology2"),
            preserve_previous=(name == "query_topology2"),
        )
    payload = _model_delivery(stored_payload, entry, origin=origin)
    evidence_id = entry.evidence_id if entry is not None else ""
    duration_ms = round((time.monotonic() - start) * 1000)
    record_call(
        name=name,
        arguments=arguments,
        evidence_id=evidence_id,
        cache_hit=False,
        returned_reference=False,
        result_chars=len(payload),
        baseline_result_chars=serialized.baseline_chars,
        duration_ms=duration_ms,
    )

    if settings.enabled:
        event: dict[str, Any] = {
            "name": name,
            "request_id": current_request_id(),
            "origin": origin,
            "duration_ms": duration_ms,
            "arguments": logged_arguments,
            "argument_fingerprint": fingerprint,
            "force_refresh": force_refresh,
            "evidence_id": evidence_id,
            "cache_hit": False,
            "cache_bypass_reason": cache_bypass_reason,
            "replaced_evidence_id": cached.evidence_id if cached is not None else None,
            "cached_age_seconds": (
                round(cached_age_seconds, 3) if cached_age_seconds is not None else None
            ),
            "cache_freshness_seconds": cache_freshness_seconds,
            "fetched_at": entry.fetched_at if entry is not None else time.time(),
            "result_chars": len(payload),
            "stored_result_chars": serialized.payload_chars,
            "baseline_result_chars": serialized.baseline_chars,
            "chars_saved": serialized.chars_saved,
            "result_encoding": serialized.encoding,
        }
        if serialized.baseline_chars:
            event["size_ratio"] = round(
                serialized.payload_chars / serialized.baseline_chars,
                3,
            )
        if settings.content:
            event["result"] = redact_log_content(
                payload,
                settings.max_content_chars,
            )
        logger.info("TOOL_END %s", _json(event))
    _tool_progress_completed(name, arguments)
    return payload


# Format the content text from content.
def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for block in content:
            if isinstance(block, str):
                chunks.append(block)
            elif isinstance(block, dict) and block.get("text"):
                chunks.append(str(block["text"]))
        return "\n".join(chunks)
    return str(content)


# Invoke internal tool.
async def invoke_internal_tool(
    internal_tools: dict[str, Any],
    name: str,
    arguments: dict[str, Any],
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    selected = internal_tools.get(name)
    if selected is None:
        return {"source_tool": name, "error": "source_not_available"}
    call_arguments = dict(arguments)
    if force_refresh and name in {
        "get_host_context",
        "get_problem_services",
        "get_recent_state_changes",
        "get_downtime_problems",
        "get_junos_system",
        "get_junos_chassis",
        "get_snmp_inventory",
        "get_snmp_interfaces",
        "get_snmp_standard",
        "get_junos_interfaces",
        "get_junos_diagnostics",
        "get_junos_committed_config",
        "get_linux_system",
        "get_linux_hardware",
        "get_linux_interfaces",
        "get_linux_storage",
        "get_linux_zfs",
        "get_linux_diagnostics",
        "search_linux_log_anomalies",
        "get_pfsense_config",
        "run_network_probe",
        "discover_network_hosts",
    }:
        call_arguments["force_refresh"] = True
    try:
        with internal_tool_scope():
            raw = await selected.ainvoke(call_arguments)
        try:
            payload: object = json.loads(_content_text(raw))
        except (TypeError, ValueError, json.JSONDecodeError):
            payload = _content_text(raw)
        entry = lookup_entry(name, call_arguments)
        if (
            entry is not None
            and isinstance(payload, dict)
            and payload.get("cache_hit") is True
            and payload.get("evidence_id") == entry.evidence_id
        ):
            try:
                payload = json.loads(entry.payload)
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = entry.payload
        outcome: dict[str, Any] = {"source_tool": name, "result": payload}
        if entry is not None:
            outcome["evidence"] = {
                "evidence_id": entry.evidence_id,
                "source": entry.source,
                "observed_at": datetime.fromtimestamp(
                    entry.fetched_at,
                    tz=UTC,
                )
                .isoformat()
                .replace("+00:00", "Z"),
                "payload_hash": entry.payload_hash,
            }
        return outcome
    except Exception as exc:  # noqa: BLE001 - capability boundary
        return {
            "source_tool": name,
            "error": "source_execution_failed",
            "error_type": type(exc).__name__,
        }
