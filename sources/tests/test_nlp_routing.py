from __future__ import annotations

import asyncio
from pathlib import Path

import yaml

from nerdush.config import NlpRoutingSettings
from nerdush.routing import NlpRouter
from nerdush.routing.nlp_compile import compile_datasets


def _write_rules(path: Path, rules: list[dict]) -> None:
    path.write_text(
        yaml.safe_dump({"rules_version": "v1", "rules": rules}, allow_unicode=True),
        encoding="utf-8",
    )


def test_router_selects_highest_priority_compiled_rule(tmp_path: Path) -> None:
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
    router = NlpRouter(NlpRoutingSettings(), compiled_rules_file=compiled)

    decision = asyncio.run(router.route("Покажи статус node3."))

    assert decision.path_id == "infra_evidence"
    assert decision.destination == "infra_evidence"
    assert decision.language == "ru"
    assert decision.matched_record_ids == ("infra:ru:1",)
    assert decision.policy == {"requires_live_evidence": True}


def test_router_keeps_generic_fallback_when_no_pattern_matches(tmp_path: Path) -> None:
    compiled = tmp_path / "routes.yml"
    _write_rules(compiled, [])
    router = NlpRouter(NlpRoutingSettings(), compiled_rules_file=compiled)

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

    result = compile_datasets(source.parent, output, rules_version="v1")

    assert len(result["rules"]) == 1
    assert result["rules"][0]["pattern"][0] == {"LOWER": "объясни"}
    assert yaml.safe_load(output.read_text(encoding="utf-8"))["rules_version"] == "v1"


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

    compiled = compile_datasets(source.parent, tmp_path / "routes.yml", rules_version="v1")

    assert compiled["rules"][0]["policy"] == {
        "delegation_level": "E3",
        "requires_live_evidence": True,
    }
