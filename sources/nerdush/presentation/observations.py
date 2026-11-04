"""Render acquisition metadata using YAML forms, without asking the model to notice it."""

from __future__ import annotations

from nerdush.observations.adapters import resolve_origin
from nerdush.observations.lineage import row_evidence, selected_evidence
from nerdush.presentation.records import record_view


def observation_notes(result, formats, language, *, diagnosis=False):
    """Group repeated metadata and show exceptions compactly outside data columns."""
    contract = result.get("observations", {})
    groups = contract.get("groups", {})
    used = selected_evidence(contract, len(result.get("rows", [])), rows=result.get('rows', []))
    notes, stale, unknown_sources = [], {}, set()
    if result.get("selection_reuse"):
        notes.append(formats.label("observations.previous_selection", language))
    selection = contract.get("selection", {})
    matched, selected = selection.get("matched_rows"), selection.get("selected_rows")
    if selection.get("unknown_filter_inputs") and (diagnosis or formats.observation_display.get("show_source_diagnostics", False)):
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
    detailed = diagnosis or formats.observation_display.get("show_source_diagnostics", False)
    for index, row in enumerate(record_view(result.get("rows", []), result.get("column_semantics", {}))[0]):
        override = contract.get("row_overrides", {}).get(str(index), {})
        target = row.get(
            "host", row.get("host_name", row.get("target", row.get("name", "")))
        )
        check = row.get('service', row.get('check'))
        if target and isinstance(check, str) and check:
            target = formats.render('observations.check_target', target=target, check=check)
        for key in row_evidence(contract, index, result.get('rows', [])[index]):
            if target:
                targets.setdefault(key, set()).add(str(target))
        for cell in override.get("cells", {}).values():
            if cell.get("availability") == "source_failed":
                notes.append(
                    formats.render(
                        "observations.failure",
                        source=str(target or result.get("source", "")),
                        label=formats.label("observations.source_failed", language),
                        reason=(cell.get("reason") or "") if detailed else "",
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
                    reason=(origin.reason or "") if detailed else "",
                )
            )
        elif status == "stale":
            for target in (targets.get(key) or {""}) if detailed else {""}:
                stale.setdefault((origin.source, target), []).append(age)
        elif status == "unknown" and formats.observation_display.get(
            "show_unknown_age", True
        ):
            unknown_sources.add(origin.source)
        if origin.acquisition == "cache":
            notes.append(
                formats.render(
                    "observations.note",
                    source=origin.source,
                    text=formats.label("observations.cached", language),
                )
            )
    if unknown_sources:
        notes.append(
            formats.render(
                "observations.note",
                source=", ".join(sorted(unknown_sources)),
                text=formats.label("observations.unknown_age", language),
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

