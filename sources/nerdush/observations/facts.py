"""Compute reusable facts from complete selections before previews or rendering."""

from __future__ import annotations

import json
from collections import Counter
from nerdush.observations.adapters import resolve_origin
from nerdush.observations.lineage import row_evidence
from nerdush.presentation.records import projected_semantics, record_view


def selection_facts(result: dict, *, _prefix='') -> dict:
    """Count raw scalar values; missing values never establish absence or equality."""
    rows = result.get("rows", [])
    keys = list(dict.fromkeys(key for row in rows for key in row))
    distinct, known = {}, {}
    for key in keys:
        values = [row[key] for row in rows if row.get(key) is not None]
        unknown_values = result.get("column_semantics", {}).get(key, {}).get("unknown_values", [])
        known[key] = sum(value not in unknown_values for value in values)
        if all(isinstance(value, (str, int, float, bool)) for value in values):
            distinct[key] = len({json.dumps(value, sort_keys=True) for value in values})
    states = Counter()
    state_key = next((key for key in keys if key.casefold() in {"state", "status", "severity"}), None)
    if state_key:
        for row in rows:
            value = row.get(state_key)
            name = str(value).casefold() if value is not None else "not_reported"
            states[name] += 1
    facts = {"selected_rows": len(rows),
            "matched_rows": result.get("matched_row_count", len(rows)),
            "distinct": distinct, "known": known, "states": dict(states)}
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
