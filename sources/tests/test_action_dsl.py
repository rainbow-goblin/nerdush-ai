from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from pydantic import BaseModel

from nerdush.agent.service import AgentService
from nerdush.config import NlpRoutingSettings
from nerdush.routing import ActionExecutor, NlpRouter
from nerdush.routing.action_dsl import ActionDefinitionError, _render
from nerdush.routing.linguistic_backend import AnalysisDocument, AnalyzedToken
from nerdush.routing.nlp_compile import compile_action_catalog


class _QueryArguments(BaseModel):
    operation: str
    view: str = "summary"


class _QueryTool:
    name = "query_infrastructure"
    args_schema = _QueryArguments

    # Set up the test scenario for ainvoke.
    async def ainvoke(self, arguments: dict) -> str:
        assert arguments == {"operation": "monitoring_overview", "view": "summary"}
        return json.dumps(
            {
                "source_tool": "get_monitoring_summary",
                "result": {
                    "hosts": {"up": 9, "down": 1, "unreachable": 0, "problem": 1},
                    "services": {
                        "ok": 90,
                        "warn": 2,
                        "crit": 1,
                        "unknown": 0,
                        "problem": 3,
                    },
                },
            }
        )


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


# Regression case: action executor calls declared tool and renders without llm.
def test_action_executor_calls_declared_tool_and_renders_without_llm() -> None:
    executor = ActionExecutor(
        {"monitoring_summary": _monitoring_action()},
        {"query_infrastructure": _QueryTool()},
    )
    executor.validate_runtime_tools()

    result = asyncio.run(
        executor.execute(
            [{"action_id": "monitoring_summary", "slots": {}}],
            language="ru",
        )
    )

    assert result.status == "completed"
    assert "Сводка мониторинга" in result.answer
    assert "Хосты    9" in result.answer
    assert "```text" in result.answer
    assert [item["step_id"] for item in result.trace] == ["collect", "render"]
    assert result.trace[0]["argument_keys"] == ["operation", "view"]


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


# Regression case: langgraph routes action results to sanitizer or explanation.
def test_langgraph_routes_action_results_to_sanitizer_or_explanation() -> None:
    service = AgentService.__new__(AgentService)
    service.settings = SimpleNamespace(nlp_routing=SimpleNamespace(enabled=True))

    assert (
        service._route_after_decision(
            {
                "route_decision": {
                    "decision_status": "selected",
                    "path_id": "host_status",
                    "destination": "deterministic_action",
                }
            }
        )
        == "action"
    )
    assert (
        service._route_after_action_execution(
            {"action_execution": {"status": "completed"}}
        )
        == "sanitize"
    )
    assert (
        service._route_after_action_execution(
            {"action_execution": {"status": "failed"}}
        )
        == "explain"
    )


# Regression case: monitoring status report renders summary and critical alert table.
def test_monitoring_status_report_renders_summary_and_critical_alert_table() -> None:
    output = _render(
        "monitoring_status_report_v1",
        {
            "language": "en",
            "summary": {
                "hosts": {"up": 93, "down": 0, "unreachable": 0, "pending": 0},
                "services": {"ok": 3872, "warn": 18, "crit": 7, "unknown": 0},
            },
            "critical": [
                {
                    "host_name": "worker6-hpc",
                    "description": "Check_MK Agent",
                    "state_age_seconds": 3900,
                    "plugin_output": "Agent connection failed",
                }
            ],
            "analysis": {
                "delegated_final": True,
                "answer": "- worker6-hpc — Check_MK Agent; connection failure has lasted 1h 5m.",
            },
        },
    )

    assert "Hosts: UP 93 | DOWN 0 | UNREACHABLE 0 | PENDING 0" in output
    assert "Services: OK 3872 | WARN 18 | CRIT 7 | UNKNOWN 0" in output
    assert "Critical services:" in output
    assert (
        "- worker6-hpc — Check_MK Agent; connection failure has lasted 1h 5m." in output
    )
    assert "worker6-hpc" in output
    assert "```" not in output
    assert "Risk outlook" not in output
    assert "Agent connection failed" not in output


class _LlmArguments(BaseModel):
    level: str
    task: str
    action_evidence: dict | list | None = None


class _TableTool:
    name = "get_critical_services"
    args_schema = type("TableArgs", (), {"model_fields": {}})

    # Set up the test scenario for ainvoke.
    async def ainvoke(self, arguments: dict) -> str:
        assert arguments == {}
        return json.dumps(
            {
                "format": "table-v1",
                "columns": ["host_name", "description", "state_age_seconds"],
                "rows": [["worker6-hpc", "Check_MK Agent", 3900]],
            }
        )


