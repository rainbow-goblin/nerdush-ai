"""Bounded, payload-free provenance for the previous substantive turn."""

from __future__ import annotations

import re
import time
from typing import Any

_PROVENANCE_PATTERNS = (
    re.compile(
        r"(?:как\w*|что).{0,100}(?:данн\w*|инструмент\w*|tools?\b)"
        r".{0,100}(?:использ\w*|вызыв\w*|вызв\w*|примен\w*)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:использ\w*|вызыв\w*|вызв\w*|примен\w*).{0,100}"
        r"(?:данн\w*|инструмент\w*|tools?\b)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:what|which|did).{0,100}(?:data|evidence|tools?).{0,100}"
        r"(?:use|used|call|called|invoke|invoked)|"
        r"(?:use|used|call|called|invoke|invoked).{0,100}(?:data|evidence|tools?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:איזה|אילו|באילו).{0,100}(?:כלים|נתונים|ראיות).{0,100}"
        r"(?:השתמש|הפעל|קרא)|"
        r"(?:השתמש|הפעל|קרא).{0,100}(?:כלים|נתונים|ראיות)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:qué|cuáles|que|quais).{0,100}(?:datos|evidencia|ferramentas?|herramientas?)"
        r".{0,100}(?:usaste|usou|utilizaste|utilizou|llamaste|chamou)",
        re.IGNORECASE,
    ),
)


def is_execution_provenance_query(text: str) -> bool:
    """Return true only for questions about tools/data used in a prior turn."""

    normalized = " ".join(str(text).split())
    return any(pattern.search(normalized) for pattern in _PROVENANCE_PATTERNS)


def _final_metadata(messages: list) -> dict[str, Any]:
    for message in reversed(messages):
        metadata = getattr(message, "additional_kwargs", None)
        if isinstance(metadata, dict):
            return dict(metadata)
    return {}


def build_execution_manifest(
    *,
    snapshot: dict[str, Any],
    route_decision: dict[str, Any],
    validation: dict[str, Any],
    messages: list,
    now: float | None = None,
) -> dict[str, Any]:
    """Build safe aggregate metadata without arguments, targets, or payloads."""

    current_time = time.time() if now is None else now
    calls = list(snapshot.get("calls", []))[:128]
    entries = list(snapshot.get("entries", []))[:128]
    aggregate: dict[str, dict[str, Any]] = {}

    for call in calls:
        name = str(call.get("name", "")).strip()
        if not name:
            continue
        item = aggregate.setdefault(
            name,
            {
                "name": name,
                "call_count": 0,
                "evidence_ids": [],
                "sources": [],
                "statuses": [],
                "fresh_at_completion": True,
            },
        )
        item["call_count"] += 1
        evidence_id = str(call.get("evidence_id", "")).strip()
        if evidence_id and evidence_id not in item["evidence_ids"]:
            item["evidence_ids"].append(evidence_id)

    for entry in entries:
        name = str(entry.get("name", "")).strip()
        if not name:
            continue
        item = aggregate.setdefault(
            name,
            {
                "name": name,
                "call_count": 0,
                "evidence_ids": [],
                "sources": [],
                "statuses": [],
                "fresh_at_completion": True,
            },
        )
        evidence_id = str(entry.get("evidence_id", "")).strip()
        source = str(entry.get("source", "")).strip()
        status = str(entry.get("status", "unknown")).strip() or "unknown"
        if evidence_id and evidence_id not in item["evidence_ids"]:
            item["evidence_ids"].append(evidence_id)
        if source and source not in item["sources"]:
            item["sources"].append(source)
        if status not in item["statuses"]:
            item["statuses"].append(status)
        try:
            fresh_until = float(entry.get("fresh_until", 0))
        except (TypeError, ValueError):
            fresh_until = 0.0
        item["fresh_at_completion"] = bool(
            item["fresh_at_completion"] and fresh_until >= current_time
        )

    tools = sorted(aggregate.values(), key=lambda item: item["name"])
    evidence_ids = sorted(
        {
            evidence_id
            for item in tools
            for evidence_id in item["evidence_ids"]
            if evidence_id
        },
        key=lambda value: (int(value[1:]) if value[1:].isdigit() else 10**9, value),
    )
    metadata = _final_metadata(messages)
    consult_performed = any(item["name"] == "consult_model" for item in tools)
    return {
        "schema_version": 1,
        "total_calls": len(calls),
        "tools": tools,
        "evidence_ids": evidence_ids,
        "sources": sorted(
            {source for item in tools for source in item["sources"] if source}
        ),
        "delegation": {
            "performed": consult_performed or metadata.get("delegated_final") is True,
            "level": str(metadata.get("delegation_level", "")),
            "profile": str(metadata.get("delegation_profile", "")),
            "enforced": (
                route_decision.get("decision_status") == "selected"
                and route_decision.get("path_id") == "explicit_escalation"
            ),
        },
        "route": {
            "path_id": str(route_decision.get("path_id", "")),
            "decision_status": str(route_decision.get("decision_status", "")),
        },
        "validation": {
            "ok": validation.get("ok") is True,
            "error": str(validation.get("error", "")),
        },
    }


