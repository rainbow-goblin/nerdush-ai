"""Current action catalogue compilation and Stanza slot extraction contracts."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from nerdush.config import NlpRoutingSettings
from nerdush.routing import NlpRouter
from nerdush.routing.action_dsl import ActionDefinitionError
from nerdush.routing.linguistic_backend import AnalysisDocument, AnalyzedToken
from nerdush.routing.nlp_compile import compile_action_catalog


# Set up the test scenario for monitoring action.
def _monitoring_action() -> dict:
    return {
        "schema": "nerdush-action/v2",
        "action_id": "monitoring_summary",
        "priority": 80,
        "composable": True,
        "slots": {},
        "steps": [
            {
                "id": "collect",
                "type": "tool",
                "tool": "query_infrastructure",
                "arguments": {"operation": "monitoring_overview", "view": "summary"},
            },
            {
                "id": "render",
                "type": "renderer",
                "renderer": "monitoring_summary_table_v1",
                "arguments": {
                    "data": "$steps.collect.result",
                    "language": "$context.language",
                },
            },
        ],
        "result": {"source": "$steps.render.output", "allow_llm": False},
        "limits": {"max_tool_calls": 1, "timeout_seconds": 10},
    }


# Provide a test double for analysis.
def _fake_analysis(text: str) -> AnalysisDocument:
    words = text.split()
    return AnalysisDocument(
        language="en",
        text=text,
        normalized_text=text,
        backend="test",
        model="test",
        processors="test",
        tokens=tuple(
            AnalyzedToken(
                item,
                item.lower(),
                "NOUN",
                head=0 if index == 0 else 1,
                deprel="root" if index == 0 else "dep",
            )
            for index, item in enumerate(words)
        ),
    )


# Write catalog fixture.
def _write_catalog_fixture(
    root: Path, *, languages: set[str]
) -> tuple[Path, Path, Path]:
    actions = root / "actions"
    datasets = root / "datasets"
    actions.mkdir()
    (root / "tool-catalog.yml").write_text(
        yaml.safe_dump(
            {
                "schema": "nerdush-action-tool-catalog/v1",
                "tools": {
                    "query_infrastructure": {
                        "arguments": {"operation": {"required": True}, "query": {}}
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (actions / "host_status.yml").write_text(
        yaml.safe_dump(
            {
                "schema": "nerdush-action/v2",
                "action_id": "host_status",
                "priority": 90,
                "composable": True,
                "slots": {
                    "host": {"type": "asset_ref", "required": True, "max_tokens": 2}
                },
                "steps": [
                    {
                        "id": "query",
                        "type": "tool",
                        "tool": "query_infrastructure",
                        "arguments": {"operation": "search", "query": "$slots.host"},
                    },
                    {
                        "id": "render",
                        "type": "renderer",
                        "renderer": "json_pretty",
                        "arguments": {"data": "$steps.query"},
                    },
                ],
                "result": {"source": "$steps.render.output"},
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    for language in languages:
        folder = datasets / language
        folder.mkdir(parents=True)
        (folder / "host_status.yml").write_text(
            yaml.safe_dump(
                {
                    "schema": "nerdush-intent-dataset/v2",
                    "action_id": "host_status",
                    "language": language,
                    "phrases": ["Show status of {host}"],
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
    return actions, datasets, root / "tool-catalog.yml"


# Regression case: action compiler preserves typed slot alignment.
def test_action_compiler_preserves_typed_slot_alignment(
    tmp_path: Path, monkeypatch
) -> None:
    actions, datasets, tools = _write_catalog_fixture(tmp_path, languages={"en"})

    # Provide a test double for doc.
    def fake_doc(_language, _backends, text: str, **_kwargs):
        return _fake_analysis(text)

    monkeypatch.setattr("nerdush.routing.nlp_compile._backend_for", fake_doc)
    settings = NlpRoutingSettings(supported_languages={"en"}, rules_version="v2")
    output = tmp_path / "compiled" / "actions.yml"
    report = tmp_path / "compiled" / "report.json"

    compiled = compile_action_catalog(
        datasets,
        actions,
        output,
        tool_catalog_file=tools,
        report_file=report,
        settings=settings,
    )

    rule = compiled["rules"][0]
    assert rule["destination"] == "deterministic_action"
    assert rule["action_id"] == "host_status"
    assert rule["source"] == "manual"
    assert rule["source_priority"] == 1000
    assert rule["phrase_set"] == "default"
    assert rule["slot_bindings"]["host"] == {
        "pattern_index": 3,
        "type": "asset_ref",
        "required": True,
        "max_tokens": 2,
    }
    assert rule["pattern"][3] == {"IS_PUNCT": False, "OP": "{1,2}"}
    assert json.loads(report.read_text(encoding="utf-8"))["rules"] == 1


# Regression case: action compiler requires same action file for every language.
def test_action_compiler_requires_same_action_file_for_every_language(
    tmp_path: Path, monkeypatch
) -> None:
    actions, datasets, tools = _write_catalog_fixture(tmp_path, languages={"en"})
    monkeypatch.setattr(
        "nerdush.routing.nlp_compile._backend_for",
        lambda _language, _backends, text, **_kwargs: _fake_analysis(text),
    )

    with pytest.raises(ActionDefinitionError, match="missing language datasets: ru"):
        compile_action_catalog(
            datasets,
            actions,
            tmp_path / "actions.yml",
            tool_catalog_file=tools,
            settings=NlpRoutingSettings(
                supported_languages={"en", "ru"}, rules_version="v2"
            ),
        )


# Regression case: action definition rejects unknown constant tool enum.
def test_action_definition_rejects_unknown_constant_tool_enum(tmp_path: Path) -> None:
    actions, _datasets, tools = _write_catalog_fixture(tmp_path, languages={"en"})
    catalog = yaml.safe_load(tools.read_text(encoding="utf-8"))
    catalog["tools"]["query_infrastructure"]["arguments"]["operation"]["enum"] = [
        "search"
    ]
    tools.write_text(yaml.safe_dump(catalog), encoding="utf-8")
    action_file = actions / "host_status.yml"
    action = yaml.safe_load(action_file.read_text(encoding="utf-8"))
    action["steps"][0]["arguments"]["operation"] = "unsupported"
    action_file.write_text(yaml.safe_dump(action), encoding="utf-8")

    with pytest.raises(ActionDefinitionError, match="unsupported value"):
        compile_action_catalog(
            tmp_path / "datasets",
            actions,
            tmp_path / "actions.yml",
            tool_catalog_file=tools,
            settings=NlpRoutingSettings(supported_languages={"en"}, rules_version="v2"),
        )


# Regression case: router extracts slot from stanza ud frame.
def test_router_extracts_slot_from_stanza_ud_frame(tmp_path: Path, monkeypatch) -> None:
    compiled = tmp_path / "actions.yml"
    compiled.write_text(
        yaml.safe_dump(
            {
                "schema": "nerdush-action-catalog/v2",
                "rules_version": "v2",
                "compiler": {
                    "matcher_mode": "grammar_v5",
                    "grammar_frame_schema": "nerdush-ud-grammar-frame/v5",
                },
                "actions": [_monitoring_action() | {"action_id": "host_status"}],
                "rules": [
                    {
                        "rule_id": "host_status:en:1",
                        "path_id": "host_status",
                        "action_id": "host_status",
                        "destination": "deterministic_action",
                        "language": "en",
                        "priority": 90,
                        "pattern": [
                            {"LOWER": "show"},
                            {"LOWER": "status"},
                            {"LOWER": "of"},
                            {"IS_PUNCT": False, "OP": "{1,2}"},
                        ],
                        "slot_bindings": {
                            "host": {"pattern_index": 3, "type": "asset_ref"}
                        },
                        "grammar_frame": {
                            "schema": "nerdush-ud-grammar-frame/v5",
                            "standard": "universal-dependencies-v2",
                            "language": "en",
                            "lexical_anchor_count": 1,
                            "semantic_anchor_count": 1,
                            "expected_polarity": "positive",
                            "reject_unmatched_predicates": True,
                            "reject_unmatched_content": True,
                            "match_scope": "full_clause",
                            "nodes": [
                                {
                                    "id": "n0",
                                    "kind": "token",
                                    "lemma": "show",
                                    "lower": "show",
                                    "upos": "VERB",
                                    "semantic": True,
                                    "head": None,
                                    "deprel": "root",
                                    "required": True,
                                },
                                {
                                    "id": "n1",
                                    "kind": "slot",
                                    "slot": "host",
                                    "slot_type": "asset_ref",
                                    "attachment_policy": "component",
                                    "head": "n0",
                                    "deprel": "obj",
                                    "required": True,
                                    "max_tokens": 1,
                                },
                            ],
                        },
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    router = NlpRouter(
        NlpRoutingSettings(supported_languages={"en"}, rules_version="v2"),
        compiled_rules_file=compiled,
        slot_validators={"asset_ref": AsyncMock(return_value=True)},
        asset_reference_resolver=AsyncMock(
            return_value={
                "status": "matched",
                "references": [
                    {"status": "unique", "start": 15, "end": 20, "text": "node3"}
                ],
            }
        ),
    )
    document = AnalysisDocument(
        language="en",
        text="Show srv001",
        normalized_text="Show srv001",
        backend="stanza",
        model="test",
        processors="test",
        tokens=(
            AnalyzedToken("Show", "show", "VERB", head=0, deprel="root"),
            AnalyzedToken("srv001", "srv001", "PROPN", head=1, deprel="obj"),
        ),
    )
    monkeypatch.setattr(router, "_document_for", AsyncMock(return_value=document))

    decision = asyncio.run(
        router.route("Show status of node3", language="en", language_confidence=1.0)
    )

    assert decision.destination == "deterministic_action"
    assert decision.route_plan[0]["action_id"] == "host_status"
    assert decision.route_plan[0]["slots"] == {"host": "node3"}