class _LlmTool:
    name = "consult_model"
    args_schema = _LlmArguments

    # Set up the test scenario for ainvoke.
    async def ainvoke(self, arguments: dict) -> str:
        assert arguments["action_evidence"] == {
            "critical_services": [
                {
                    "host_name": "worker6-hpc",
                    "description": "Check_MK Agent",
                    "state_age_seconds": 3900,
                }
            ]
        }
        return json.dumps({"delegated_final": True, "answer": "Risk may be elevated."})


# Regression case: llm step receives explicit normalized action evidence.
def test_llm_step_receives_explicit_normalized_action_evidence() -> None:
    action = {
        "schema": "nerdush-action/v2",
        "action_id": "risk",
        "slots": {},
        "steps": [
            {
                "id": "critical",
                "type": "tool",
                "tool": "get_critical_services",
                "arguments": {},
            },
            {
                "id": "risk",
                "type": "llm",
                "tool": "consult_model",
                "arguments": {"level": "E2", "task": "Assess risk."},
                "evidence": {"critical_services": "$steps.critical"},
            },
        ],
        "result": {"source": "$steps.risk.answer", "allow_llm": True},
        "limits": {"max_tool_calls": 2, "timeout_seconds": 10},
    }
    executor = ActionExecutor(
        {"risk": action},
        {"get_critical_services": _TableTool(), "consult_model": _LlmTool()},
    )

    result = asyncio.run(
        executor.execute([{"action_id": "risk", "slots": {}}], language="en")
    )

    assert result.status == "completed"
    assert result.answer == "Risk may be elevated."


# Regression case: monitoring status report uses bounded llm digest.
def test_monitoring_status_report_uses_bounded_llm_digest() -> None:
    output = _render(
        "monitoring_status_report_v1",
        {
            "language": "en",
            "summary": {
                "hosts": {"up": 93, "down": 0, "unreachable": 0, "pending": 0},
                "services": {"ok": 3872, "warn": 18, "crit": 2, "unknown": 0},
            },
            "analysis": {
                "delegated_final": True,
                "answer": "\n".join(f"- alert {index}" for index in range(1, 60)),
            },
        },
    )

    assert "**Critical services:**" in output
    assert "- alert 50" in output
    assert "- alert 51" not in output
    assert "```" not in output


# Regression case: host status renderer uses the decorated state name.
@pytest.mark.parametrize(
    ("state_name", "expected_label", "expected_emoji"),
    [
        ("UP", "UP", "🟢"),
        ("DOWN", "DOWN", "🔴"),
        ("UNREACHABLE", "UNREACHABLE", "🟠"),
        # PENDING is a real Livestatus host state (freshly added, not yet
        # checked). The numeric-code table this replaced had no entry for
        # it and silently rendered it as UNKNOWN instead.
        ("PENDING", "PENDING", "⚪"),
    ],
)
def test_host_status_renderer_uses_the_decorated_state_name(
    state_name: str, expected_label: str, expected_emoji: str
) -> None:
    output = _render(
        "host_status_v1",
        {
            "language": "en",
            "data": {
                "records": [
                    {
                        "canonical_host": "node9",
                        "sections": {
                            "status": {
                                "result": {
                                    "found": True,
                                    "host": {"state_name": state_name},
                                    "services": [],
                                }
                            },
                            "problems": {"result": []},
                        },
                    }
                ]
            },
        },
    )
    assert f"{expected_emoji} **{expected_label}**" in output


# Regression case: host status renderer reports problems unavailable when check failed.
def test_host_status_renderer_reports_problems_unavailable_when_check_failed() -> None:
    # "problems" missing from sections entirely -- the underlying check did
    # not run, as opposed to running and finding nothing. Silently omitting
    # the block made the two indistinguishable.
    output = _render(
        "host_status_v1",
        {
            "language": "ru",
            "data": {
                "records": [
                    {
                        "canonical_host": "node9",
                        "sections": {
                            "status": {
                                "result": {
                                    "found": True,
                                    "host": {"state_name": "UP"},
                                    "services": [],
                                }
                            },
                        },
                    }
                ]
            },
        },
    )
    assert "**Проблемы:**\nнедоступно" in output


