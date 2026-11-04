"""Merge captured observations by resolved identity before evaluating LQL.

The row/column lineage implementation is migrated from the earlier query
facade. This module adds nested field merging and keeps conflicting values as
evidence instead of silently replacing them. It performs no source I/O.
"""

from __future__ import annotations

from collections import Counter
from copy import deepcopy

from nerdush.observations.adapters import compose_observations, normalize_result
from nerdush.observations.lineage import inherited_evidence


def nest_fields(row: dict) -> dict:
    """Restore logical dotted paths supplied by a collector into nested records."""
    result = {}
    for path, value in row.items():
        owner = result
        parts = path.split(".")
        for part in parts[:-1]:
            child = owner.setdefault(part, {})
            if not isinstance(child, dict):
                child = owner[part] = {}
            owner = child
        owner[parts[-1]] = deepcopy(value)
    return result


def leaves(value: dict, prefix: str = ""):
    """Enumerate exact leaf paths without expanding list-valued observations."""
    for key, item in value.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(item, dict) and set(item) != {"decimal"} and item:
            yield from leaves(item, path)
        else:
            yield path, item


def get_path(row: dict, path: str):
    """Read a logical field, preserving unknown values and scalar boundaries."""
    value = row
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def set_path(row: dict, path: str, value) -> None:
    """Fill one field without discarding sibling facts from the same record."""
    owner = row
    parts = path.split(".")
    for part in parts[:-1]:
        child = owner.setdefault(part, {})
        if not isinstance(child, dict):
            child = owner[part] = {}
        owner = child
    owner[parts[-1]] = deepcopy(value)


def evidence_for(result: dict, row: int, path: str) -> list[str]:
    """Resolve per-cell provenance with the compact row/default inheritance."""
    return inherited_evidence(result.get("observations", {}), row, path)


def cell_freshness(result: dict, row: int, path: str) -> str:
    """Use source observation times, never the time at which data was merged."""
    by_evidence = result.get("observations", {}).get("assessments", {}).get("by_evidence", {})
    values = {by_evidence.get(reference, {}).get("freshness", "unknown")
              for reference in evidence_for(result, row, path)}
    return next(iter(values)) if len(values) == 1 else "mixed" if values else "unknown"


def merge_sources(inputs: list[dict], identities: dict[tuple[int, int], object], issues: list[dict]) -> dict:
    """Combine only verified keys, retaining ambiguity, conflicts and cell origins."""
    inputs = [normalize_result(item) for item in inputs]
    rows, lineage, origins, positions = [], [], [], {}
    duplicated = set()
    for source_index, source in enumerate(inputs):
        counts = Counter(identities.get((source_index, row_index))
                         for row_index in range(len(source.get("rows", []))))
        for identity, count in counts.items():
            if identity is not None and count > 1:
                duplicated.add(identity)
                issues.append({"source": source.get("source"), "stage": "merge",
                               "code": "ambiguous_identity", "message": "Duplicate identity in one source",
                               "identity": identity})
    for source_index, source in enumerate(inputs):
        for row_index, raw in enumerate(source.get("rows", [])):
            row = nest_fields(raw)
            identity = identities.get((source_index, row_index))
            if identity in duplicated:
                identity = None
            if identity is None or identity not in positions:
                if identity is not None:
                    positions[identity] = len(rows)
                rows.append(row)
                lineage.append([(source_index, row_index)])
                origins.append({path: (source_index, row_index) for path, _ in leaves(row)})
                continue
            index = positions[identity]
            lineage[index].append((source_index, row_index))
            for path, value in leaves(row):
                previous = get_path(rows[index], path)
                if previous is None and value is not None:
                    set_path(rows[index], path, value)
                    origins[index][path] = (source_index, row_index)
                elif value is not None and previous == value:
                    # A successful new measurement may report the same value.
                    # Equality must not pin its lineage to an old cached read.
                    old_source, old_row = origins[index][path]
                    if (cell_freshness(source, row_index, path) == 'fresh'
                            and cell_freshness(inputs[old_source], old_row, path) in {'stale', 'unknown'}):
                        origins[index][path] = (source_index, row_index)
                elif previous is not None and value is not None and previous != value:
                    old_source, old_row = origins[index][path]
                    old_freshness = cell_freshness(inputs[old_source], old_row, path)
                    new_freshness = cell_freshness(source, row_index, path)
                    issues.append({"source": source.get("source"), "stage": "merge",
                                   "code": "conflicting_observations", "message": "Sources report different values",
                                   "identity": identity, "path": path,
                                   "observations": [
                                       {"value": previous, "evidence_ids": evidence_for(inputs[old_source], old_row, path)},
                                       {"value": value, "evidence_ids": evidence_for(source, row_index, path)}]})
                    if new_freshness == "fresh" and old_freshness in {"stale", "unknown"}:
                        set_path(rows[index], path, value)
                        origins[index][path] = (source_index, row_index)
    merged = compose_observations({"rows": rows, "source": "infrastructure", "issues": issues,
                                   "query_complete": bool(inputs) and not duplicated,
                                   "source_dependencies": sorted({name for item in inputs for name in
                                       item.get("source_dependencies", [item.get("source")]) if name})},
                                  inputs, lineage)
    for index, paths in enumerate(origins):
        override = merged["observations"]["row_overrides"].setdefault(str(index), {})
        cells = override.setdefault("cells", {})
        for path, (source_index, source_row) in paths.items():
            cells.setdefault(path, {})["evidence_ids"] = evidence_for(inputs[source_index], source_row, path)
    merged["_input_lineage"] = lineage
    merged["identity_resolutions"] = [dict(item, source=source.get("source"))
                                      for source in inputs for item in source.get("identity_resolutions", [])]
    return merged
