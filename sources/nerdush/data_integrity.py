"""Request-local integrity checks for every serialized tool result.

These checks prove that transport and table encoding preserve source values.
They do not establish that an LLM's interpretation of those values is correct.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any


class DataIntegrityError(ValueError):
    """A transformation or cached payload did not preserve its source."""


def load_json_without_duplicate_keys(payload: str) -> Any:
    """Reject JSON objects whose keys would silently overwrite source fields."""

    # Produce unique pairs for this module's workflow.
    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise DataIntegrityError("duplicate JSON field after serialization")
            result[key] = value
        return result

    return json.loads(payload, object_pairs_hook=unique_pairs)


def assert_payload_hash(payload: str, expected_hash: str) -> None:
    """Check the complete bytes before replaying or paging retained evidence."""

    actual = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    if actual != expected_hash:
        raise DataIntegrityError("evidence payload hash mismatch")


def _same(source: Any, delivered: Any, path: str) -> None:
    """Compare every leaf and collection cardinality, including JSON scalar types."""

    if isinstance(source, list) and isinstance(delivered, dict):
        if set(delivered) != {"format", "columns", "rows"} or delivered["format"] != "table-v1":
            raise DataIntegrityError(f"unexpected list encoding at {path}")
        columns, rows = delivered["columns"], delivered["rows"]
        if not isinstance(columns, list) or not isinstance(rows, list):
            raise DataIntegrityError(f"invalid table at {path}")
        if len(source) != len(rows) or not source or not all(isinstance(row, dict) for row in source):
            raise DataIntegrityError(f"table cardinality mismatch at {path}")
        for index, (original, row) in enumerate(zip(source, rows)):
            if columns != list(original) or not isinstance(row, list) or len(row) != len(columns):
                raise DataIntegrityError(f"table schema mismatch at {path}[{index}]")
            for key, cell in zip(columns, row):
                _same(original[key], cell, f"{path}[{index}].{key}")
        return
    if type(source) is not type(delivered):
        raise DataIntegrityError(f"value type mismatch at {path}")
    if isinstance(source, dict):
        if source.keys() != delivered.keys():
            raise DataIntegrityError(f"field mismatch at {path}")
        for key in source:
            _same(source[key], delivered[key], f"{path}.{key}")
    elif isinstance(source, list):
        if len(source) != len(delivered):
            raise DataIntegrityError(f"list cardinality mismatch at {path}")
        for index, (left, right) in enumerate(zip(source, delivered)):
            _same(left, right, f"{path}[{index}]")
    elif isinstance(source, float) and math.isnan(source) and math.isnan(delivered):
        return
    elif source != delivered:
        raise DataIntegrityError(f"value mismatch at {path}")


def assert_lossless_json_transform(baseline: str, result: str) -> None:
    """Verify all fields, numbers, strings, duplicates and nested rows survive."""

    try:
        original = load_json_without_duplicate_keys(baseline)
        delivered = load_json_without_duplicate_keys(result)
    except (TypeError, ValueError) as exc:
        raise DataIntegrityError("invalid serialized tool result") from exc
    _same(original, delivered, "$")


def assert_lossless_parts(payload: str, parts: list[str]) -> None:
    """An ordered collection of pages must reconstruct the exact original text."""

    if not parts or "".join(parts) != payload:
        raise DataIntegrityError("evidence parts do not reconstruct the original payload")