# Regression case: host status renderer reports unavailable load without projection.
def test_host_status_renderer_reports_unavailable_load_without_projection() -> None:
    # No "evidence" key at all: the project_resources step's output is
    # missing entirely. The old behaviour scanned perf_data/plugin_output
    # with a regex to estimate numbers anyway -- that violated the evidence
    # provenance contract (regex-over-raw-text) and is gone. The section now
    # honestly reports itself unavailable instead.
    output = _render(
        "host_status_v1",
        {
            "language": "ru",
            "data": {
                "records": [
                    {
                        "canonical_host": "intkvm1",
                        "platform": "linux",
                        "sections": {
                            "status": {
                                "result": {
                                    "found": True,
                                    "host": {"state": 0, "state_name": "UP", "address": "192.168.55.243"},
                                    "services": [
                                        {
                                            "description": "CPU utilization",
                                            "state": 0,
                                            "perf_data": "util=2.21%;80;90;0;100",
                                        },
                                        {
                                            "description": "Memory",
                                            "state": 0,
                                            "plugin_output": "RAM used: 43.81%",
                                        },
                                        {
                                            "description": "Filesystem /mnt/vmstore/vm",
                                            "state": 0,
                                            "perf_data": "used=62.09%;80;90;0;100",
                                        },
                                    ],
                                }
                            },
                            "problems": {"result": []},
                        },
                    }
                ]
            },
        },
    )

    assert "**Нагрузка:** недоступно" in output
    # None of the raw perf_data/plugin_output figures leak through.
    assert "2.21" not in output
    assert "43.81" not in output
    assert "62.09" not in output
    assert "**Сервисы:** **OK 3** | WARN 0 | CRIT 0 | UNKNOWN 0" in output
    assert "Текущих проблем нет." in output


# Regression case: host status renderer shows resource load from projection.
def test_host_status_renderer_shows_resource_load_from_projection() -> None:
    output = _render(
        "host_status_v1",
        {
            "language": "ru",
            "data": {
                "records": [
                    {
                        "canonical_host": "intkvm1",
                        "platform": "linux",
                        "sections": {
                            "status": {
                                "result": {
                                    "found": True,
                                    "host": {"state": 0, "state_name": "UP", "address": "192.168.55.243"},
                                    "services": [
                                        {"description": "CPU utilization", "state": 0},
                                        {"description": "Memory", "state": 0},
                                        {
                                            "description": "Filesystem /mnt/vmstore/vm",
                                            "state": 0,
                                        },
                                    ],
                                }
                            },
                            "problems": {"result": []},
                        },
                    }
                ]
            },
            "evidence": {
                "schema": "nerdush-evidence-projection/v1",
                "records": {
                    "intkvm1": {
                        "checkmk.resources.summary": {
                            "status": "present",
                            "value": {
                                "cpu": {"status": "present", "used_percent": 2.21},
                                "memory": {"status": "present", "used_percent": 43.81},
                                "storage": {
                                    "filesystems": [
                                        {"used_percent": 31.4, "mount": "/"},
                                        {
                                            "used_percent": 62.09,
                                            "mount": "/mnt/vmstore/vm",
                                        },
                                    ]
                                },
                            },
                        }
                    }
                },
            },
        },
    )

    assert (
        "**Нагрузка:** CPU **2,21%** | ОЗУ **43,81%** | ФС /mnt/vmstore/vm **62,09%**"
    ) in output


# Regression case: host status renderer prefers registered memory projection.
def test_host_status_renderer_prefers_registered_memory_projection() -> None:
    path = "checkmk.services[Memory].metrics[mem_used_percent].value"
    output = _render(
        "host_status_v1",
        {
            "language": "en",
            "data": {
                "records": [
                    {
                        "canonical_host": "worker4-hpc",
                        "sections": {
                            "status": {
                                "result": {
                                    "found": True,
                                    "host": {"state": 0, "state_name": "UP"},
                                    "services": [
                                        {
                                            "description": "Memory",
                                            "state": 0,
                                            "plugin_output": "RAM used: 99%",
                                        }
                                    ],
                                }
                            },
                            "problems": {"result": []},
                        },
                    }
                ]
            },
            "evidence": {
                "schema": "nerdush-evidence-projection/v1",
                "records": {
                    "worker4-hpc": {
                        path: {
                            "status": "present",
                            "value": 5.58,
                            "unit": "percent",
                        }
                    }
                },
            },
        },
    )

    assert "RAM **5.58%**" in output
    assert "99%" not in output


# Regression case: compare hosts renderer preserves symmetric projected values.
def test_compare_hosts_renderer_preserves_symmetric_projected_values() -> None:
    used = "checkmk.services[Memory].metrics[mem_used_percent].value"
    total = "checkmk.services[Memory].metrics[mem_total].value"
    output = _render(
        "compare_hosts_v1",
        {
            "language": "en",
            "data": {
                "schema": "nerdush-evidence-projection/v1",
                "targets": ["worker4-hpc", "worker10-hpc"],
                "records": {
                    "worker4-hpc": {
                        used: {"status": "present", "value": 5.58, "unit": "percent"},
                        total: {
                            "status": "present",
                            "value": 405688565760,
                            "unit": "bytes",
                        },
                    },
                    "worker10-hpc": {
                        used: {
                            "status": "present",
                            "value": 6.215185,
                            "unit": "percent",
                        },
                        total: {"status": "source_failed", "reason": "checkmk_failed"},
                    },
                },
            },
        },
    )

    assert "worker4-hpc" in output
    assert "worker10-hpc" in output
    assert "5.58%" in output
    assert "6.22%" in output
    assert "377.83 GiB" in output
    assert "source_failed (checkmk_failed)" in output


