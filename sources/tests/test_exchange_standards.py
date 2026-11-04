"""Shared YAML schemas preserve evidence and normalize usable model answers."""

from copy import deepcopy
from pathlib import Path

import pytest
import yaml
from nerdush.standards import load_standard

STANDARD = Path(__file__).parents[1] / "YAML/standards/interface.yml"


def configured_defaults():
    """Supply explicit test configuration, rather than loader-owned fallbacks."""
    return {
        "answer": {
            "presentation": {"kind": "auto", "purpose": "overview", "delivery": "page",
                             "language": "", "include_rows": True, "show_references": False,
                             "preserve_columns": False},
            "block": {"kind": "text", "language": ""},
        },
        "request": {"freshness": "auto"},
        "web_search": {"default_max_results": 5, "default_search_depth": "basic",
                       "default_topic": "general", "default_include_answer": False},
    }


def test_schema_changes_propagate_without_python_field_lists(tmp_path):
    document = yaml.safe_load(STANDARD.read_text())
    document["schemas"]["Presentation"]["fields"]["caption"] = {"type": "string", "empty": True}
    document["enums"]["presentation_kind"].append("compact")
    document["forms"]["presentation"]["renderer_capabilities"]["compact"] = "list"
    path = tmp_path / "standard.yml"
    path.write_text(yaml.safe_dump(document))
    standard = load_standard(path, configured_defaults())
    draft = standard.normalize_answer({"content": {"paragraphs": ["Evidence"]},
                                       "presentation": {"kind": "compact", "caption": "Configured"}})
    assert draft.presentation.caption == "Configured"
    assert draft.presentation.kind == "compact"
    schema = standard.answer_model.model_json_schema()
    assert "caption" in schema["$defs"]["Presentation"]["properties"]
    assert "compact" in schema["$defs"]["Presentation"]["properties"]["kind"]["enum"]
    wire = standard.answer_transport_model.model_json_schema()
    assert "caption" in wire["$defs"]["PresentationTransport"]["properties"]
    assert "compact" in wire["$defs"]["PresentationTransport"]["properties"]["kind"]["enum"]


