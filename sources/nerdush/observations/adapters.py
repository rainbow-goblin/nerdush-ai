"""Adapt active tools without changing their row schemas or original values."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

from .lineage import cell_evidence, expression_paths
from .records import ObservationSettings, Origin, ValueObservation, timestamp

SCHEMA = "nerdush-observations/v1"


def resolve_origin(groups: dict, key: str) -> Origin:
    """Expand a row's exceptional check time against its shared read metadata."""
    value = groups[key]
    if "parent_evidence_id" in value:
        parent = resolve_origin(groups, value["parent_evidence_id"])
        return replace(
            parent, evidence_id=key, source_observed_at=value["source_observed_at"],
            freshness_max_age_seconds=value.get("freshness_max_age_seconds", parent.freshness_max_age_seconds)
        )
    return Origin(**value)


def assess_groups(groups: dict) -> dict:
    """Expose a time-stamped freshness assessment; readers can recompute it later."""
    evaluated_at = datetime.now(UTC)
    assessed = {}
    for key in groups:
        freshness, age = resolve_origin(groups, key).freshness(evaluated_at)
        assessed[key] = {
            "freshness": freshness,
            "age_seconds": age,
        }
    return {"evaluated_at": evaluated_at.isoformat(), "by_evidence": assessed}


def normalize_result(result: dict, policy: ObservationSettings | None = None) -> dict:
    """Attach compact shared provenance, row check times, gaps and selection coverage."""
    if result.get("observations", {}).get("schema") == SCHEMA:
        return result
    policy = policy or ObservationSettings()
    now = datetime.now(UTC).isoformat()
    source = result.get("source", "topology")
    cache = result.get("static_cache") or result.get("live_cache") or {}
    origin = Origin(
        evidence_id="obs:" + uuid4().hex,
        source=source,
        attempted_at=timestamp(result.get("attempted_at")) or now,
        collected_at=None
        if result.get("error")
        else timestamp(result.get("collected_at") or result.get("observed_at")) or now,
        # A snapshot publish/read time cannot establish the age of inventory facts.
        source_observed_at=timestamp(result.get("source_observed_at")),
        acquisition="resident"
        if source == "topology"
        else "cache"
        if cache
        else "direct",
        cache_ttl_seconds=cache.get("ttl_seconds"),
        freshness_max_age_seconds=policy.freshness_max_age_seconds.get(source),
        availability="source_failed" if result.get("error") else "present",
        reason=str(result["error"]) if result.get("error") else None,
    )
    groups = {origin.evidence_id: origin.as_dict()}
    defaults = [origin.evidence_id]
    overrides, times = {}, {}
    rows = result.get("rows", [])
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        override = {}
        checked = timestamp(row.get("source_observed_at")) or (
            timestamp(row.get("last_check")) if source == "livestatus" else None
        )
        if checked:
            command = str(row.get("check_command") or "").split("!", 1)[0]
            tolerances = policy.source_command_max_age_seconds.get(source, {})
            tolerance = tolerances.get(command, origin.freshness_max_age_seconds)
            characteristic = (checked, tolerance)
            if characteristic not in times:
                reference = "obs:" + uuid4().hex
                groups[reference] = {
                    "parent_evidence_id": origin.evidence_id,
                    "source_observed_at": checked,
                    **({"freshness_max_age_seconds": tolerance} if command in tolerances else {}),
                }
                times[characteristic] = reference
            override["evidence_ids"] = [times[characteristic]]
        missing = {
            key: {"availability": "unknown"}
            for key, value in row.items()
            if value is None
        }
        # Explicit leaf/gap records, including future SSH outcomes, carry their
        # availability independently of whether the source read itself succeeded.
        if "path" in row and "value" in row:
            availability = row.get("availability")
            if availability in {
                "unknown",
                "not_requested",
                "source_failed",
                "not_applicable",
                "absent_by_state",
                "truncated",
            }:
                missing["value"] = {
                    "availability": availability,
                    "reason": row.get("reason"),
                }
        if missing:
            override["cells"] = missing
        if override:
            overrides[str(index)] = override
    # Failed sibling reads remain evidence even when another source supplied rows.
    for issue in result.get("issues", []):
        if isinstance(issue, dict) and issue.get("error"):
            failure = replace(
                origin,
                evidence_id="obs:" + uuid4().hex,
                source=str(issue.get("source", source)),
                availability="source_failed",
                reason=str(issue["error"]),
                source_observed_at=None,
                collected_at=None,
            )
            groups[failure.evidence_id] = failure.as_dict()
    coverage = result.get("coverage", {})
    limited = bool(
        result.get("selection_limited")
        or result.get("input_selection_limited")
        or coverage.get("selection") == "limited"
    )
    observations = {
        "schema": SCHEMA,
        "groups": groups,
        "default_evidence_ids": defaults,
        "assessments": assess_groups(groups),
        "row_overrides": overrides,
        "columns": {
            key: {
                "path": path,
                "unit": result.get("column_units", {}).get(
                    key,
                    "bytes" if path.endswith("_bytes") and " " not in path else None,
                ),
            }
            for key, path in result.get("column_paths", {}).items()
        },
        "selection": {
            "selected_rows": len(rows),
            "matched_inputs": coverage.get("matched"),
            "matched_rows": result.get(
                "matched_row_count", None if limited else len(rows)
            ),
            "selection_limited": limited,
            "query_complete": result.get("query_complete") is True,
            "predicate_coverage_complete": coverage.get("unknown_filters", 0) == 0,
            "unknown_filter_inputs": coverage.get("unknown_filters", 0),
        },
    }
    return {**result, "observations": observations}


