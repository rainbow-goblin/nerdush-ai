from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from nerdush.config import NlpRoutingSettings, load_nlp_routing_settings
from nerdush.routing import NlpRouter
from nerdush.routing.evidence_topics import compile_evidence_requirement_rules
from nerdush.routing.linguistic_backend import (
    AnalysisDocument,
    AnalyzedToken,
    normalize_hebrew,
)
from nerdush.routing.nlp_compile import (
    _dataset_phrase_entries,
    compile_action_catalog,
    compile_datasets,
)
from nerdush.routing.nlp_router import CompiledRule, _RouteCandidate


# Write rules.
def _write_rules(path: Path, rules: list[dict]) -> None:
    path.write_text(
        yaml.safe_dump(
            {
                "rules_version": "v1",
                "compiler": {
                    "matcher_mode": "grammar_v5",
                    "grammar_frame_schema": "nerdush-ud-grammar-frame/v5",
                },
                "rules": rules,
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )


# Set up the test scenario for grammar frame.
def _grammar_frame(
    *nodes: dict,
    semantic_anchor_count: int,
    lexical_anchor_count: int | None = None,
    language: str = "ru",
) -> dict:
    return {
        "schema": "nerdush-ud-grammar-frame/v5",
        "standard": "universal-dependencies-v2",
        "language": language,
        "lexical_anchor_count": (
            semantic_anchor_count
            if lexical_anchor_count is None
            else lexical_anchor_count
        ),
        "semantic_anchor_count": semantic_anchor_count,
        "expected_polarity": "positive",
        "reject_unmatched_predicates": True,
        "reject_unmatched_content": True,
        "match_scope": "full_clause",
        "nodes": list(nodes),
    }


# Write guarded host rule.
def _write_guarded_host_rule(path: Path) -> None:
    _write_rules(
        path,
        [
            {
                "rule_id": "host_status:ru:v3",
                "path_id": "host_status",
                "destination": "deterministic_action",
                "language": "ru",
                "priority": 90,
                "source_priority": 1000,
                "action_priority": 90,
                "pattern": [{"LOWER": "покажи"}, {"IS_PUNCT": False}],
                "grammar_frame": _grammar_frame(
                    {
                        "id": "n0",
                        "kind": "token",
                        "lemma": "показать",
                        "lower": "покажи",
                        "upos": "VERB",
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
                    semantic_anchor_count=1,
                    lexical_anchor_count=1,
                ),
                "slot_bindings": {
                    "host": {"type": "asset_ref", "pattern_index": 1}
                },
            }
        ],
    )


@dataclass
class _DependencyToken:
    i: int
    text: str
    lemma_: str
    pos_: str
    dep_: str
    head: _DependencyToken | None = None
    morph: str = ""


# Set up the test scenario for dependency document.
def _dependency_document(rows: list[tuple[str, str, str, str, int]]) -> list[_DependencyToken]:
    tokens = [
        _DependencyToken(index, text, lemma, upos, deprel)
        for index, (text, lemma, upos, deprel, _head) in enumerate(rows)
    ]
    for token, row in zip(tokens, rows):
        token.head = tokens[row[4]]
    return tokens


class _FakeStanzaBackend:
    backend_name = "stanza"

    # Initialize _FakeStanzaBackend from the supplied settings and collaborators.
    def __init__(self, language: str, **_kwargs) -> None:
        self.language = language
        self.model_name = "test"
        self.processors = "tokenize,mwt,pos,lemma,depparse"

    # Set up the test scenario for analyze.
    def analyze(self, text: str) -> AnalysisDocument:
        words = re.findall(r"[\w.-]+", text, flags=re.UNICODE)
        tokens = tuple(
            AnalyzedToken(
                text=word,
                lemma=word.casefold(),
                upos="NOUN",
                head=0 if index == 0 else 1,
                deprel="root" if index == 0 else "dep",
            )
            for index, word in enumerate(words)
        )
        return AnalysisDocument(
            language=self.language,
            text=text,
            normalized_text=text,
            backend=self.backend_name,
            model=self.model_name,
            processors=self.processors,
            tokens=tokens,
        )


# Regression case: hebrew normalization removes niqqud but keeps punctuation.
def test_hebrew_normalization_removes_niqqud_but_keeps_punctuation() -> None:
    assert normalize_hebrew("שָׁלוֹם׃") == "שלום׃"


# Regression case: phrase sets keep manual source absolutely highest.
def test_phrase_sets_keep_manual_source_absolutely_highest(tmp_path: Path) -> None:
    settings = NlpRoutingSettings()
    entries = _dataset_phrase_entries(
        {
            "phrases": ["manual phrase"],
            "source": "manual",
            "priority": 5,
            "phrase_sets": [
                {
                    "id": "dictionary",
                    "source": "external",
                    "priority": 9999,
                    "phrases": ["external phrase"],
                }
            ],
        },
        tmp_path / "dataset.yml",
        settings,
    )

    assert entries[0][:4] == ("default", "manual", 1000, 5)
    assert entries[1][:4] == ("dictionary", "external", 100, 9999)


# Regression case: router selects highest priority compiled rule.
def test_router_selects_highest_priority_compiled_rule(
    tmp_path: Path, caplog, monkeypatch
) -> None:
    compiled = tmp_path / "routes.yml"
    show_frame = _grammar_frame(
        {
            "id": "n0",
            "kind": "token",
            "lemma": "показать",
            "lower": "покажи",
            "upos": "VERB",
            "head": None,
            "deprel": "root",
            "required": True,
        },
        semantic_anchor_count=1,
    )
    status_frame = _grammar_frame(
        {
            "id": "n0",
            "kind": "token",
            "lemma": "показать",
            "lower": "покажи",
            "upos": "VERB",
            "head": None,
            "deprel": "root",
            "required": True,
        },
        {
            "id": "n1",
            "kind": "token",
            "lemma": "статус",
            "lower": "статус",
            "upos": "NOUN",
            "head": "n0",
            "deprel": "obj",
            "required": True,
        },
        semantic_anchor_count=2,
    )
    _write_rules(
        compiled,
        [
            {
                "rule_id": "conversation:ru:1",
                "path_id": "conversation",
                "destination": "conversation",
                "language": "ru",
                "priority": 10,
                "pattern": [{"LOWER": "покажи"}],
                "grammar_frame": show_frame,
            },
            {
                "rule_id": "infra:ru:1",
                "path_id": "infra_evidence",
                "destination": "infra_evidence",
                "language": "ru",
                "priority": 80,
                "pattern": [{"LOWER": "покажи"}, {"LOWER": "статус"}],
                "evidence_profile": "live_monitoring",
                "tool_group": "monitoring_read_only",
                "delegation_policy": "evidence_required",
                "policy": {"requires_live_evidence": True},
                "grammar_frame": status_frame,
            },
        ],
    )
    router = NlpRouter(
        NlpRoutingSettings(rules_version="v1"), compiled_rules_file=compiled
    )
    document = _dependency_document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("статус", "статус", "NOUN", "obj", 0),
        ]
    )
    monkeypatch.setattr(router, "_document_for", AsyncMock(return_value=document))

    with caplog.at_level(logging.INFO, logger="nerdush.routing.nlp_router"):
        decision = asyncio.run(router.route("Покажи статус"))

    assert decision.path_id == "infra_evidence"
    assert decision.destination == "infra_evidence"
    assert decision.language == "ru"
    assert decision.matched_record_ids == ("infra:ru:1",)
    assert decision.policy == {"requires_live_evidence": True}
    assert "NLP_MATCHER" in caplog.text
    # Matcher internals log no query text, tokens or entities.
    assert "Покажи статус node3" not in caplog.text


def test_router_prefers_specific_grammar_frame_over_broad_asset_template(
    tmp_path: Path, monkeypatch
) -> None:
    """A generic '{host}' phrase must not steal a status-only command."""

    compiled = tmp_path / "routes.yml"
    broad_host = _grammar_frame(
        {
            "id": "n0",
            "kind": "token",
            "lemma": "показать",
            "lower": "покажи",
            "upos": "VERB",
            "head": None,
            "deprel": "root",
            "required": True,
        },
        {
            "id": "n1",
            "kind": "slot",
            "slot": "host",
            "slot_type": "asset_ref",
            "head": "n0",
            "deprel": "obj",
            "required": True,
            "max_tokens": 1,
        },
        semantic_anchor_count=1,
    )
    status_summary = _grammar_frame(
        {
            "id": "n0",
            "kind": "token",
            "lemma": "показать",
            "lower": "покажи",
            "upos": "VERB",
            "head": None,
            "deprel": "root",
            "required": True,
        },
        {
            "id": "n1",
            "kind": "token",
            "lemma": "статус",
            "lower": "статус",
            "upos": "NOUN",
            "head": "n0",
            "deprel": "obj",
            "required": True,
        },
        semantic_anchor_count=2,
    )
    _write_rules(
        compiled,
        [
            {
                "rule_id": "host_status:ru:generic",
                "path_id": "host_status",
                "destination": "deterministic_action",
                "language": "ru",
                "priority": 90,
                "action_priority": 90,
                "source_priority": 1000,
                "pattern": [{"LOWER": "покажи"}],
                "grammar_frame": broad_host,
            },
            {
                "rule_id": "monitoring_summary:ru:status",
                "path_id": "monitoring_summary",
                "destination": "deterministic_action",
                "language": "ru",
                "priority": 80,
                "action_priority": 80,
                "source_priority": 1000,
                "pattern": [{"LOWER": "покажи"}, {"LOWER": "статус"}],
                "grammar_frame": status_summary,
            },
        ],
    )
    asset_validator = AsyncMock(return_value=False)
    router = NlpRouter(
        NlpRoutingSettings(rules_version="v1"),
        compiled_rules_file=compiled,
        slot_validators={"asset_ref": asset_validator},
    )
    document = _dependency_document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("статус", "статус", "NOUN", "obj", 0),
        ]
    )

    # Set up the test scenario for document for.
    async def document_for(*_args):
        return document

    monkeypatch.setattr(router, "_document_for", document_for)

    decision = asyncio.run(router.route("Покажи статус", language="ru"))

    assert decision.path_id == "monitoring_summary"
    assert decision.route_plan[0]["slots"] == {}
    asset_validator.assert_not_awaited()