# Regression case: fleet renderer is symmetric and preserves zero gpu count.
def test_fleet_renderer_is_symmetric_and_preserves_zero_gpu_count() -> None:
    output = _render(
        "fleet_resources_v1",
        {
            "language": "ru",
            "data": {
                "records": {
                    "worker4-hpc": {
                        "checkmk.host.state": {"status": "present", "value": "UP"},
                        "checkmk.resources.summary": {
                            "status": "present",
                            "value": {
                                "cpu": {"status": "present", "used_percent": 12.5},
                                "memory": {"status": "present", "used_percent": 5.58},
                                "storage": {
                                    "status": "present",
                                    "filesystems": [
                                        {"mount": "/", "used_percent": 31.4}
                                    ],
                                },
                                "gpu": {"status": "present", "devices": []},
                            },
                        },
                    },
                    "worker10-hpc": {
                        "checkmk.host.state": {"status": "source_failed"},
                        "checkmk.resources.summary": {"status": "source_failed"},
                    },
                },
                "fleet_coverage": {
                    "inventory_complete": True,
                    "monitored_hosts": 2,
                    "returned_hosts": 2,
                },
            },
        },
    )

    assert "2/2 ✓" in output
    assert "worker4-hpc" in output and "worker10-hpc" in output
    assert "12,5%" in output and "5,58%" in output
    assert "GPU" in output and " 0" in output


# Regression case: host logs renderer reports source error truthfully.
def test_host_logs_renderer_reports_source_error_truthfully() -> None:
    output = _render(
        "host_logs_v1",
        {
            "language": "ru",
            "data": {
                "records": [
                    {
                        "canonical_host": "worker4-hpc",
                        "sections": {
                            "logs": {"result": {"error": "linux_inventory_unavailable"}}
                        },
                    }
                ]
            },
        },
    )

    assert "worker4-hpc" in output
    assert "linux_inventory_unavailable" in output
    assert "не смог однозначно найти" not in output


# Regression case: host logs renderer lists today events without llm.
def test_host_logs_renderer_lists_today_events_without_llm() -> None:
    output = _render(
        "host_logs_v1",
        {
            "language": "ru",
            "data": {
                "time_window": {
                    "kind": "today",
                    "minutes": 321,
                    "timezone": "Asia/Jerusalem",
                },
                "records": [
                    {
                        "canonical_host": "worker4-hpc",
                        "sections": {
                            "logs": {
                                "result": {
                                    "data": {
                                        "events": [
                                            {
                                                "timestamp": "2026-09-07T10:00:00+0300",
                                                "severity": "info",
                                                "message": "systemd: Started worker",
                                            }
                                        ]
                                    }
                                }
                            }
                        },
                    }
                ],
            },
        },
    )

    assert "today · 321 min · Asia/Jerusalem" in output
    assert "systemd: Started worker" in output


# Regression case: host status renderer emphasizes nonzero problem counts.
def test_host_status_renderer_emphasizes_nonzero_problem_counts() -> None:
    output = _render(
        "host_status_v1",
        {
            "language": "en",
            "data": {
                "records": [
                    {
                        "canonical_host": "host01",
                        "sections": {
                            "status": {
                                "result": {
                                    "found": True,
                                    "host": {"state": 0, "state_name": "UP"},
                                    "services": [
                                        {"state": 0},
                                        {"state": 1},
                                        {"state": 2},
                                        {"state": 3},
                                    ],
                                }
                            },
                            "problems": {"result": []},
                            "topology": {
                                "result": {
                                    "nodes": [
                                        {"type": "host", "name": "host01"},
                                        {"type": "host", "name": "parent01"},
                                    ]
                                }
                            },
                        },
                    }
                ]
            },
        },
    )

    assert "**Services:** **OK 1** | **WARN 1** | **CRIT 1** | **UNKNOWN 1**" in output
    assert "**Related assets:** 2" in output


# Regression case: host group report renders typed monitoring groups.
def test_host_group_report_renders_typed_monitoring_groups() -> None:
    output = _render(
        "host_group_report_v1",
        {
            "language": "en",
            "data": {
                "selector": "monitoring.host_state",
                "host_count": 3,
                "groups": [
                    {
                        "value": "UP",
                        "hosts": ["node1", "node2"],
                        "host_objects": 2,
                        "service_objects": 0,
                    },
                    {
                        "value": "DOWN",
                        "hosts": ["node3"],
                        "host_objects": 1,
                        "service_objects": 0,
                    },
                ],
            },
        },
    )

    assert "**Grouping: `monitoring.host_state`** — 2 groups, 3 hosts" in output
    assert "**UP** (2): node1, node2" in output
    assert "**DOWN** (1): node3" in output