def test_answer_transport_is_closed_required_and_roundtrips_dynamic_maps():
    standard = load_standard(STANDARD, configured_defaults())
    draft = standard.answer_model.model_validate({"presentation": {"summary_columns": {
        "fleet": [{"key": "host", "label": "Host"}]}}, "content": {"paragraphs": ["Evidence"]}})
    wire = standard.encode_answer_transport(draft.model_dump())
    assert wire["presentation"]["summary_columns"][0]["key"] == "fleet"
    assert standard.decode_answer_transport(wire) == draft

    def closed(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            assert "default" not in node
            for value in node.values():
                closed(value)
        elif isinstance(node, list):
            for value in node:
                closed(value)
    closed(standard.answer_transport_model.model_json_schema())
    wire["presentation"]["summary_columns"].append(deepcopy(wire["presentation"]["summary_columns"][0]))
    with pytest.raises(ValueError, match="duplicate_answer_map_key"):
        standard.decode_answer_transport(wire)


def test_unknown_forms_preserve_content_and_original_diagnostics():
    standard = load_standard(STANDARD, configured_defaults())
    draft = standard.normalize_answer({
        "content": {"paragraphs": ["Keep this"], "blocks": [{"kind": "unknown", "text": "And this"}]},
        "presentation": {"kind": "unsupported", "delivery": "mail", "columns": [
            {"key": "ram", "label": "RAM", "unit": "bytes", "display_unit": "bogus"}]},
    })
    assert draft.content.paragraphs == ["Keep this"]
    assert draft.content.blocks[0].text == "And this"
    assert draft.content.blocks[0].kind == "text"
    assert draft.presentation.kind == "auto"
    assert draft.presentation.delivery == "page"
    assert draft.presentation.columns[0].display_unit is None
    assert {item.value for item in draft.diagnostics} >= {"unknown", "unsupported", "mail", "bogus"}


def test_ordinary_text_and_malformed_structure_are_recoverable():
    standard = load_standard(STANDARD, configured_defaults())
    for content in ("Hello", {"content": "Hello"}, {"content": {"text": "Hello"}}):
        assert standard.normalize_answer(content).content.paragraphs == ["Hello"]


def test_malformed_migration_metadata_cannot_discard_usable_content():
    standard = load_standard(STANDARD, configured_defaults())
    draft = standard.normalize_answer({"content": {"paragraphs": ["Keep the facts"]},
                                       "presentation": {"detail": {"unexpected": "shape"}},
                                       "diagnostics": [None, "old diagnostic"]})
    assert draft.content.paragraphs == ["Keep the facts"]
    assert draft.presentation.purpose == "overview"
    assert any(item.code == "legacy_detail" and item.value == {"unexpected": "shape"}
               for item in draft.diagnostics)


def test_truncated_structured_answer_recovers_prose_without_rendering_json():
    standard = load_standard(STANDARD, configured_defaults())
    empty = standard.normalize_answer('{"content":')
    assert empty.content.paragraphs == []
    assert any(item.code == "malformed_structured_answer" for item in empty.diagnostics)
    recovered = standard.normalize_answer('{"content":{"paragraphs":["Useful evidence"]},')
    assert recovered.content.paragraphs == ["Useful evidence"]
    assert standard.normalize_answer('{x | x > 1} is a set').content.paragraphs == ['{x | x > 1} is a set']


def test_legacy_query_is_migration_metadata_not_part_of_answer_schema():
    standard = load_standard(STANDARD, configured_defaults())
    draft = standard.normalize_answer({"content": {"paragraphs": ["Evidence"]},
                                       "presentation": {"detail": "full", "query": "GET result\nLimit: 5",
                                                        "include_rows": False}})
    assert draft.presentation.purpose == "details"
    assert draft.presentation.include_rows is False
    assert not hasattr(draft.presentation, "query")
    assert any(item.code == "legacy_query" and item.value == "GET result\nLimit: 5"
               for item in draft.diagnostics)
    assert "query" not in standard.answer_model.model_json_schema()["$defs"]["Presentation"]["properties"]


def test_default_values_are_required_from_configuration():
    with pytest.raises(ValueError, match="Missing configured standard default"):
        load_standard(STANDARD, {})
    values = configured_defaults()
    values["answer"]["presentation"]["kind"] = "table"
    standard = load_standard(STANDARD, values)
    assert standard.normalize_answer("Evidence").presentation.kind == "table"
    values["answer"]["presentation"]["kind"] = "nonexistent"
    with pytest.raises(ValueError, match="Invalid configured default"):
        load_standard(STANDARD, values)


def test_invalid_renderer_mapping_is_detected_at_load(tmp_path):
    document = yaml.safe_load(STANDARD.read_text())
    document["enums"]["presentation_kind"].append("unrenderable")
    path = tmp_path / "bad.yml"
    path.write_text(yaml.safe_dump(document))
    with pytest.raises(ValueError, match="renderer capabilities"):
        load_standard(path, configured_defaults())


def test_preview_truncation_does_not_reduce_acquisition_coverage():
    standard = load_standard(STANDARD, configured_defaults())
    result = standard.normalize_result({"rows": [{"name": "a"}], "total_rows": 100,
                                        "result_ref": "result:1", "query_complete": True})
    assert result["execution_status"] == "complete"
    assert result["coverage"]["objects"] == "complete"
    assert result["preview"]["status"] == "partial"
    assert result["preview"]["total_rows"] == 100


def test_result_normalization_preserves_compact_per_cell_lineage():
    standard = load_standard(STANDARD, configured_defaults())
    observation = {
        "groups": {"a": {"evidence_id": "a", "source": "checkmk", "attempted_at": "now",
                          "source_observed_at": "2026-10-07T12:00:00+00:00", "availability": "present"},
                   "b": {"parent_evidence_id": "a", "source_observed_at": "2026-10-07T12:01:00+00:00"}},
        "default_evidence_ids": ["a"],
        "row_overrides": {"0": {"evidence_ids": ["a"], "cells": {"state": {"evidence_ids": ["b"]}}}},
        "assessments": {"by_evidence": {"a": {"freshness": "stale"}, "b": {"freshness": "fresh"}}},
    }
    original = {"rows": [{"name": "a", "state": 0}], "query_complete": True,
                "observations": deepcopy(observation), "coverage": {"matched": 1}}
    result = standard.normalize_result(original)
    assert result["observations"] == observation
    assert original["observations"] == observation
    assert result["freshness"]["status"] == "mixed"
    assert result["coverage"]["matched"] == 1
    assert set(result['freshness']['by_evidence']) == {'a', 'b'}
    # Once every returned column explicitly uses the new observation, the old
    # retained origin is no longer evidence of this selection's freshness.
    original['observations']['row_overrides']['0']['cells']['name'] = {'evidence_ids': ['b']}
    refreshed = standard.normalize_result(original)
    assert refreshed['freshness']['status'] == 'fresh'
    assert 'a' in refreshed['observations']['groups']


def test_failed_source_cannot_establish_absence():
    standard = load_standard(STANDARD, configured_defaults())
    result = standard.normalize_result({"rows": [], "source": "ssh", "error": "timeout", "query_complete": False})
    assert result["availability"] == "source_failed"
    assert result["execution_status"] == "failed"
    assert result["coverage"]["objects"] == "unknown"


def test_runtime_failure_before_acquisition_is_not_a_failed_data_source():
    standard = load_standard(STANDARD, configured_defaults())
    result = standard.normalize_result({"error": "model_tool_budget_reached",
                                        "detail": "query budget exhausted before a source call"})
    assert result["availability"] == "unknown"
    assert result["execution_status"] == "failed"
    assert result["coverage"]["objects"] == "unknown"
    assert result["source_attempts"] == []
    assert result["issues"][0]["message"] == "query budget exhausted before a source call"


def test_graph_field_counters_are_retained_and_assessed_beyond_preview():
    standard = load_standard(STANDARD, configured_defaults())
    result = standard.normalize_result({
        "rows": [{"name": "a", "cpu": 4}], "total_rows": 100,
        "query_complete": True,
        "coverage": {"inputs": 120, "matched": 100, "unknown_filters": 0,
                     "fields": {"name": {"known": 120, "unknown": 0}, "cpu": {"known": 110, "unknown": 10}},
                     "matched_fields": {"name": {"known": 100, "unknown": 0}, "cpu": {"known": 90, "unknown": 10}},
                     "statistics": {}},
    })
    assert result["coverage"]["fields"] == "partial"
    assert result["coverage"]["missing_fields"] == ["cpu"]
    assert result["coverage"]["field_counts"]["cpu"]["unknown"] == 10
    assert result["coverage"]["matched_field_counts"]["cpu"]["unknown"] == 10
    assert result["preview"]["status"] == "partial"


def test_empty_selection_null_aggregate_has_complete_input_coverage():
    standard = load_standard(STANDARD, configured_defaults())
    result = standard.normalize_result({
        "rows": [{"total": None}], "query_complete": True,
        "coverage": {"inputs": 0, "matched": 0, "unknown_filters": 0,
                     "fields": {}, "matched_fields": {}, "statistics": {"total": {"known": 0, "unknown": 0}}},
    })
    assert result["execution_status"] == "complete"
    assert result["coverage"]["fields"] == "complete"
    assert result["coverage"]["missing_fields"] == []
    assert result["rows"] == [{"total": None}]