def test_router_rejects_unverified_asset_before_selecting_action(
    tmp_path: Path, monkeypatch
) -> None:
    """The production 'Кто ты?' false positive must remain conversation."""

    compiled = tmp_path / "routes.yml"
    unsafe_slot_only_frame = _grammar_frame(
        {
            "id": "n0",
            "kind": "slot",
            "slot": "host",
            "slot_type": "asset_ref",
            "head": None,
            "deprel": "root",
            "required": True,
            "max_tokens": 1,
        },
        semantic_anchor_count=0,
        lexical_anchor_count=0,
    )
    _write_rules(
        compiled,
        [
            {
                "rule_id": "host_status:ru:unsafe",
                "path_id": "host_status",
                "destination": "deterministic_action",
                "language": "ru",
                "priority": 90,
                "source_priority": 1000,
                "action_priority": 90,
                "pattern": [{"IS_PUNCT": False}],
                "grammar_frame": unsafe_slot_only_frame,
            }
        ],
    )
    asset_validator = AsyncMock(return_value=False)
    router = NlpRouter(
        NlpRoutingSettings(rules_version="v1"),
        compiled_rules_file=compiled,
        slot_validators={"asset_ref": asset_validator},
    )
    document = _dependency_document(
        [
            ("Кто", "кто", "PRON", "ROOT", 0),
            ("ты", "ты", "PRON", "nsubj", 0),
        ]
    )

    # Set up the test scenario for document for.
    async def document_for(*_args):
        return document

    monkeypatch.setattr(router, "_document_for", document_for)

    decision = asyncio.run(router.route("Кто ты?", language="ru"))

    assert decision.path_id == "fallback_conversation"
    assert decision.destination == "conversation"
    assert decision.reason == "identity_index_unavailable"
    asset_validator.assert_not_awaited()


