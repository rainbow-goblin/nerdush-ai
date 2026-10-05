"""Filtered monitoring reports read directly from Livestatus, without fleet hydration."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from nerdush.agent.progress import progress_operation


async def read_monitoring_problems(repository, *, severity: str = "all", actionable: bool = False,
                                   host: str | None = None, live_enabled: bool = True) -> dict:
    """Read two source-filtered tables; retain partial evidence if either fails."""
    if not live_enabled:
        return {"error": "Check_MK source is disabled; current problems were not checked.", "rows": [], "query_complete": False}
    arguments, suffix = {}, ""
    if host:
        identity = await repository.resolve_host_identity(host)
        if identity.get("status") != "verified":
            return {"error": "Host reference is unknown or ambiguous: " + host, "rows": [], "query_complete": False}
        arguments, suffix = {"name": identity["locators"]["checkmk_host"]}, "_host"
    prefix = ("actionable" if actionable else "critical") if severity == "critical" else ("actionable_problems" if actionable else "problems")
    queries = [f"{prefix}_{kind}{suffix}" for kind in ("services", "hosts")]
    with progress_operation("collecting_evidence", source="livestatus", operation="monitoring_problems"):
        outcomes = await asyncio.gather(*(repository.reader.run(name, fresh=True, **arguments)
                                          for name in queries), return_exceptions=True)
    rows, issues, counts = [], [], {}
    now = datetime.now(UTC)
    for kind, outcome in zip(("services", "hosts"), outcomes, strict=True):
        if isinstance(outcome, Exception):
            issues.append({"source": kind, "error": type(outcome).__name__})
            counts[kind] = None
            continue
        counts[kind] = len(outcome)
        states = {0: "OK", 1: "WARN", 2: "CRIT", 3: "UNKNOWN"} if kind == "services" else {0: "UP", 1: "DOWN", 2: "UNREACHABLE"}
        for item in outcome:
            changed = item.get("last_state_change")
            elapsed = max(0, int(now.timestamp() - changed)) if isinstance(changed, (int, float)) and changed > 0 else None
            age = (f"{elapsed // 86400}d {(elapsed % 86400) // 3600}h" if elapsed is not None and elapsed >= 86400 else
                   f"{elapsed // 3600}h {(elapsed % 3600) // 60}m" if elapsed is not None and elapsed >= 3600 else
                   f"{elapsed // 60}m" if elapsed is not None else None)
            rows.append({"host": item.get("host_name", item.get("name")),
                         "service": item.get("description") if kind == "services" else "Host",
                         "state": states.get(item.get("state"), str(item.get("state"))),
                         "age": age, "output": item.get("plugin_output", ""),
                         "last_state_change": changed, "kind": kind})
    order = {"DOWN": 0, "UNREACHABLE": 0, "CRIT": 0, "UNKNOWN": 1, "WARN": 2}
    rows.sort(key=lambda row: (order.get(row["state"], 3), str(row["host"]), str(row["service"])))
    return {"rows": rows, "source": "livestatus", "query_complete": not issues,
            "observed_at": now.isoformat(), "counts": counts, "issues": issues,
            "filters": {"severity": severity, "actionable": actionable},
            "display_columns": ["host", "service", "state", "age", "output"],
            "summaries": {}}


def problem_report_text(result: dict, language: str) -> list[str]:
    """Describe verified counts and missing sources without asserting fleet health."""
    words = {
        "ru": ("Проблемные сервисы", "Проблемные хосты", "не проверено", "Только HARD, без подтверждения и вне планового обслуживания."),
        "he": ("שירותים עם בעיות", "מארחים עם בעיות", "לא נבדק", "רק HARD, ללא אישור ומחוץ לתחזוקה מתוכננת."),
        "es": ("Servicios con problemas", "Hosts con problemas", "sin verificar", "Solo HARD, sin reconocer y fuera de mantenimiento."),
        "pt": ("Serviços com problemas", "Hosts com problemas", "não verificado", "Apenas HARD, sem reconhecimento e fora de manutenção."),
    }.get(language, ("Problem services", "Problem hosts", "not checked", "HARD, unacknowledged, outside scheduled downtime."))
    if result.get("error"):
        return [str(result["error"])]
    counts = result.get("counts", {})
    lines = [(f"{words[0]}: {counts.get('services') if counts.get('services') is not None else words[2]}; "
             f"{words[1]}: {counts.get('hosts') if counts.get('hosts') is not None else words[2]}.")]
    if result.get("filters", {}).get("actionable"):
        lines.append(words[3])
    return lines
