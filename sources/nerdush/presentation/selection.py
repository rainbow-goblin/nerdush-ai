"""Resolve selected evidence for display without choosing or querying any data."""

from __future__ import annotations


def selected_row_references(draft) -> list[str]:
    """Return only the row selections explicitly declared by the model or action.

    Fact references keep their provenance without implicitly selecting a table.
    Complete retained rows remain accessible through the result reference.
    """
    return list(dict.fromkeys(draft.presentation.result_refs))