# Regression case: router accepts exact known asset slot.
def test_router_accepts_exact_known_asset_slot(tmp_path: Path, monkeypatch) -> None:
    compiled = tmp_path / "routes.yml"
    host_frame = _grammar_frame(
        {
            "id": "n0",
            "kind": "token",
            "lemma": "показать",
            "lower": "покажи",
            "upos": "VERB",
            "head": None,
            "deprel": "root",
            "required": True,
        },
        {
            "id": "n1",
            "kind": "slot",
            "slot": "host",
            "slot_type": "asset_ref",
            "head": "n0",
            "deprel": "obj",
            "required": True,
            "max_tokens": 1,
        },
        semantic_anchor_count=1,
        lexical_anchor_count=1,
    )
    _write_rules(
        compiled,
        [
            {
                "rule_id": "host_status:ru:known",
                "path_id": "host_status",
                "destination": "deterministic_action",
                "language": "ru",
                "priority": 90,
                "source_priority": 1000,
                "action_priority": 90,
                "pattern": [{"LOWER": "покажи"}, {"IS_PUNCT": False}],
                "grammar_frame": host_frame,
            }
        ],
    )
    asset_validator = AsyncMock(return_value=True)
    router = NlpRouter(
        NlpRoutingSettings(rules_version="v1"),
        compiled_rules_file=compiled,
        slot_validators={"asset_ref": asset_validator},
        asset_reference_resolver=AsyncMock(
            return_value={
                "status": "matched",
                "references": [
                    {
                        "status": "unique",
                        "start": 7,
                        "end": 14,
                        "text": "intkvm1",
                    }
                ],
            }
        ),
    )
    document = _dependency_document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("srv001", "srv001", "PROPN", "obj", 0),
        ]
    )

    # Set up the test scenario for document for.
    async def document_for(*_args):
        return document

    monkeypatch.setattr(router, "_document_for", document_for)

    decision = asyncio.run(router.route("Покажи intkvm1", language="ru"))

    assert decision.path_id == "host_status"
    assert decision.route_plan[0]["slots"] == {"host": "intkvm1"}
    asset_validator.assert_not_awaited()


# Regression case: v5 router normalizes pre resolved asset before ud matching.
def test_v5_router_normalizes_pre_resolved_asset_before_ud_matching(
    tmp_path: Path, monkeypatch
) -> None:
    compiled = tmp_path / "routes.yml"
    host_frame = _grammar_frame(
        {
            "id": "n0",
            "kind": "token",
            "lemma": "показать",
            "lower": "покажи",
            "upos": "VERB",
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
        semantic_anchor_count=1,
        lexical_anchor_count=1,
    )
    _write_rules(
        compiled,
        [
            {
                "rule_id": "host_status:ru:v3",
                "path_id": "host_status",
                "destination": "deterministic_action",
                "language": "ru",
                "priority": 90,
                "source_priority": 1000,
                "action_priority": 90,
                "pattern": [{"LOWER": "покажи"}, {"IS_PUNCT": False}],
                "grammar_frame": host_frame,
                "slot_bindings": {
                    "host": {"type": "asset_ref", "pattern_index": 1}
                },
            }
        ],
    )
    asset_validator = AsyncMock(return_value=False)
    reference_resolver = AsyncMock(
        return_value={
            "status": "matched",
            "generation": "g1",
            "references": [
                {
                    "status": "unique",
                    "start": 7,
                    "end": 11,
                    "text": "pf01",
                    "asset_ids": ["host:pf01"],
                    "canonical_names": ["pf01"],
                }
            ],
        }
    )
    router = NlpRouter(
        NlpRoutingSettings(rules_version="v1", matcher_mode="grammar_v5"),
        compiled_rules_file=compiled,
        slot_validators={"asset_ref": asset_validator},
        asset_reference_resolver=reference_resolver,
    )
    document = _dependency_document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("srv001", "srv001", "PROPN", "obj", 0),
        ]
    )

    # Set up the test scenario for document for.
    async def document_for(_language, text):
        assert text == "Покажи srv001"
        return document

    monkeypatch.setattr(router, "_document_for", document_for)

    decision = asyncio.run(router.route("Покажи pf01", language="ru"))

    assert decision.path_id == "host_status"
    assert decision.route_plan[0]["slots"] == {"host": "pf01"}
    reference_resolver.assert_awaited_once_with("Покажи pf01")
    asset_validator.assert_not_awaited()


# Regression case: v5 router does not treat arbitrary noun as asset.
def test_v5_router_does_not_treat_arbitrary_noun_as_asset(
    tmp_path: Path, monkeypatch
) -> None:
    compiled = tmp_path / "routes.yml"
    host_frame = _grammar_frame(
        {
            "id": "n0",
            "kind": "token",
            "lemma": "показать",
            "lower": "покажи",
            "upos": "VERB",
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
        semantic_anchor_count=1,
        lexical_anchor_count=1,
    )
    _write_rules(
        compiled,
        [
            {
                "rule_id": "host_status:ru:v3",
                "path_id": "host_status",
                "destination": "deterministic_action",
                "language": "ru",
                "priority": 90,
                "source_priority": 1000,
                "action_priority": 90,
                "pattern": [{"LOWER": "покажи"}, {"IS_PUNCT": False}],
                "grammar_frame": host_frame,
                "slot_bindings": {
                    "host": {"type": "asset_ref", "pattern_index": 1}
                },
            }
        ],
    )
    asset_validator = AsyncMock(return_value=True)
    router = NlpRouter(
        NlpRoutingSettings(rules_version="v1", matcher_mode="grammar_v5"),
        compiled_rules_file=compiled,
        slot_validators={"asset_ref": asset_validator},
        asset_reference_resolver=AsyncMock(
            return_value={"status": "not_found", "references": []}
        ),
    )
    document = _dependency_document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("состояние", "состояние", "NOUN", "obj", 0),
            ("дел", "дело", "NOUN", "nmod", 1),
        ]
    )

    # Set up the test scenario for document for.
    async def document_for(*_args):
        return document

    monkeypatch.setattr(router, "_document_for", document_for)

    decision = asyncio.run(
        router.route("Покажи состояние дел", language="ru")
    )

    assert decision.path_id == "fallback_conversation"
    assert decision.reason == "asset_not_verified"
    asset_validator.assert_not_awaited()


