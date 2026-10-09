"""Compute reusable facts from complete selections before previews or rendering."""

from __future__ import annotations

import json
from collections import Counter


def selection_facts(result: dict) -> dict:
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
    return {"selected_rows": len(rows),
            "matched_rows": result.get("matched_row_count", len(rows)),
            "distinct": distinct, "known": known, "states": dict(states)}


def with_selection_facts(result: dict) -> dict:
    """Attach authoritative counts without altering the selection or its provenance."""
    return {**result, "facts": selection_facts(result)}
