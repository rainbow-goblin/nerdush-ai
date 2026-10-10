"""Resolve selected evidence for display without choosing or querying any data."""

from __future__ import annotations


def selected_row_references(draft) -> list[str]:
    """A selection-level fact selects that same retained result, not its preview.

    Scalar row facts can answer a count/measurement question without a redundant
    table. Selection metadata such as facts.selected_rows instead describes a
    record set; citing it must preserve access to those records. Intermediates
    which the answer did not reference are never attached automatically.
    """
    return list(dict.fromkeys([
        *draft.presentation.result_refs,
        *(fact.result_ref for fact in draft.content.facts if fact.key.startswith("facts.")),
    ]))


def selected_rows_visible(presentation, result: dict) -> bool:
    """Hide selected rows only in favour of an explicitly selected real summary.

    include_rows=false alone is insufficient: prose or a count is not a view of
    the record evidence. Empty/unselected summaries cannot suppress the records.
    This rule applies to every source and presentation purpose.
    """
    return presentation.include_rows or not any(
        result.get("summaries", {}).get(name)
        for name in presentation.summary_columns
    )
