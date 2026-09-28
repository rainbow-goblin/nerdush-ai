from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal

from nerdush.data_integrity import (
    assert_lossless_json_transform,
    load_json_without_duplicate_keys,
)


TABLE_FORMAT = "table-v1"


@dataclass(frozen=True, slots=True)
class SerializedToolResult:
    payload: str
    encoding: str
    baseline_chars: int
    payload_chars: int

    # Produce chars saved for this module's workflow.
    @property
    def chars_saved(self) -> int:
        return max(0, self.baseline_chars - self.payload_chars)


# Produce json for this module's workflow.
def _json(value: object, *, compact: bool) -> str:
    kwargs: dict[str, Any] = {
        "ensure_ascii": False,
        "default": str,
    }
    if compact:
        kwargs["separators"] = (",", ":")
    return json.dumps(value, **kwargs)


def _table_candidate(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Build a positional table only for rows with an identical key schema.

    Requiring identical ordered keys preserves the difference between a missing key
    and a key whose value is null. No row, field, or value is dropped or shortened.
    """
    if len(rows) < 2:
        return None

    columns = tuple(rows[0].keys())
    if not columns:
        return None
    if any(tuple(row.keys()) != columns for row in rows[1:]):
        return None

    return {
        "format": TABLE_FORMAT,
        "columns": list(columns),
        "rows": [
            [_compact_structure(row[column]) for column in columns]
            for row in rows
        ],
    }


# Compact structure.
def _compact_structure(value: object) -> object:
    if isinstance(value, dict):
        return {key: _compact_structure(item) for key, item in value.items()}

    if isinstance(value, list):
        compact_items = [_compact_structure(item) for item in value]
        if value and all(isinstance(item, dict) for item in value):
            candidate = _table_candidate(value)  # type: ignore[arg-type]
            if candidate is not None and len(
                _json(candidate, compact=False)
            ) < len(_json(compact_items, compact=False)):
                return candidate
        return compact_items

    return value


def serialize_tool_result(
    value: object,
    *,
    mode: Literal["json", "compact"] = "compact",
) -> SerializedToolResult:
    """Serialize complete tool evidence, optionally using lossless table-v1."""
    baseline_payload = _json(value, compact=False)
    if mode == "json":
        payload = baseline_payload
        encoding = "json"
    else:
        # Use the same JSON-normalized values that the baseline would deliver.
        # This preserves default=str scalars and non-string mapping keys.
        normalized = load_json_without_duplicate_keys(baseline_payload)
        compacted = _compact_structure(normalized)
        candidate = _json(compacted, compact=False)
        if compacted == normalized or len(candidate) >= len(baseline_payload):
            payload = baseline_payload
            encoding = "json"
        else:
            payload = candidate
            encoding = TABLE_FORMAT

    assert_lossless_json_transform(baseline_payload, payload)
    return SerializedToolResult(
        payload=payload,
        encoding=encoding,
        baseline_chars=len(baseline_payload),
        payload_chars=len(payload),
    )
