from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock

import yaml
from nerdush.config import NlpRoutingSettings, load_nlp_routing_settings
from nerdush.routing import NlpRouter
from nerdush.routing.linguistic_backend import normalize_hebrew
from nerdush.routing.nlp_compile import (
    _dataset_phrase_entries,
    compile_action_catalog,
    compile_datasets,
)


def _write_rules(path: Path, rules: list[dict]) -> None:
    path.write_text(
        yaml.safe_dump({"rules_version": "v1", "rules": rules}, allow_unicode=True),
        encoding="utf-8",
    )


def _grammar_frame(
    *nodes: dict,
    semantic_anchor_count: int,
    lexical_anchor_count: int | None = None,
) -> dict:
    return {
        "schema": "nerdush-ud-grammar-frame/v2",
        "standard": "universal-dependencies-v2",
        "language": "ru",
        "lexical_anchor_count": (
            semantic_anchor_count
            if lexical_anchor_count is None
            else lexical_anchor_count
        ),
        "semantic_anchor_count": semantic_anchor_count,
        "allows_negation": False,
        "reject_unmatched_predicates": True,
        "nodes": list(nodes),
    }


@dataclass
class _DependencyToken:
    i: int
    text: str
    lemma_: str
    pos_: str
    dep_: str
    head: "_DependencyToken | None" = None
    morph: str = ""


def _dependency_document(rows: list[tuple[str, str, str, str, int]]) -> list[_DependencyToken]:
    tokens = [
        _DependencyToken(index, text, lemma, upos, deprel)
        for index, (text, lemma, upos, deprel, _head) in enumerate(rows)
    ]
    for token, row in zip(tokens, rows):
        token.head = tokens[row[4]]
    return tokens


def test_hebrew_normalization_removes_niqqud_but_keeps_punctuation() -> None:
    assert normalize_hebrew("שָׁלוֹם׃") == "שלום׃"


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


def test_router_selects_highest_priority_compiled_rule(tmp_path: Path, caplog) -> None:
    compiled = tmp_path / "routes.yml"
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
            },
        ],
    )
    router = NlpRouter(
        NlpRoutingSettings(rules_version="v1"), compiled_rules_file=compiled
    )

    with caplog.at_level(logging.INFO, logger="nerdush.routing.nlp_router"):
        decision = asyncio.run(router.route("Покажи статус node3."))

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

    async def document_for(*_args):
        return document

    class _NoLegacyMatches:
        def __call__(self, *_args, **_kwargs):
            return []

    monkeypatch.setattr(router, "_document_for", document_for)
    monkeypatch.setattr(router, "_nlp_for", lambda _language: object())
    monkeypatch.setattr(router, "_matcher_for", lambda _language: _NoLegacyMatches())

    decision = asyncio.run(router.route("Покажи статус", language="ru"))

    assert decision.path_id == "monitoring_summary"
    assert decision.route_plan[0]["slots"] == {}
    asset_validator.assert_awaited_once_with("статус")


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

    async def document_for(*_args):
        return document

    class _NoLegacyMatches:
        def __call__(self, *_args, **_kwargs):
            return []

    monkeypatch.setattr(router, "_document_for", document_for)
    monkeypatch.setattr(router, "_nlp_for", lambda _language: object())
    monkeypatch.setattr(router, "_matcher_for", lambda _language: _NoLegacyMatches())

    decision = asyncio.run(router.route("Кто ты?", language="ru"))

    assert decision.path_id == "fallback_conversation"
    assert decision.destination == "conversation"
    assert decision.reason == "no_pattern_matched"
    asset_validator.assert_awaited_once_with("Кто")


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
    )
    document = _dependency_document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("intkvm1", "intkvm1", "PROPN", "obj", 0),
        ]
    )

    async def document_for(*_args):
        return document

    class _NoLegacyMatches:
        def __call__(self, *_args, **_kwargs):
            return []

    monkeypatch.setattr(router, "_document_for", document_for)
    monkeypatch.setattr(router, "_nlp_for", lambda _language: object())
    monkeypatch.setattr(router, "_matcher_for", lambda _language: _NoLegacyMatches())

    decision = asyncio.run(router.route("Покажи intkvm1", language="ru"))

    assert decision.path_id == "host_status"
    assert decision.route_plan[0]["slots"] == {"host": "intkvm1"}
    asset_validator.assert_awaited_once_with("intkvm1")