def _language(text: str) -> str:
    if sum("\u0590" <= char <= "\u05ff" for char in text) >= 2:
        return "he"
    if sum("а" <= char.lower() <= "я" for char in text) >= 2:
        return "ru"
    lowered = text.lower()
    if re.search(r"\b(?:quais|ferramentas|utilizou|usou)\b", lowered):
        return "pt"
    if re.search(r"\b(?:qué|cuáles|herramientas|usaste)\b", lowered):
        return "es"
    return "en"


def _tool_lines(manifest: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for item in list(manifest.get("tools", []))[:32]:
        details = [f"calls={int(item.get('call_count', 0))}"]
        evidence = ",".join(str(value) for value in item.get("evidence_ids", []))
        statuses = ",".join(str(value) for value in item.get("statuses", []))
        sources = ",".join(str(value) for value in item.get("sources", []))
        if evidence:
            details.append(f"evidence={evidence}")
        if statuses:
            details.append(f"status={statuses}")
        if sources:
            details.append(f"source={sources}")
        details.append(
            "fresh_at_completion="
            + ("true" if item.get("fresh_at_completion") else "false")
        )
        lines.append(f"• `{item.get('name', '')}` — " + "; ".join(details))
    return lines


def render_execution_manifest(manifest: dict[str, Any], user_text: str) -> str:
    """Render a deterministic answer in the user's language."""

    language = _language(user_text)
    if not manifest:
        messages = {
            "ru": "Для предыдущего содержательного запроса execution manifest отсутствует; утверждать, какие tools вызывались, нельзя.",
            "he": "אין execution manifest לבקשה התוכנית הקודמת, ולכן לא ניתן לקבוע אילו כלים הופעלו.",
            "es": "No hay un execution manifest para la solicitud sustantiva anterior; no se puede afirmar qué herramientas se invocaron.",
            "pt": "Não há execution manifest para a solicitação substantiva anterior; não é possível afirmar quais ferramentas foram chamadas.",
            "en": "No execution manifest is available for the previous substantive request, so tool usage cannot be asserted.",
        }
        return messages[language]

    total_calls = int(manifest.get("total_calls", 0))
    lines = _tool_lines(manifest)
    delegation = dict(manifest.get("delegation", {}))
    validation = dict(manifest.get("validation", {}))
    headings = {
        "ru": (
            "По execution manifest предыдущего содержательного запроса:",
            f"Вызовов tools: **{total_calls}**.",
            "Текущий мета-вопрос tools не запускал; данные ниже относятся к предыдущему содержательному запросу.",
        ),
        "he": (
            "לפי execution manifest של הבקשה התוכנית הקודמת:",
            f"מספר קריאות הכלים: **{total_calls}**.",
            "שאלת המטא הנוכחית לא הפעילה כלים; הנתונים להלן שייכים לבקשה התוכנית הקודמת.",
        ),
        "es": (
            "Según el execution manifest de la solicitud sustantiva anterior:",
            f"Llamadas a herramientas: **{total_calls}**.",
            "La metapregunta actual no ejecutó herramientas; los datos siguientes pertenecen a la solicitud sustantiva anterior.",
        ),
        "pt": (
            "Segundo o execution manifest da solicitação substantiva anterior:",
            f"Chamadas de ferramentas: **{total_calls}**.",
            "A metapergunta atual não executou ferramentas; os dados abaixo pertencem à solicitação substantiva anterior.",
        ),
        "en": (
            "According to the previous substantive request's execution manifest:",
            f"Tool calls: **{total_calls}**.",
            "The current meta-question did not run tools; the data below belongs to the previous substantive request.",
        ),
    }
    header, count, scope = headings[language]
    result = [header, "", count]
    if lines:
        result.extend(["", *lines])
    else:
        no_tools = {
            "ru": "Инструменты не вызывались.",
            "he": "לא הופעלו כלים.",
            "es": "No se invocaron herramientas.",
            "pt": "Nenhuma ferramenta foi chamada.",
            "en": "No tools were called.",
        }
        result.extend(["", no_tools[language]])
    if delegation.get("performed"):
        result.extend(
            [
                "",
                "`consult_model`: performed"
                + (f"; level={delegation.get('level')}" if delegation.get("level") else "")
                + (f"; profile={delegation.get('profile')}" if delegation.get("profile") else "")
                + f"; enforced={str(bool(delegation.get('enforced'))).lower()}",
            ]
        )
    result.extend(
        [
            "",
            f"Validation: {'passed' if validation.get('ok') else 'failed'}"
            + (f" ({validation.get('error')})" if validation.get("error") else ""),
            "",
            scope,
        ]
    )
    return "\n".join(result)
