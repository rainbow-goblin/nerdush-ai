"""Resolve complete typed record views without guessing aliases or discarding fields."""
from __future__ import annotations


def record_view(rows: list[dict]) -> tuple[list[dict], str]:
    """Unwrap a sole coherent record projection, including saved-result wrappers.

    Extra columns and heterogeneous rows remain exactly as acquired. The path
    accompanies the view so provenance can still address the original cells.
    """
    path, seen = [], set()
    while rows and all(isinstance(row, dict) and len(row) == 1 for row in rows):
        keys = {next(iter(row)) for row in rows}
        if len(keys) != 1:
            break
        key = next(iter(keys))
        values = [row[key] for row in rows]
        if not all(isinstance(value, dict) and isinstance(value.get("label"), str)
                   and isinstance(value.get("properties"), dict)
                   and set(value) <= {"label", "key", "properties"} for value in values):
            break
        if any(id(value) in seen for value in values):
            break
        seen.update(id(value) for value in values)
        rows = [value["properties"] for value in values]
        path.append(key)
    return rows, ".".join(path)


def projected_keys(result: dict) -> set[str]:
    """Allow a display to select existing fields of a complete record projection."""
    rows = result.get("rows", [])
    view, _ = record_view(rows)
    return set(result.get("columns", [])) | {key for row in [*rows, *view] for key in row}


def projected_semantics(result: dict) -> dict:
    """Expose the same declared metadata as a sole nested record display view."""
    metadata = result.get("column_semantics", {})
    rows = result.get("rows", [])
    _, path = record_view(rows)
    for key in path.split(".") if path else []:
        metadata = metadata.get(key, {}).get("record_fields", {})
    return metadata
