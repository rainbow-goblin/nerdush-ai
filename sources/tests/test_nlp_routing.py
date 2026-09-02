from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from unittest.mock import AsyncMock

import yaml
from nerdush.config import NlpRoutingSettings, load_nlp_routing_settings
from nerdush.routing import NlpRouter
from nerdush.routing.nlp_compile import compile_datasets


def _write_rules(path: Path, rules: list[dict]) -> None:
    path.write_text(
        yaml.safe_dump({"rules_version": "v1", "rules": rules}, allow_unicode=True),
        encoding="utf-8",
    )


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
    router = NlpRouter(NlpRoutingSettings(rules_version="v1"), compiled_rules_file=compiled)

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
    assert artifact["linguistic_backends"]["ru"] == {
        "backend": "spacy",
        "model": "ru_core_news_sm",
    }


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


def test_hebrew_rules_consume_tokens_from_hebspacy_worker(tmp_path: Path) -> None:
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

    hebspacy_doc = Doc(nlp.vocab, words=["הצג", "סטטוס"])
    router._hebspacy_doc = AsyncMock(return_value=hebspacy_doc)

    decision = asyncio.run(
        router.route("הצג סטטוס", language="he", language_confidence=1.0)
    )

    assert decision.path_id == "hebrew_conversation"
    router._hebspacy_doc.assert_awaited_once_with("הצג סטטוס", nlp)


def test_compiler_settings_are_loaded_from_config(tmp_path: Path) -> None:
    config = tmp_path / "config.yml"
    config.write_text(
        """
agent:
  nlp_routing:
    hebrew_worker_python: /srv/nerdush/hebrew/bin/python
    hebrew_model: custom_hebrew_ner
    hebrew_worker_timeout_seconds: 75
""".strip(),
        encoding="utf-8",
    )

    settings = load_nlp_routing_settings(config)

    assert settings.hebrew_worker_python == "/srv/nerdush/hebrew/bin/python"
    assert settings.hebrew_model == "custom_hebrew_ner"
    assert settings.hebrew_worker_timeout_seconds == 75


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
    router._hebspacy_doc = AsyncMock(return_value=object())

    asyncio.run(router.initialize())

    assert events == ["prepare", "compile"]
