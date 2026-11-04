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
    formats = default_message_formats()
    assert observation_notes(result, formats, "en") == []
    enabled = formats.model_copy(update={
        "observation_display": {**formats.observation_display, "show_unknown_age": True}})
    notes = observation_notes(result, enabled, "en")
    assert len(notes) == 1
    assert "check_mk" in notes[0] and "classification" in notes[0]
    assert "unknown" in notes[0]


def test_predicate_counters_are_retained_but_displayed_only_during_diagnosis():
    result={'rows':[], 'observations':{'groups':{},'selection':{'unknown_filter_inputs':41}}}
    formats=default_message_formats()
    assert observation_notes(result,formats,'en')==[]
    assert '41' in ' '.join(observation_notes(result,formats,'en',diagnosis=True))
    assert result['observations']['selection']['unknown_filter_inputs']==41


def test_stale_notice_identifies_the_check_instead_of_only_its_host():
    from datetime import UTC, datetime, timedelta
    from nerdush.observations.adapters import normalize_result
    from nerdush.observations.records import ObservationSettings
    now = datetime.now(UTC)
    result = normalize_result({'source': 'livestatus', 'rows': [
        {'host': 'alpha', 'service': 'Agent', 'last_check': now.timestamp() - 10},
        {'host': 'alpha', 'service': 'Inventory', 'last_check': (now - timedelta(hours=13)).timestamp()}]},
        ObservationSettings(freshness_max_age_seconds={'livestatus': 300}))
    notes = ' '.join(observation_notes(result, default_message_formats(), 'en', diagnosis=True))
    assert 'alpha / Inventory' in notes and 'alpha / Agent' not in notes
