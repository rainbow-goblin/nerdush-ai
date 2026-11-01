"""Resolve complete typed record views without guessing aliases or discarding fields."""
from __future__ import annotations

import json

from nerdush.observations.lineage import inherited_evidence
from nerdush.topology2.query_common import QueryError


def record_view(rows: list[dict], metadata: dict | None = None) -> tuple[list[dict], str]:
    """Unwrap a sole coherent record projection, including saved-result wrappers.

    Extra columns and heterogeneous rows remain exactly as acquired. The path
    accompanies the view so provenance can still address the original cells.
    """
    path, seen = [], set()
    metadata = metadata or {}
    while rows and all(isinstance(row, dict) and len(row) == 1 for row in rows):
        keys = {next(iter(row)) for row in rows}
        if len(keys) != 1:
            break
        key = next(iter(keys))
        values = [row[key] for row in rows]
        typed = all(isinstance(value, dict) and isinstance(value.get("label"), str)
                    and isinstance(value.get("properties"), dict)
                    and set(value) <= {"label", "key", "properties"} for value in values)
        fields = metadata.get(key, {}).get("record_fields", {})
        declared = bool(fields) and all(isinstance(value, dict) and set(value) <= set(fields)
                                        for value in values)
        if not typed and not declared:
            break
        if any(id(value) in seen for value in values):
            break
        seen.update(id(value) for value in values)
        rows = [value["properties"] for value in values] if typed else values
        metadata = fields
        path.append(key)
    return rows, ".".join(path)


def projected_keys(result: dict) -> set[str]:
    """Allow a display to select existing fields of a complete record projection."""
    rows = result.get("rows", [])
    view, path = record_view(rows, result.get("column_semantics", {}))
    keys = set(result.get("columns", [])) | {key for row in [*rows, *view] for key in row}
    return keys | set(projected_semantics(result)) if path else keys


def projected_semantics(result: dict) -> dict:
    """Expose the same declared metadata as a sole nested record display view."""
    metadata = result.get("column_semantics", {})
    rows = result.get("rows", [])
    _, path = record_view(rows, result.get("column_semantics", {}))
    for key in path.split(".") if path else []:
        container = metadata.get(key, {})
        inherited = {name: container[name] for name in ("source_scope", "owner_kinds") if name in container}
        metadata = {name: {**inherited, **spec} for name, spec in container.get("record_fields", {}).items()}
    return metadata


def profile_record_view(result: dict, selection) -> tuple[list[dict], set[str], dict]:
    """Select one actual row surface for both profile validation and rendering.

    A wrapper column and its record fields are alternative views, not columns
    that can be mixed in one row. Explicit wrapper selections retain the wrapper.
    """
    rows = result.get("rows", [])
    metadata = result.get("column_semantics", {})
    keys = {key for row in rows for key in row} | set(result.get("columns", []))
    requested = (set(selection.bindings.values()) | set(selection.row_keys)
                 | {column.key for column in [*selection.columns, *selection.details]})
    if selection.owner is not None:
        requested.add(selection.owner)
    if not selection.bindings:
        requested.update(selection.requested_fields)
    if requested and requested <= keys:
        return rows, keys, metadata
    view, path = record_view(rows, metadata)
    # Select the surface structurally. Optional declared fields may be absent
    # from not_found/invalid records; that does not turn status into an outer
    # wrapper column. Unknown fields must report the inner contract for repair.
    if view is not rows:
        view_metadata = projected_semantics(result)
        view_keys = {key for row in view for key in row} | set(view_metadata)
        if requested.intersection(keys - view_keys) and requested.intersection(view_keys - keys):
            raise QueryError("profile_mixed_record_views:" + json.dumps({
                "wrapper_columns": sorted(keys), "record_path": path,
                "record_columns": sorted(view_keys), "requested": sorted(requested)}, ensure_ascii=False))
        # A name shared by the wrapper and an inner field is not evidence of
        # mixed views. Only wrapper-exclusive keys require the outer surface.
        if not requested.intersection(keys - view_keys):
            return view, view_keys, view_metadata
    return rows, keys, metadata


def record_result(result: dict) -> dict:
    """Expose sole record fields with their original evidence and unchanged rows.

    A source result reference must not make the procedure loader reload the
    unprojected shape. The owning procedure assigns source_result_ref instead.
    """
    rows, path = record_view(result.get("rows", []), result.get("column_semantics", {}))
    projected = {**result, "rows": rows, "columns": list(dict.fromkeys(key for row in rows for key in row))
                 if rows else result.get("columns", []), "column_semantics": projected_semantics(result)}
    if path:
        contract = result.get("observations", {})
        projected["observations"] = {**contract, "row_overrides": {
            str(index): {"cells": {key: {"evidence_ids": inherited_evidence(contract, index, path + "." + key)}
                                   for key in row}}
            for index, row in enumerate(rows)}}
    projected.pop("result_ref", None)
    return projected