# Regression case: v5 identity index outage is explicit in route reason.
def test_v5_identity_index_outage_is_explicit_in_route_reason(
    tmp_path: Path, monkeypatch
) -> None:
    compiled = tmp_path / "routes.yml"
    _write_guarded_host_rule(compiled)
    router = NlpRouter(
        NlpRoutingSettings(rules_version="v1", matcher_mode="grammar_v5"),
        compiled_rules_file=compiled,
        slot_validators={"asset_ref": AsyncMock(return_value=False)},
        asset_reference_resolver=AsyncMock(
            return_value={
                "status": "unavailable",
                "error": "host_identity_index_unavailable",
                "references": [],
            }
        ),
    )
    document = _dependency_document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("pf01", "pf01", "PROPN", "obj", 0),
        ]
    )
    monkeypatch.setattr(router, "_document_for", AsyncMock(return_value=document))

    decision = asyncio.run(router.route("Покажи pf01", language="ru"))

    assert decision.path_id == "fallback_conversation"
    assert decision.reason == "identity_index_unavailable"


# Regression case: initialize degrades without guarded slot validator.
def test_initialize_degrades_without_guarded_slot_validator(
    tmp_path: Path, monkeypatch
) -> None:
    compiled = tmp_path / "routes.yml"
    _write_guarded_host_rule(compiled)
    router = NlpRouter(
        NlpRoutingSettings(
            rules_version="v1",
            supported_languages={"ru"},
            matcher_mode="grammar_v5",
            identity_index_startup_policy="fail",
        ),
        compiled_rules_file=compiled,
        asset_reference_resolver=AsyncMock(return_value={"status": "matched"}),
    )
    monkeypatch.setattr(router, "_grammar_matcher_for", Mock(return_value=object()))

    asyncio.run(router.initialize())
    router._grammar_matcher_for.assert_called_once_with("ru")


# Regression case: initialize keeps running when identity index is empty.
def test_initialize_keeps_running_when_identity_index_is_empty(
    tmp_path: Path, monkeypatch
) -> None:
    compiled = tmp_path / "routes.yml"
    _write_guarded_host_rule(compiled)
    router = NlpRouter(
        NlpRoutingSettings(
            rules_version="v1",
            supported_languages={"ru"},
            matcher_mode="grammar_v5",
            identity_index_startup_policy="fail",
        ),
        compiled_rules_file=compiled,
        slot_validators={"asset_ref": AsyncMock(return_value=False)},
        asset_reference_resolver=AsyncMock(
            return_value={
                "status": "unavailable",
                "authoritative_host_count": 0,
            }
        ),
    )
    monkeypatch.setattr(router, "_grammar_matcher_for", Mock(return_value=object()))

    asyncio.run(router.initialize())
    router._grammar_matcher_for.assert_called_once_with("ru")


# Regression case: grammar v5 has no legacy matcher path.
def test_grammar_v5_has_no_legacy_matcher_path(tmp_path: Path) -> None:
    compiled = tmp_path / "routes.yml"
    _write_guarded_host_rule(compiled)
    router = NlpRouter(
        NlpRoutingSettings(
            rules_version="v1",
            supported_languages={"ru"},
            matcher_mode="grammar_v5",
        ),
        compiled_rules_file=compiled,
    )
    assert not hasattr(router, "_matcher_for")


# Regression case: v5 selector guard normalizes and allows only canonical fields.
def test_v5_selector_guard_normalizes_and_allows_only_canonical_fields() -> None:
    rule = CompiledRule(
        rule_id="host_group_report:ru:test",
        path_id="host_group_report",
        destination="deterministic_action",
        language="ru",
        priority=85,
        source="manual",
        source_priority=1000,
        action_priority=85,
        phrase_priority=0,
        pattern=({"LOWER": "покажи"},),
        evidence_profile="none",
        tool_group="none",
        delegation_policy="disallowed",
        policy={},
        slot_bindings={
            "selector": {"type": "asset_selector", "pattern_index": 1}
        },
    )
    router = NlpRouter(NlpRoutingSettings(matcher_mode="grammar_v5"))
    accepted = _RouteCandidate(
        rule=rule,
        start=0,
        end=1,
        slots={"selector": "monitoring . host_state"},
    )
    rejected = _RouteCandidate(
        rule=rule,
        start=0,
        end=1,
        slots={"selector": "Linux"},
    )

    assert asyncio.run(router._candidate_slots_are_valid(accepted, {})) is True
    assert accepted.slots == {"selector": "monitoring.host_state"}
    assert asyncio.run(router._candidate_slots_are_valid(rejected, {})) is False


# Regression case: v5 protects allowlisted selectors before stanza parsing.
def test_v5_protects_allowlisted_selectors_before_stanza_parsing() -> None:
    router = NlpRouter(NlpRoutingSettings(matcher_mode="grammar_v5"))

    text, values = router._prepare_asset_selector_text(
        "Покажи monitoring.host_state и monitoring.downtime"
    )

    assert text == "Покажи selector и selector"
    assert values == ["monitoring.host_state", "monitoring.downtime"]
    untouched, untouched_values = router._prepare_asset_selector_text(
        "Покажи Linux и monitoring.host_state.extra"
    )
    assert untouched == "Покажи Linux и monitoring.host_state.extra"
    assert untouched_values == []