def test_production_russian_catalog_routes_regression_matrix(tmp_path: Path) -> None:
    """Exercise the real datasets and parser against the production failures."""

    source_root = Path(__file__).resolve().parents[1]
    settings = NlpRoutingSettings(
        supported_languages={"ru"},
        rules_version="v2",
    )
    compiled_file = tmp_path / "actions.v2.yml"
    compile_action_catalog(
        source_root / "routing/nlp/datasets",
        source_root / "routing/nlp/actions",
        compiled_file,
        tool_catalog_file=source_root / "routing/nlp/tool-catalog.v1.yml",
        settings=settings,
    )

    async def known_asset(value: str) -> bool:
        return value.casefold() == "intkvm1"

    router = NlpRouter(
        settings,
        compiled_rules_file=compiled_file,
        slot_validators={"asset_ref": known_asset},
    )

    host_requests = (
        "Покажи мне состояние intkvm1",
        "Покажи состояние intkvm1",
        "Покажи мне intkvm1",
        "Что по intkvm1?",
    )
    conversation_requests = (
        "Кто ты?",
        "Как тебя зовут?",
        "Что по проекту?",
    )

    async def scenario() -> tuple[list, object, list]:
        hosts = [
            await router.route(text, language="ru", language_confidence=1.0)
            for text in host_requests
        ]
        summary = await router.route(
            "Покажи статус", language="ru", language_confidence=1.0
        )
        conversations = [
            await router.route(text, language="ru", language_confidence=1.0)
            for text in conversation_requests
        ]
        return hosts, summary, conversations

    hosts, summary, conversations = asyncio.run(scenario())

    diagnostic_doc = router._nlp_for("ru")(host_requests[0])
    diagnostics = [
        {
            "text": token.text,
            "lemma": token.lemma_,
            "upos": token.pos_,
            "deprel": token.dep_,
            "head": token.head.i,
        }
        for token in diagnostic_doc
    ]
    diagnostic_frames = {
        rule_id: router._load_rules()[rule_id].grammar_frame
        for rule_id in ("host_status:ru:1", "host_status:ru:2")
    }
    if any(decision.path_id != "host_status" for decision in hosts):
        print(
            yaml.safe_dump(
                {"runtime": diagnostics, "frames": diagnostic_frames},
                allow_unicode=True,
                sort_keys=False,
            )
        )

    for text, decision in zip(host_requests, hosts):
        assert decision.path_id == "host_status", (
            text,
            decision.as_dict(),
            diagnostics,
            diagnostic_frames,
        )
        assert decision.route_plan[0]["slots"] == {"host": "intkvm1"}
    assert summary.path_id == "monitoring_summary", summary.as_dict()
    assert summary.route_plan[0]["slots"] == {}
    for text, decision in zip(conversation_requests, conversations):
        assert decision.path_id == "fallback_conversation", (
            text,
            decision.as_dict(),
        )
        assert decision.destination == "conversation"


def test_router_keeps_generic_fallback_when_no_pattern_matches(tmp_path: Path) -> None:
    compiled = tmp_path / "routes.yml"
    _write_rules(compiled, [])
    router = NlpRouter(NlpRoutingSettings(rules_version="v1"), compiled_rules_file=compiled)

    decision = asyncio.run(router.route("What is the latest design option?"))

    assert decision.path_id == "fallback_conversation"
    assert decision.decision_status == "fallback"
    assert decision.reason == "no_rules_for_language"


def test_compiler_emits_reviewable_spacy_patterns(tmp_path: Path) -> None:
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
    assert artifact["linguistic_backends"]["ru"]["backend"] == "spacy"
    assert artifact["linguistic_backends"]["ru"]["model"] == "ru_core_news_sm"
    analysis = artifact["rules"][0]["analysis"]
    assert {"text", "lemma", "upos", "feats", "head", "deprel"} <= set(analysis[0])


def test_compiler_preserves_route_policy_metadata(tmp_path: Path) -> None:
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


def test_hebrew_rules_consume_tokens_from_stanza_backend(tmp_path: Path) -> None:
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
            }
        ],
    )
    router = NlpRouter(NlpRoutingSettings(rules_version="v1"), compiled_rules_file=compiled)
    nlp = router._nlp_for("he")
    from spacy.tokens import Doc

    stanza_doc = Doc(nlp.vocab, words=["הצג", "סטטוס"])
    router._stanza_doc = AsyncMock(return_value=stanza_doc)

    decision = asyncio.run(
        router.route("הצג סטטוס", language="he", language_confidence=1.0)
    )

    assert decision.path_id == "hebrew_conversation"
    router._stanza_doc.assert_awaited_once_with("הצג סטטוס", nlp)


def test_compiler_settings_are_loaded_from_config(tmp_path: Path) -> None:
    config = tmp_path / "config.yml"
    config.write_text(
        """
agent:
  nlp_routing:
    hebrew_model_dir: /srv/nerdush/stanza
    hebrew_model_package: custom_fast
    hebrew_runtime_processors: tokenize,mwt,pos,lemma,depparse
    hebrew_compile_processors: tokenize,mwt,pos,lemma,depparse
""".strip(),
        encoding="utf-8",
    )

    settings = load_nlp_routing_settings(config)

    assert settings.hebrew_model_dir == "/srv/nerdush/stanza"
    assert settings.hebrew_model_package == "custom_fast"
    assert settings.hebrew_use_gpu is False


def test_initialize_prepares_backends_before_startup_compilation(monkeypatch) -> None:
    router = NlpRouter(NlpRoutingSettings(compile_on_startup=True))
    events: list[str] = []

    async def prepare() -> None:
        events.append("prepare")

    def compile_catalog(*_args, **_kwargs) -> dict:
        assert events == ["prepare"]
        events.append("compile")
        return {}

    monkeypatch.setattr(router, "prepare_linguistic_backends", prepare)
    monkeypatch.setattr(
        "nerdush.routing.nlp_compile.compile_action_catalog",
        compile_catalog,
    )
    monkeypatch.setattr(router, "_nlp_for", lambda _language: object())
    monkeypatch.setattr(router, "_matcher_for", lambda _language: object())
    monkeypatch.setattr(router, "_grammar_matcher_for", lambda _language: object())
    router._stanza_doc = AsyncMock(return_value=object())

    asyncio.run(router.initialize())

    assert events == ["prepare", "compile"]


def test_manual_source_has_absolute_priority_over_external(tmp_path: Path) -> None:
    compiled = tmp_path / "routes.yml"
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
            },
        ],
    )
    router = NlpRouter(
        NlpRoutingSettings(rules_version="v1"), compiled_rules_file=compiled
    )

    decision = asyncio.run(router.route("Статус", language="ru"))

    assert decision.path_id == "manual"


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
