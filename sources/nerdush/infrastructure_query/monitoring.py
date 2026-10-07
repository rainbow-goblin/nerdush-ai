"""Focused Live problem query migrated from topology2.problems.

Keep the existing filtered socket queries while preserving original exceptions
for the model and the human answer. The old module remains for compiled routes.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from nerdush.agent.progress import progress_operation


async def read_problems(repository, *, severity, actionable, host):
    arguments, suffix = {}, ""
    if host:
        identity = await repository.resolve_host_identity(host)
        if identity.get("status") != "verified":
            return {"error": f"Host reference is unknown or ambiguous: {host}",
                    "source": "identity", "rows": [], "query_complete": False}
        arguments, suffix = {"name": identity["locators"]["checkmk_host"]}, "_host"
    prefix = ("actionable" if actionable else "critical") if severity == "critical" else (
        "actionable_problems" if actionable else "problems")
    names = [f"{prefix}_{kind}{suffix}" for kind in ("services", "hosts")]
    with progress_operation("collecting_evidence", source="livestatus", operation="monitoring_problems"):
        outcomes = await asyncio.gather(
            *(repository.reader.run(name, fresh=True, **arguments) for name in names),
            return_exceptions=True,
        )
    rows, issues, counts = [], [], {}
    observed = datetime.now(UTC)
    for kind, outcome in zip(("services", "hosts"), outcomes, strict=True):
        if isinstance(outcome, Exception):
            issues.append({"source": f"livestatus:{kind}", "stage": "fetch",
                           "code": "source_failed", "error": str(outcome),
                           "error_type": type(outcome).__name__})
            counts[kind] = None
            continue
        counts[kind] = len(outcome)
        if severity == "warning":
            outcome = [item for item in outcome if kind == "services" and item.get("state") == 1]
            counts[kind] = len(outcome)
        states = ({0: "OK", 1: "WARN", 2: "CRIT", 3: "UNKNOWN"} if kind == "services"
                  else {0: "UP", 1: "DOWN", 2: "UNREACHABLE"})
        for item in outcome:
            changed = item.get("last_state_change")
            seconds = (max(0, int(observed.timestamp() - changed))
                       if isinstance(changed, (int, float)) and changed > 0 else None)
            rows.append({
                "host": item.get("host_name", item.get("name")),
                "host_name": item.get("host_name", item.get("name")),
                "service": item.get("description") if kind == "services" else "Host",
                "state": states.get(item.get("state"), str(item.get("state"))),
                "age_seconds": seconds,
                "output": item.get("plugin_output", ""),
                "last_state_change": changed, "last_check": item.get("last_check"),
                "kind": kind,
            })
    order = {"DOWN": 0, "UNREACHABLE": 0, "CRIT": 0, "UNKNOWN": 1, "WARN": 2}
    rows.sort(key=lambda row: (order.get(row["state"], 3), str(row["host"]), str(row["service"])))
    return {
        "rows": rows, "source": "livestatus", "query_complete": not issues,
        "observed_at": observed.isoformat(), "counts": counts, "issues": issues,
        "filters": {"severity": severity, "actionable": actionable},
        "display_columns": ["host", "service", "state", "age_seconds", "output"],
        "summaries": {},
    }
