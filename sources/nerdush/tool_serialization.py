from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal


TABLE_FORMAT = "table-v1"
SEMANTIC_SUMMARY_FORMAT = "semantic-summary-v1"
DEFAULT_MAX_MODEL_RESULT_CHARS = 16_000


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


def _semantic_value(
    value: object,
    *,
    depth: int = 0,
    max_depth: int,
    list_sample: int,
    text_prefix: int,
) -> object:
    """Return a bounded, explicitly lossy description of arbitrary tool data.

    This is a universal safety fuse, not the normal representation for inventory
    tools. Domain tools should normally return complete compact projections first.

    The fuse preserves scalar leaf values for as long as the caller's character
    budget allows. Collapsing a structure to field names alone is the last
    resort, never the first, because a value-free skeleton reads to the model as
    an absence of evidence.
    """

    if isinstance(value, dict):
        keys = list(value)
        if depth >= max_depth:
            return {
                "kind": "object",
                "field_count": len(keys),
                "fields": [str(key) for key in keys[:24]],
                "omitted_fields": max(0, len(keys) - 24),
            }
        selected = keys[:24]
        result: dict[str, Any] = {
            str(key): _semantic_value(
                value[key],
                depth=depth + 1,
                max_depth=max_depth,
                list_sample=list_sample,
                text_prefix=text_prefix,
            )
            for key in selected
        }
        if len(keys) > len(selected):
            result["_omitted_fields"] = len(keys) - len(selected)
        return result

    if isinstance(value, list):
        if depth >= max_depth:
            return {
                "kind": "collection",
                "count": len(value),
                "sample": [],
                "omitted_items": len(value),
            }
        sample = value[:list_sample]
        return {
            "kind": "collection",
            "count": len(value),
            "sample": [
                _semantic_value(
                    item,
                    depth=depth + 1,
                    max_depth=max_depth,
                    list_sample=list_sample,
                    text_prefix=text_prefix,
                )
                for item in sample
            ],
            "omitted_items": max(0, len(value) - len(sample)),
        }

    if isinstance(value, str) and len(value) > text_prefix:
        return {
            "kind": "text",
            "chars": len(value),
            "prefix": value[:text_prefix],
            "truncated": True,
        }
    return value


# Descending detail levels as (max_depth, list_sample, text_prefix). The first
# level that fits the caller's budget wins, so a payload that only marginally
# exceeds the budget keeps nearly all of its values.
SEMANTIC_SUMMARY_LADDER: tuple[tuple[int, int, int], ...] = (
    (24, 200, 4096),
    (16, 100, 2048),
    (12, 50, 1024),
    (8, 24, 512),
    (6, 12, 512),
    (4, 8, 512),
    (3, 6, 512),
    (2, 6, 512),
)


def _semantic_summary(value: object, *, baseline_chars: int, max_chars: int) -> str:
    for max_depth, list_sample, text_prefix in SEMANTIC_SUMMARY_LADDER:
        envelope = {
            "format": SEMANTIC_SUMMARY_FORMAT,
            "coverage": {
                "complete": False,
                "reason": "model_result_budget",
                "source_chars": baseline_chars,
                "detail_level": {
                    "max_depth": max_depth,
                    "list_sample": list_sample,
                    "text_prefix": text_prefix,
                },
            },
            "summary": _semantic_value(
                value,
                max_depth=max_depth,
                list_sample=list_sample,
                text_prefix=text_prefix,
            ),
            "guidance": (
                "This is a lossy safety summary. Values shown are current "
                "evidence; omitted items are counted explicitly. Use a more "
                "specific tool/query or a compact inventory view for "
                "record-level evidence."
            ),
        }
        payload = _json(envelope, compact=True)
        if len(payload) <= max_chars:
            return payload

    minimal = {
        "format": SEMANTIC_SUMMARY_FORMAT,
        "coverage": {
            "complete": False,
            "reason": "model_result_budget",
            "source_chars": baseline_chars,
        },
        "summary": {
            "kind": type(value).__name__,
            "note": "result exceeded the bounded model representation",
        },
    }
    return _json(minimal, compact=True)[:max_chars]


def serialize_tool_result(
    value: object,
    *,
    mode: Literal["json", "compact"] = "compact",
    max_model_chars: int | None = DEFAULT_MAX_MODEL_RESULT_CHARS,
) -> SerializedToolResult:
    """Serialize tool evidence for a model without admitting unbounded payloads.

    Compact mode first applies the lossless table-v1 structural encoding. If even
    that representation exceeds max_model_chars, an explicitly lossy semantic
    summary is emitted instead. The summary declares incomplete coverage, so
    callers cannot mistake it for complete record-level evidence.
    """
    baseline_payload = _json(value, compact=False)
    if mode == "json":
        payload = baseline_payload
        encoding = "json"
    else:
        compacted = _compact_structure(value)
        candidate = _json(compacted, compact=False)
        if compacted == value or len(candidate) >= len(baseline_payload):
            payload = baseline_payload
            encoding = "json"
        else:
            payload = candidate
            encoding = TABLE_FORMAT

    bounded = None if max_model_chars is None else max(256, int(max_model_chars))
    if bounded is not None and len(payload) > bounded:
        payload = _semantic_summary(
            value,
            baseline_chars=len(baseline_payload),
            max_chars=bounded,
        )
        encoding = SEMANTIC_SUMMARY_FORMAT

    return SerializedToolResult(
        payload=payload,
        encoding=encoding,
        baseline_chars=len(baseline_payload),
        payload_chars=len(payload),
    )