def observe_value(result: dict, row_index: int, key: str) -> ValueObservation:
    """Resolve a scalar against the contract without mistaking an unselected field for absence."""
    result = normalize_result(result)
    contract = result["observations"]
    rows = result.get("rows", [])
    row = rows[row_index] if 0 <= row_index < len(rows) else {}
    override = contract["row_overrides"].get(str(row_index), {})
    cell = override.get("cells", {}).get(key, {})
    column = contract.get("columns", {}).get(key, {})
    availability = cell.get(
        "availability",
        "present"
        if key in row and row[key] is not None
        else "unknown"
        if key in row
        else "not_requested",
    )
    if result.get("error"):
        availability = "source_failed"
    return ValueObservation(
        target=str(
            row.get(
                "target", row.get("host", row.get("host_name", row.get("name", "")))
            )
        ),
        path=row["path"]
        if key == "value" and "path" in row
        else column.get("path", key),
        value=row.get(key),
        unit=row.get("unit")
        if key == "value" and "path" in row
        else column.get("unit"),
        availability=availability,
        reason=cell.get("reason") or result.get("error"),
        evidence_ids=tuple(
            cell.get(
                "evidence_ids",
                override.get("evidence_ids", contract["default_evidence_ids"]),
            )
        ),
    )


def preview_observations(result: dict, start: int, count: int) -> dict:
    """Bound row exceptions to the delivered preview, retaining full selection counts."""
    # Identity anchors remain in the full retained result. They are not a
    # default model/user-facing column or an unbounded preview payload.
    if any(key in result for key in ("entity_references", "graph_entity_references", "entity_locators")):
        result = {key: value for key, value in result.items()
                  if key not in {"entity_references", "graph_entity_references", "entity_locators"}}
    observations = result.get("observations")
    if not observations:
        return result
    overrides = {
        str(int(key) - start): value
        for key, value in observations["row_overrides"].items()
        if start <= int(key) < start + count
    }
    selected_ids = set(observations["default_evidence_ids"])
    selected_ids.update(
        ref for value in overrides.values() for ref in value.get("evidence_ids", [])
    )
    selected_ids.update(ref for value in overrides.values() for cell in value.get("cells", {}).values()
                        for ref in cell.get("evidence_ids", []))
    selected_ids.update(observations.get("selection", {}).get("evidence_ids", []))
    selected_ids.update(
        key
        for key, value in observations["groups"].items()
        if value.get("availability") == "source_failed"
    )
    pending = list(selected_ids)
    while pending:
        parent = observations["groups"].get(pending.pop(), {}).get("parent_evidence_id")
        if parent and parent not in selected_ids:
            selected_ids.add(parent)
            pending.append(parent)
    return {
        **result,
        "observations": {
            **observations,
            "row_overrides": overrides,
            "groups": {
                key: value
                for key, value in observations["groups"].items()
                if key in selected_ids
            },
            "assessments": assess_groups(
                {
                    key: value
                    for key, value in observations["groups"].items()
                    if key in selected_ids
                }
            ),
            "preview_rows": count,
            "preview_offset": start,
        },
    }


def compose_observations(
    result: dict, inputs: list[dict], lineage: list[list[tuple[int, int]]]
) -> dict:
    """Carry source check times through local filters, aliases, joins and aggregates."""
    dependencies = result.pop("_column_dependencies", {})
    sources = [normalize_result(original)["observations"] for original in inputs]
    groups = {
        key: value for contract in sources for key, value in contract["groups"].items()
    }
    defaults = list(
        dict.fromkeys(
            ref for contract in sources for ref in contract["default_evidence_ids"]
        )
    )
    normalized = normalize_result(result)
    overrides = {}
    for index, (row, members) in enumerate(zip(result["rows"], lineage, strict=True)):
        refs, by_input = [], {}
        for source_index, source_row in members:
            contract = sources[source_index]
            member_refs = (
                contract["row_overrides"]
                .get(str(source_row), {})
                .get("evidence_ids", contract["default_evidence_ids"])
            )
            refs.extend(member_refs)
            by_input.setdefault(source_index, []).extend(member_refs)
        override = {"evidence_ids": list(dict.fromkeys(refs)) or defaults}
        missing = {
            key: {"availability": "unknown"}
            for key, value in row.items()
            if value is None
        }
        projected_paths = result.get("column_paths") or {key: key for key in row}
        for key, path in projected_paths.items():
            # Compiled operands preserve arithmetic, aggregate and conditional
            # dependencies. Prefix inheritance also handles a fetched container
            # that was expanded into individual leaves by a source merge.
            paths = dependencies.get(key, expression_paths(path))
            cell_refs = []
            for operand in paths:
                side, separator, local_path = operand.partition(".")
                sided = len(inputs) == 2 and separator and side in {"left", "right"}
                for source_index, source_row in members:
                    if sided and source_index != (0 if side == "left" else 1):
                        continue
                    references = cell_evidence(sources[source_index], source_row,
                                               local_path if sided else operand)
                    if references:
                        cell_refs.extend(references)
                    elif sided:
                        cell_refs.extend(by_input.get(source_index, sources[source_index]["default_evidence_ids"]))
            if cell_refs:
                missing.setdefault(key, {})["evidence_ids"] = list(dict.fromkeys(cell_refs))
        if missing:
            override["cells"] = missing
        overrides[str(index)] = override
    return {
        **normalized,
        "observations": {
            **normalized["observations"],
            "groups": groups,
            "assessments": assess_groups(groups),
            "default_evidence_ids": defaults,
            "row_overrides": overrides,
        },
    }