# Regression case: v5 refuses to reinterpret a v3 catalog.
def test_v5_refuses_to_reinterpret_a_v3_catalog(tmp_path: Path) -> None:
    compiled = tmp_path / "actions.v3.yml"
    _write_guarded_host_rule(compiled)
    payload = yaml.safe_load(compiled.read_text(encoding="utf-8"))
    payload["compiler"]["matcher_mode"] = "grammar_v3"
    payload["compiler"]["grammar_frame_schema"] = "nerdush-ud-grammar-frame/v3"
    compiled.write_text(yaml.safe_dump(payload), encoding="utf-8")
    router = NlpRouter(
        NlpRoutingSettings(rules_version="v1", matcher_mode="grammar_v5"),
        compiled_rules_file=compiled,
    )

    with pytest.raises(RuntimeError, match="not a grammar_v5 artifact"):
        router._load_rules()


# Regression case: parser and matcher do not block the event loop.
def test_parser_and_matcher_do_not_block_the_event_loop(
    tmp_path: Path, monkeypatch
) -> None:
    compiled = tmp_path / "routes.yml"
    _write_rules(
        compiled,
        [
            {
                "rule_id": "summary:en:1",
                "path_id": "monitoring_summary",
                "destination": "deterministic_action",
                "language": "en",
                "priority": 10,
                "pattern": [{"LOWER": "status"}],
                "grammar_frame": _grammar_frame(
                    {
                        "id": "n0",
                        "kind": "token",
                        "lemma": "status",
                        "lower": "status",
                        "upos": "NOUN",
                        "head": None,
                        "deprel": "root",
                        "required": True,
                    },
                    semantic_anchor_count=1,
                    language="en",
                ),
            }
        ],
    )
    router = NlpRouter(
        NlpRoutingSettings(rules_version="v1"),
        compiled_rules_file=compiled,
    )

    class SlowBackend:
        # Set up the test scenario for analyze.
        def analyze(self, text: str):
            from nerdush.routing.linguistic_backend import (
                AnalysisDocument,
                AnalyzedToken,
            )

            time.sleep(0.05)
            return AnalysisDocument(
                language="en",
                text=text,
                normalized_text=text,
                backend="stanza",
                model="test",
                processors="test",
                tokens=(
                    AnalyzedToken(
                        text="status",
                        lemma="status",
                        upos="NOUN",
                        head=0,
                        deprel="root",
                    ),
                ),
            )

    # Set up the test scenario for backend for.
    async def backend_for(_language: str):
        return SlowBackend()

    monkeypatch.setattr(router, "_backend_for", backend_for)

    # Set up the test scenario for scenario.
    async def scenario() -> int:
        task = asyncio.create_task(
            router.route("status", language="en", language_confidence=1.0)
        )
        ticks = 0
        while not task.done():
            await asyncio.sleep(0.005)
            ticks += 1
        await task
        return ticks

    assert asyncio.run(scenario()) >= 10


# Regression case: removed legacy matcher modes fail configuration.
def test_removed_legacy_matcher_modes_fail_configuration() -> None:
    with pytest.raises(ValueError, match="grammar_v5"):
        NlpRoutingSettings(matcher_mode="linear")


