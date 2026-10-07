"""Render acquisition metadata using YAML forms, without asking the model to notice it."""

from __future__ import annotations

from nerdush.observations.adapters import resolve_origin


def observation_notes(result, formats, language):
    """Group repeated metadata and show exceptions compactly outside data columns."""
    contract = result.get("observations", {})
    groups = contract.get("groups", {})
    used = set(contract.get("default_evidence_ids", []))
    row_ids = {
        ref
        for override in contract.get("row_overrides", {}).values()
        for ref in override.get("evidence_ids", [])
    }
    # Row-specific check times replace the unknown group when every row has one.
    if result.get("rows") and all(
        contract.get("row_overrides", {}).get(str(index), {}).get("evidence_ids")
        for index in range(len(result["rows"]))
    ):
        used = row_ids
    else:
        used.update(row_ids)
    used.update(
        key
        for key, value in groups.items()
        if value.get("availability") == "source_failed"
    )
    notes, stale = [], {}
    if result.get("selection_reuse"):
        notes.append(formats.label("observations.previous_selection", language))
    selection = contract.get("selection", {})
    matched, selected = selection.get("matched_rows"), selection.get("selected_rows")
    if selection.get("unknown_filter_inputs"):
        notes.append(
            formats.render(
                "observations.unknown_filter",
                label=formats.label("observations.unknown_filter", language),
                count=selection["unknown_filter_inputs"],
            )
        )
    if matched is not None and selected is not None and matched != selected:
        notes.append(
            formats.render(
                "observations.selection",
                matched_label=formats.label("observations.matched", language),
                selected_label=formats.label("observations.selected", language),
                matched=matched,
                selected=selected,
            )
        )
    targets = {}
    for index, row in enumerate(result.get("rows", [])):
        override = contract.get("row_overrides", {}).get(str(index), {})
        target = row.get(
            "host", row.get("host_name", row.get("target", row.get("name", "")))
        )
        for key in override.get(
            "evidence_ids", contract.get("default_evidence_ids", [])
        ):
            if target:
                targets.setdefault(key, set()).add(str(target))
        for cell in override.get("cells", {}).values():
            if cell.get("availability") == "source_failed":
                notes.append(
                    formats.render(
                        "observations.failure",
                        source=str(target or result.get("source", "")),
                        label=formats.label("observations.source_failed", language),
                        reason=cell.get("reason") or "",
                    )
                )
    for key in sorted(used):
        if key not in groups:
            continue
        origin = resolve_origin(groups, key)
        status, age = origin.freshness()
        if origin.availability == "source_failed":
            notes.append(
                formats.render(
                    "observations.failure",
                    source=origin.source,
                    label=formats.label("observations.source_failed", language),
                    reason=origin.reason or "",
                )
            )
        elif status == "stale":
            for target in targets.get(key) or {""}:
                stale.setdefault((origin.source, target), []).append(age)
        elif status == "unknown" and formats.observation_display.get(
            "show_unknown_age", True
        ):
            notes.append(
                formats.render(
                    "observations.note",
                    source=origin.source,
                    text=formats.label("observations.unknown_age", language),
                )
            )
        if origin.acquisition == "cache":
            notes.append(
                formats.render(
                    "observations.note",
                    source=origin.source,
                    text=formats.label("observations.cached", language),
                )
            )
    for (source, target), ages in stale.items():
        notes.append(
            formats.render(
                "observations.target_stale" if target else "observations.stale",
                source=source,
                target=target,
                label=formats.label("observations.stale", language),
                age=formats.age(int(max(ages))),
            )
        )
    return list(dict.fromkeys(notes))
