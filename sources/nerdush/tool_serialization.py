from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal


TABLE_FORMAT = "table-v1"


@dataclass(frozen=True, slots=True)
class SerializedToolResult:
    payload: str
    encoding: str
    baseline_chars: int
    payload_chars: int

    @property
    def chars_saved(self) -> int:
        return max(0, self.baseline_chars - self.payload_chars)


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
    """Serialize a tool result compactly without discarding information.

    Baseline size is measured using the v0.7.0 JSON representation. ``mode=json``
    returns that representation byte-for-byte at the text level. ``mode=compact``
    keeps ordinary JSON unchanged and only substitutes ``table-v1`` for homogeneous
    lists of objects when the table representation is shorter.
    """
    baseline_payload = _json(value, compact=False)
    if mode == "json":
        return SerializedToolResult(
            payload=baseline_payload,
            encoding="json",
            baseline_chars=len(baseline_payload),
            payload_chars=len(baseline_payload),
        )

    compacted = _compact_structure(value)
    if compacted == value:
        return SerializedToolResult(
            payload=baseline_payload,
            encoding="json",
            baseline_chars=len(baseline_payload),
            payload_chars=len(baseline_payload),
        )

    payload = _json(compacted, compact=False)
    if len(payload) >= len(baseline_payload):
        return SerializedToolResult(
            payload=baseline_payload,
            encoding="json",
            baseline_chars=len(baseline_payload),
            payload_chars=len(baseline_payload),
        )

    return SerializedToolResult(
        payload=payload,
        encoding=TABLE_FORMAT,
        baseline_chars=len(baseline_payload),
        payload_chars=len(payload),
    )
