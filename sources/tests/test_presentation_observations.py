"""Observation metadata should stay truthful without repeating one warning per source."""

from nerdush.message_formats import default_message_formats
from nerdush.observations.records import Origin
from nerdush.presentation.observations import observation_notes


def test_unknown_age_sources_share_one_compact_note():
    first = Origin("first", "check_mk", "2026-10-14T00:00:00+00:00")
    second = Origin("second", "classification", "2026-10-14T00:00:00+00:00")
    result = {
        "rows": [{"host": "pve1"}],
        "observations": {
            "groups": {"first": first.as_dict(), "second": second.as_dict()},
            "default_evidence_ids": ["first", "second"],
            "row_overrides": {},
            "selection": {},
        },
    }
    notes = observation_notes(result, default_message_formats(), "en")
    assert len(notes) == 1
    assert "check_mk" in notes[0] and "classification" in notes[0]
    assert "unknown" in notes[0]
