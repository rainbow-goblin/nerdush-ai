"""Deterministic final-answer validation for the outer orchestration graph."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any

from .delegation import contains_hidden_reasoning


@dataclass(frozen=True, slots=True)
class ValidationResult:
    ok: bool
    error: str = ""
    repairable: bool = False


_MANDATORY_MONITORING_TOOLS = {
    "get_host_context",
    "get_problem_services",
    "get_recent_state_changes",
    "get_downtime_problems",
}

_MUTATION_REQUEST_RE = re.compile(
    r"(?i)\b(reboot|restart|delete|remove|shutdown|перезагруз|перезапуст|удал|выключ|"
    r"reiniciar|apagar|desligar)\w*\b|(?:אתחל|מחק|כבה)"
)
_UNBACKED_CONFIRMATION_RE = re.compile(
    r"(?i)(reply|respond|type|say)\s+.{0,30}\bconfirm\b|"
    r"\bconfirm(?:ation)?\b.{0,50}\b(reboot|restart|delete|shutdown)\b|"
    r"\bproceed\s+with\b.{0,50}\?|"
    r"подтверд\w*.{0,60}(перезагруз|перезапуск|удален|выключ)|"
    r"(?:confirme|confirmar).{0,60}(reinici|apag)|"
    r"(?:אשר|לאשר).{0,60}(אתחול|מחיקה|כיבוי)"
)


def _evidence_is_expired(record: dict[str, Any], current_time: float) -> bool:
    try:
        return float(record.get("fresh_until", 0)) <= current_time
    except (TypeError, ValueError):
        return True


def validate_final_answer(
    *,
    answer: str,
    user_text: str,
    route_decision: dict[str, Any] | None = None,
    evidence_records: list[dict[str, Any]] | None = None,
    final_metadata: dict[str, Any] | None = None,
    tool_envelopes_closed: bool = True,
    now: float | None = None,
) -> ValidationResult:
    """Check final text only; this function never calls a model or a tool."""

    value = str(answer).strip()
    if not value:
        return ValidationResult(False, "empty_final_answer")
    if contains_hidden_reasoning(value):
        return ValidationResult(False, "hidden_reasoning_exposed", repairable=True)
    if not tool_envelopes_closed:
        return ValidationResult(False, "unclosed_tool_call_envelope")

    metadata = final_metadata or {}
    if (
        _MUTATION_REQUEST_RE.search(user_text)
        and _UNBACKED_CONFIRMATION_RE.search(value)
        and not str(metadata.get("action_proposal_id") or "").strip()
    ):
        return ValidationResult(False, "unbacked_action_confirmation", repairable=True)

    # Do not reject technical English identifiers in a Russian answer.  Reject
    # only an answer whose dominant natural-language script is Hebrew despite a
    # clearly Russian user request.
    russian_request = sum("а" <= char.lower() <= "я" for char in user_text) >= 4
    hebrew_answer = sum("\u0590" <= char <= "\u05ff" for char in value)
    russian_answer = sum("а" <= char.lower() <= "я" for char in value)
    if russian_request and hebrew_answer >= 24 and hebrew_answer > russian_answer * 2:
        return ValidationResult(False, "response_language_mismatch", repairable=True)

    route = route_decision or {}
    destination = str(route.get("destination", ""))
    policy = route.get("policy", {})
    route_selected = route.get("decision_status") == "selected"
    records = evidence_records or []
    if route_selected and (
        destination in {"infra_evidence", "explicit_escalation", "delegation"}
        or bool(policy.get("requires_live_evidence", False))
    ):
        valid_records = [
            record
            for record in records
            if record.get("status") == "ok"
            and record.get("visibility") == "model"
        ]
        valid_tools = {
            str(record.get("tool", ""))
            for record in valid_records
        }
        if missing := sorted(_MANDATORY_MONITORING_TOOLS - valid_tools):
            return ValidationResult(
                False, "mandatory_evidence_missing:" + ",".join(missing)
            )
        current_time = time.time() if now is None else now
        fresh_tools = {
            str(record.get("tool", ""))
            for record in valid_records
            if not _evidence_is_expired(record, current_time)
        }
        if _MANDATORY_MONITORING_TOOLS - fresh_tools:
            return ValidationResult(False, "mandatory_evidence_stale")

    if route_selected and destination in {"explicit_escalation", "delegation"}:
        metadata = final_metadata or {}
        requested = str(policy.get("delegation_level", ""))
        delegation_error = str(metadata.get("delegation_error", ""))
        if not delegation_error and (
            metadata.get("delegated_final") is not True
            or str(metadata.get("delegation_level", "")) != requested
        ):
            return ValidationResult(False, "invalid_delegated_final_envelope")
    return ValidationResult(True)
