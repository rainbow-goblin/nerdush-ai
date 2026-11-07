"""Compute reusable facts from complete selections before previews or rendering."""

from __future__ import annotations

import json
import math
from collections import Counter
from decimal import Decimal, InvalidOperation
from nerdush.observations.adapters import resolve_origin
from nerdush.observations.lineage import row_evidence
from nerdush.presentation.records import projected_semantics, record_view
from nerdush.topology2.query_common import plain
from nerdush.topology2.query_language import aggregate


def numeric_facts(values: list, *, selected_rows: int) -> dict | None:
    """Reuse query arithmetic for complete, finite numeric columns without inferring units."""
    try:
        numbers = [Decimal(value["decimal"]) if isinstance(value, dict) and set(value) == {"decimal"}
                   else value for value in values]
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not numbers or any(isinstance(value, bool) or not isinstance(value, (int, float, Decimal))
                          or isinstance(value, Decimal) and not value.is_finite()
                          or isinstance(value, float) and not math.isfinite(value)
                          for value in numbers):
        return None
    statistics = {operation: aggregate(operation, numbers) for operation in ("sum", "min", "max")}
    if any(isinstance(value, float) and not math.isfinite(value) for value in statistics.values()):
        return None
    return {"known": len(numbers), "unknown": selected_rows - len(numbers), **plain(statistics)}


def selection_facts(result: dict, *, _prefix='') -> dict:
    """Count raw scalar values; missing values never establish absence or equality."""
    rows = result.get("rows", [])
    keys = list(dict.fromkeys(key for row in rows for key in row))
    distinct, known, numeric = {}, {}, {}
    for key in keys:
        values = [row[key] for row in rows if row.get(key) is not None]
        unknown_values = result.get("column_semantics", {}).get(key, {}).get("unknown_values", [])
        values = [value for value in values if value not in unknown_values]
        known[key] = len(values)
        if all(isinstance(value, (str, int, float, bool)) for value in values):
            distinct[key] = len({json.dumps(value, sort_keys=True) for value in values})
        statistics = numeric_facts(values, selected_rows=len(rows))
        if statistics is not None:
            numeric[key] = statistics
    states = Counter()
    state_key = next((key for key in keys if key.casefold() in {"state", "status", "severity"}), None)
    if state_key:
        for row in rows:
            value = row.get(state_key)
            name = str(value).casefold() if value is not None else "not_reported"
            states[name] += 1
    facts = {"selected_rows": len(rows),
            "matched_rows": result.get("matched_row_count", len(rows)),
            "distinct": distinct, "known": known, "numeric": numeric, "states": dict(states)}
    if "grouping" in result:
        facts["input_rows"] = result["grouping"]["input_rows"]
        facts["group_rows"] = result["grouping"]["group_rows"]
        source = result.get("group_details", {}).get("source")
        if source is not None:
            facts["input"] = selection_facts(source)
    contract = result.get("observations", {})
    groups = contract.get("groups", {})
    freshness = Counter()
    for index in range(len(rows)):
        statuses = {resolve_origin(groups, reference).freshness()[0]
                    for reference in row_evidence(contract, index, rows[index], prefix=_prefix) if reference in groups}
        freshness[next(iter(statuses)) if len(statuses) == 1 else "mixed" if statuses else "unknown"] += 1
    facts["observation_rows"] = {status: freshness[status] for status in ("fresh", "stale", "mixed", "unknown")}
    view, path = record_view(rows, result.get("column_semantics", {}))
    if path:
        facts["records"] = selection_facts({**result, "rows": view, "column_semantics": projected_semantics(result)},
                                           _prefix=_prefix + path + '.')
    return facts


def with_selection_facts(result: dict) -> dict:
    """Attach authoritative counts without altering the selection or its provenance."""
    return {**result, "facts": selection_facts(result)}