def test_production_russian_catalog_routes_regression_matrix(tmp_path: Path) -> None:
    """Exercise the real datasets and parser against the production failures."""

    pytest.importorskip("stanza")

    source_root = Path(__file__).resolve().parents[1]
    settings = NlpRoutingSettings(
        supported_languages={"ru"},
        rules_version="v2",
        matcher_mode="grammar_v5",
    )
    compiled_file = tmp_path / "actions.v5.yml"
    compile_action_catalog(
        source_root / "YAML/routing/nlp/datasets",
        source_root / "YAML/routing/nlp/actions",
        compiled_file,
        tool_catalog_file=source_root / "YAML/routing/nlp/tool-catalog.v1.yml",
        settings=settings,
    )

    # Set up the test scenario for known asset.
    async def known_asset(value: str) -> bool:
        return value.casefold() == "intkvm1"

    # Set up the test scenario for known asset references.
    async def known_asset_references(text: str) -> dict:
        references = [
            {
                "status": "unique",
                "start": match.start(),
                "end": match.end(),
                "text": match.group(0),
                "asset_ids": ["host:intkvm1"],
                "canonical_names": ["intkvm1"],
            }
            for match in re.finditer(
                r"(?<![A-Za-z0-9_.-])intkvm1(?![A-Za-z0-9_.-])",
                text,
                re.IGNORECASE,
            )
        ]
        return {
            "status": "matched" if references else "not_found",
            "generation": "test",
            "references": references,
        }

    router = NlpRouter(
        settings,
        compiled_rules_file=compiled_file,
        slot_validators={"asset_ref": known_asset},
        asset_reference_resolver=known_asset_references,
    )

    host_requests = (
        "Покажи мне состояние intkvm1",
        "Покажи состояние intkvm1",
        "Покажи мне intkvm1",
        "Что по intkvm1?",
        "Покажи что ты знаешь о intkvm1",
        "Покажи всё о intkvm1",
        "Что известно о intkvm1",
        "Что там с intkvm1?",
        "Что с intkvm1?",
        "Расскажи про intkvm1",
    )
    dataset = yaml.safe_load(
        (
            source_root
            / "YAML/routing/nlp/datasets/ru/host_status.yml"
        ).read_text(encoding="utf-8")
    )
    production_host_requests = tuple(
        (
            phrase
            if isinstance(phrase, str)
            else str(phrase.get("text", ""))
        ).replace("{host}", "intkvm1")
        for phrase in dataset["phrases"]
    )
    host_requests = tuple(
        dict.fromkeys((*host_requests, *production_host_requests))
    )
    conversation_requests = (
        "Кто ты?",
        "Как тебя зовут?",
        "Что по проекту?",
        "Я работаю с intkvm1",
        "Не показывай intkvm1",
        "Покажи intkvm1 и перезагрузи его",
        "Покажи intkvm1. Перезагрузи его",
    )

    # Set up the test scenario for scenario.
    async def scenario() -> tuple[
        list, object, list, object, object, object, list[float]
    ]:
        # Production provisions models, builds every language's grammar
        # matcher, then creates every Stanza pipeline -- all before
        # accepting requests (agent/service.py -> NlpRouter.initialize()).
        # Matcher construction is a separate one-time cost from the Stanza
        # pipeline itself: skipping it here left a ~7s first-call outlier
        # in earlier ad-hoc measurements, invisible to p50/p95 because a
        # single outlier out of 100+ calls never lands above the p95 rank.
        await router.prepare_linguistic_backends()
        await router._document_for("ru", "Покажи состояние мониторинга")
        for language in sorted(settings.supported_languages):
            router._grammar_matcher_for(language)
        hosts = []
        durations = []
        for text in host_requests:
            started = time.perf_counter()
            hosts.append(
                await router.route(text, language="ru", language_confidence=1.0)
            )
            durations.append(time.perf_counter() - started)
        summary = await router.route(
            "Покажи статус", language="ru", language_confidence=1.0
        )
        conversations = [
            await router.route(text, language="ru", language_confidence=1.0)
            for text in conversation_requests
        ]
        group = await router.route(
            "Покажи хосты по признаку monitoring.host_state",
            language="ru",
            language_confidence=1.0,
        )
        unrelated_group = await router.route(
            "Я работаю с Linux",
            language="ru",
            language_confidence=1.0,
        )
        unsupported_group = await router.route(
            "Покажи хосты по признаку Linux",
            language="ru",
            language_confidence=1.0,
        )
        return (
            hosts,
            summary,
            conversations,
            group,
            unrelated_group,
            unsupported_group,
            durations,
        )

    (
        hosts,
        summary,
        conversations,
        group,
        unrelated_group,
        unsupported_group,
        durations,
    ) = asyncio.run(scenario())

    for text, decision in zip(host_requests, hosts):
        assert decision.path_id == "host_status", (
            text,
            decision.as_dict(),
        )
        assert decision.route_plan[0]["slots"] == {"host": "intkvm1"}
    assert summary.path_id == "monitoring_summary", summary.as_dict()
    assert summary.route_plan[0]["slots"] == {}
    assert group.path_id == "host_group_report", group.as_dict()
    assert group.route_plan[0]["slots"] == {
        "selector": "monitoring.host_state"
    }
    assert unrelated_group.path_id == "fallback_conversation"
    assert unsupported_group.path_id == "fallback_conversation"
    for text, decision in zip(conversation_requests, conversations):
        assert decision.path_id == "fallback_conversation", (
            text,
            decision.as_dict(),
        )
        assert decision.destination == "conversation"
    p95_index = max(0, int(len(durations) * 0.95) - 1)
    # CPU-only Stanza dependency parsing is part of the deterministic route.
    # The SLO applies after startup pipeline preparation, as in production.
    assert sorted(durations)[len(durations) // 2] < 0.25
    assert sorted(durations)[p95_index] < 0.35


# Regression case: v5 english host report recall precision and latency.
def test_v5_english_host_report_recall_precision_and_latency(tmp_path: Path) -> None:
    pytest.importorskip("stanza")
    source_root = Path(__file__).resolve().parents[1]
    settings = NlpRoutingSettings(
        supported_languages={"en"},
        rules_version="v2",
        matcher_mode="grammar_v5",
    )
    compiled_file = tmp_path / "actions.v5.yml"
    compile_action_catalog(
        source_root / "YAML/routing/nlp/datasets",
        source_root / "YAML/routing/nlp/actions",
        compiled_file,
        tool_catalog_file=source_root / "YAML/routing/nlp/tool-catalog.v1.yml",
        settings=settings,
    )

    # Set up the test scenario for known asset.
    async def known_asset(value: str) -> bool:
        return value.casefold() == "node1"

    # Set up the test scenario for known asset references.
    async def known_asset_references(text: str) -> dict:
        references = [
            {
                "status": "unique",
                "start": match.start(),
                "end": match.end(),
                "text": match.group(0),
                "asset_ids": ["host:node1"],
                "canonical_names": ["node1"],
            }
            for match in re.finditer(
                r"(?<![A-Za-z0-9_.-])node1(?![A-Za-z0-9_.-])",
                text,
                re.IGNORECASE,
            )
        ]
        return {
            "status": "matched" if references else "not_found",
            "generation": "test",
            "references": references,
        }

    router = NlpRouter(
        settings,
        compiled_rules_file=compiled_file,
        slot_validators={"asset_ref": known_asset},
        asset_reference_resolver=known_asset_references,
    )
    accepted = (
        "Show me node1",
        "Show the status of node1",
        "Show me the status of node1",
        "Show me what you know about node1",
        "Show me everything about node1",
        "What is known about node1?",
        "What is going on with node1?",
        "Tell me about node1",
    )
    adversarial = (
        "Who are you?",
        "What is your name?",
        "What about the project?",
        "node1",
        "Do not show node1",
        "Show node1 and reboot it",
        "Show node1. Reboot it",
    )

    # Set up the test scenario for scenario.
    async def scenario() -> tuple[list, list, list[float]]:
        # Production provisions models, builds every language's grammar
        # matcher, then creates every Stanza pipeline -- all before
        # accepting requests (agent/service.py -> NlpRouter.initialize()).
        # Matcher construction is a separate one-time cost from the Stanza
        # pipeline itself: skipping it here left a ~7s first-call outlier
        # in earlier ad-hoc measurements, invisible to p50/p95 because a
        # single outlier out of 100+ calls never lands above the p95 rank.
        await router.prepare_linguistic_backends()
        await router._document_for("en", "Show monitoring status")
        for language in sorted(settings.supported_languages):
            router._grammar_matcher_for(language)
        positives = []
        durations = []
        for text in accepted:
            started = time.perf_counter()
            positives.append(
                await router.route(text, language="en", language_confidence=1.0)
            )
            durations.append(time.perf_counter() - started)
        negatives = [
            await router.route(text, language="en", language_confidence=1.0)
            for text in adversarial
        ]
        return positives, negatives, durations

    positives, negatives, durations = asyncio.run(scenario())

    positive_results = [
        (text, decision.as_dict())
        for text, decision in zip(accepted, positives)
        if decision.path_id != "host_status"
    ]
    assert positive_results == []
    assert all(
        decision.route_plan[0]["slots"] == {"host": "node1"}
        for decision in positives
    )
    assert all(
        decision.path_id == "fallback_conversation" for decision in negatives
    )
    p95_index = max(0, int(len(durations) * 0.95) - 1)
    # CPU-only Stanza dependency parsing is part of the deterministic route.
    # The SLO applies after startup pipeline preparation, as in production.
    assert sorted(durations)[len(durations) // 2] < 0.25
    assert sorted(durations)[p95_index] < 0.35


# Regression case: router keeps generic fallback when no pattern matches.
def test_router_keeps_generic_fallback_when_no_pattern_matches(tmp_path: Path) -> None:
    compiled = tmp_path / "routes.yml"
    _write_rules(compiled, [])
    router = NlpRouter(NlpRoutingSettings(rules_version="v1"), compiled_rules_file=compiled)

    decision = asyncio.run(router.route("What is the latest design option?"))

    assert decision.path_id == "fallback_conversation"
    assert decision.decision_status == "fallback"
    assert decision.reason == "no_rules_for_language"


# Regression case: compiler emits reviewable stanza analysis.
def test_compiler_emits_reviewable_stanza_analysis(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "nerdush.routing.nlp_compile.StanzaBackend", _FakeStanzaBackend
    )
    monkeypatch.setattr(
        "nerdush.routing.nlp_compile.importlib.metadata.version",
        lambda _name: "test",
    )
    source = tmp_path / "datasets" / "ru"
    source.mkdir(parents=True)
    (source / "conversation.yml").write_text(
        """
path_id: conversation
destination: conversation
priority: 20
examples:
  - Объясни устройство L3 памяти.
""".strip(),
        encoding="utf-8",
    )
    output = tmp_path / "compiled" / "routes.v1.yml"

    result = compile_datasets(
        source.parent, output, settings=NlpRoutingSettings(rules_version="v1")
    )

    assert len(result["rules"]) == 1
    assert set(result["rules"][0]["pattern"][0]) == {"LEMMA"}
    assert result["rules"][0]["pattern"][0]["LEMMA"]
    artifact = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert artifact["rules_version"] == "v1"
    assert artifact["linguistic_backends"]["ru"]["backend"] == "stanza"
    assert artifact["linguistic_backends"]["ru"]["model"] == "default"
    analysis = artifact["rules"][0]["analysis"]
    assert {"text", "lemma", "upos", "feats", "head", "deprel"} <= set(analysis[0])


# Regression case: compiler preserves route policy metadata.
def test_compiler_preserves_route_policy_metadata(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "nerdush.routing.nlp_compile.StanzaBackend", _FakeStanzaBackend
    )
    monkeypatch.setattr(
        "nerdush.routing.nlp_compile.importlib.metadata.version",
        lambda _name: "test",
    )
    source = tmp_path / "datasets" / "ru"
    source.mkdir(parents=True)
    (source / "e3.yml").write_text(
        """
path_id: delegated_e3_analysis
destination: explicit_escalation
priority: 100
policy:
  delegation_level: E3
  requires_live_evidence: true
examples:
  - Проведи E3-анализ node3.
""".strip(),
        encoding="utf-8",
    )

    compiled = compile_datasets(
        source.parent,
        tmp_path / "routes.yml",
        settings=NlpRoutingSettings(rules_version="v1"),
    )

    assert compiled["rules"][0]["policy"] == {
        "delegation_level": "E3",
        "requires_live_evidence": True,
    }


# Regression case: hebrew rules consume tokens from stanza backend.
def test_hebrew_rules_consume_tokens_from_stanza_backend(tmp_path: Path) -> None:
    frame = _grammar_frame(
        {
            "id": "n0",
            "kind": "token",
            "lemma": "הצג",
            "lower": "הצג",
            "upos": "VERB",
            "head": None,
            "deprel": "root",
            "required": True,
        },
        {
            "id": "n1",
            "kind": "token",
            "lemma": "סטטוס",
            "lower": "סטטוס",
            "upos": "NOUN",
            "head": "n0",
            "deprel": "obj",
            "required": True,
        },
        semantic_anchor_count=2,
        language="he",
    )
    compiled = tmp_path / "routes.yml"
    _write_rules(
        compiled,
        [
            {
                "rule_id": "conversation:he:1",
                "path_id": "hebrew_conversation",
                "destination": "conversation",
                "language": "he",
                "priority": 10,
                "pattern": [{"LOWER": "הצג"}, {"LOWER": "סטטוס"}],
                "grammar_frame": frame,
            }
        ],
    )
    router = NlpRouter(NlpRoutingSettings(rules_version="v1"), compiled_rules_file=compiled)
    stanza_doc = _dependency_document(
        [
            ("הצג", "הצג", "VERB", "ROOT", 0),
            ("סטטוס", "סטטוס", "NOUN", "obj", 0),
        ]
    )
    router._document_for = AsyncMock(return_value=stanza_doc)

    decision = asyncio.run(
        router.route("הצג סטטוס", language="he", language_confidence=1.0)
    )

    assert decision.path_id == "hebrew_conversation"
    router._document_for.assert_awaited_once_with("he", "הצג סטטוס")


# Regression case: compiler settings are loaded from config.
def test_compiler_settings_are_loaded_from_config(tmp_path: Path) -> None:
    config = tmp_path / "config.yml"
    config.write_text(
        """
agent:
  nlp_routing:
    stanza_model_dir: /srv/nerdush/stanza
    stanza_resources_version: 1.14.0
    stanza_model_packages:
      en: default
      es: default
      he: custom_fast
      pt: default
      ru: default
    stanza_processors_by_language:
      en: tokenize,mwt,pos,lemma,depparse
      es: tokenize,mwt,pos,lemma,depparse
      he: tokenize,mwt,pos,lemma,depparse
      pt: tokenize,mwt,pos,lemma,depparse
      ru: tokenize,pos,lemma,depparse
""".strip(),
        encoding="utf-8",
    )

    settings = load_nlp_routing_settings(config)

    assert settings.stanza_model_dir == "/srv/nerdush/stanza"
    assert settings.stanza_model_packages["he"] == "custom_fast"
    assert settings.stanza_processors_by_language["ru"] == (
        "tokenize,pos,lemma,depparse"
    )
    assert settings.stanza_use_gpu is False


# Regression case: initialize prepares backends before startup compilation.
def test_initialize_prepares_backends_before_startup_compilation(monkeypatch) -> None:
    router = NlpRouter(NlpRoutingSettings(compile_on_startup=True))
    events: list[str] = []

    # Prepare the requested value.
    async def prepare() -> None:
        events.append("prepare")

    # Ensure catalog.
    def ensure_catalog(**_kwargs):
        assert events == ["prepare"]
        events.append("ensure")
        return SimpleNamespace(refreshed=True, fingerprint="test")

    monkeypatch.setattr(router, "prepare_linguistic_backends", prepare)
    monkeypatch.setattr(
        "nerdush.routing.nlp_router.ensure_compiled_catalog",
        ensure_catalog,
    )
    monkeypatch.setattr(router, "_grammar_matcher_for", lambda _language: object())
    # This unit verifies compilation ordering, not the separately tested
    # identity-index startup contract.
    monkeypatch.setattr(router, "_catalog_requires_guarded_slot", lambda _type: False)
    asyncio.run(router.initialize())

    assert events == ["prepare", "ensure"]

# Regression case: manual source has absolute priority over external.
def test_manual_source_has_absolute_priority_over_external(
    tmp_path: Path, monkeypatch
) -> None:
    compiled = tmp_path / "routes.yml"
    status_frame = _grammar_frame(
        {
            "id": "n0",
            "kind": "token",
            "lemma": "статус",
            "lower": "статус",
            "upos": "NOUN",
            "head": None,
            "deprel": "root",
            "required": True,
        },
        semantic_anchor_count=1,
    )
    _write_rules(
        compiled,
        [
            {
                "rule_id": "external:ru:1",
                "path_id": "external",
                "destination": "conversation",
                "language": "ru",
                "source": "external",
                "source_priority": 100,
                "action_priority": 9999,
                "phrase_priority": 9999,
                "priority": 9999,
                "pattern": [{"LOWER": "статус"}],
                "grammar_frame": status_frame,
            },
            {
                "rule_id": "manual:ru:1",
                "path_id": "manual",
                "destination": "conversation",
                "language": "ru",
                "source": "manual",
                "source_priority": 1000,
                "action_priority": 1,
                "phrase_priority": 0,
                "priority": 1,
                "pattern": [{"LOWER": "статус"}],
                "grammar_frame": status_frame,
            },
        ],
    )
    router = NlpRouter(
        NlpRoutingSettings(rules_version="v1"), compiled_rules_file=compiled
    )
    monkeypatch.setattr(
        router,
        "_document_for",
        AsyncMock(
            return_value=_dependency_document(
                [("Статус", "статус", "NOUN", "ROOT", 0)]
            )
        ),
    )

    decision = asyncio.run(router.route("Статус", language="ru"))

    assert decision.path_id == "manual"


# Regression case: language detector identifies supported latin languages.
def test_language_detector_identifies_supported_latin_languages() -> None:
    router = NlpRouter(NlpRoutingSettings())

    spanish, spanish_confidence = router.detect_language(
        "Muestra el estado actual del servidor node3"
    )
    portuguese, portuguese_confidence = router.detect_language(
        "Mostre o estado atual do servidor node3"
    )

    assert spanish == "es"
    assert spanish_confidence is not None
    assert portuguese == "pt"
    assert portuguese_confidence is not None


# Regression case: fallback route does not claim topic evidence ownership.
def test_fallback_route_does_not_claim_topic_evidence_ownership(
    tmp_path: Path,
) -> None:
    compiled = tmp_path / "routes.yml"
    _write_rules(
        compiled,
        [
            {
                "rule_id": "unrelated:en:1",
                "path_id": "unrelated",
                "destination": "deterministic_action",
                "language": "en",
                "priority": 1,
                "source_priority": 1,
                "action_priority": 1,
                "pattern": [{"LOWER": "unrelated"}],
                "grammar_frame": _grammar_frame(
                    {
                        "id": "n0",
                        "kind": "token",
                        "lemma": "unrelated",
                        "lower": "unrelated",
                        "upos": "NOUN",
                        "head": None,
                        "deprel": "root",
                        "required": True,
                    },
                    semantic_anchor_count=1,
                    language="en",
                ),
            }
        ],
    )
    payload = yaml.safe_load(compiled.read_text(encoding="utf-8"))
    payload["evidence_rules"] = compile_evidence_requirement_rules()
    compiled.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    router = NlpRouter(
        NlpRoutingSettings(
            rules_version="v1",
            supported_languages={"en"},
            matcher_mode="grammar_v5",
        ),
        compiled_rules_file=compiled,
    )
    document = AnalysisDocument(
        language="en",
        text="Show syslog",
        normalized_text="Show syslog",
        backend="test",
        model="test",
        processors="tokenize,lemma,pos,depparse",
        tokens=(
            AnalyzedToken("Show", "show", "VERB", head=0, deprel="root"),
            AnalyzedToken("syslog", "syslog", "NOUN", head=1, deprel="obj"),
        ),
    )
    router._document_for = AsyncMock(return_value=document)

    decision = asyncio.run(router.route("Show syslog", language="en"))

    assert decision.path_id == "fallback_conversation"
    assert decision.decision_status == "fallback"
    assert decision.evidence_data_paths == ()
    assert decision.evidence_sections == ()
    router._document_for.assert_awaited_once_with("en", "Show syslog")

