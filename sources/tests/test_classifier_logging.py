"""Classifier diagnostics preserve behavior and allow independent content controls."""

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from test_agent_service import runtime as runtime  # noqa: PLC0414

from nerdush.agent.intent import RequestUnderstanding
from nerdush.config import ClassifierLoggingSettings, load_settings
from nerdush.observability.classifier_logging import ClassifierDiagnostics
from nerdush.persona import PersonaSettings, load_persona_settings


def events(caplog):
    """Read only the dedicated logger, independently of general LLM diagnostics."""
    return [json.loads(record.getMessage()) for record in caplog.records
            if record.name == "nerdush.classifier"]


def enable(agent, **settings):
    """Enable per-agent diagnostics without modifying the scripted provider."""
    agent.classifier_diagnostics = ClassifierDiagnostics(
        ClassifierLoggingSettings(enabled=True, **settings)
    )


def test_disabled_logging_emits_nothing(caplog):
    diagnostics = ClassifierDiagnostics(ClassifierLoggingSettings(enabled=False, content=True))
    diagnostics.emit("classifier_result", source="llm", content={"objective": "private"})
    assert events(caplog) == []


def test_metadata_only_logging_never_exposes_input_or_result(caplog):
    diagnostics = ClassifierDiagnostics(ClassifierLoggingSettings(enabled=True, content=False))
    diagnostics.emit("classifier_result", source="llm", confidence=.9,
                     content={"objective": "private request", "password": "private-password"})
    event = events(caplog)[0]
    assert event["source"] == "llm" and event["confidence"] == .9
    assert "content" not in event and "private" not in caplog.text


def test_secret_redaction_and_valid_json_content_limit(caplog):
    diagnostics = ClassifierDiagnostics(ClassifierLoggingSettings(
        enabled=True, content=True, max_content_chars=100))
    diagnostics.emit("classifier_result", content={"parameters": {"client_secret": "private-value"},
        "response": '{"password": "private-password"}', "text": "x" * 300})
    event = events(caplog)[0]
    assert "private-value" not in caplog.text and "private-password" not in caplog.text
    assert event["content"]["truncated"] is True
    assert len(event["content"]["preview"]) == 100


def test_level_suppresses_success_and_retains_warning(caplog):
    diagnostics = ClassifierDiagnostics(ClassifierLoggingSettings(enabled=True, level="WARNING"))
    diagnostics.emit("classifier_result", source="llm")
    diagnostics.emit("classifier_response", error=True, error_type="ValidationError")
    assert [item["event"] for item in events(caplog)] == ["classifier_response"]


def test_debug_logger_is_independent_of_root_level(caplog):
    diagnostics = ClassifierDiagnostics(ClassifierLoggingSettings(enabled=True, level="DEBUG"))
    assert logging.getLogger("nerdush.classifier").level == logging.DEBUG
    diagnostics.emit("classifier_result", source="llm")
    assert events(caplog)[0]["source"] == "llm"


def test_current_config_enables_classifier_diagnostics(monkeypatch):
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    settings = load_settings(Path(__file__).parents[1] / "config.yml")
    assert settings.logging.classifier.enabled
    assert settings.logging.classifier.content
    assert not settings.logging.classifier.history
    assert settings.logging.classifier.max_content_chars == 8000
    with pytest.raises(ValueError):
        ClassifierLoggingSettings(max_content_chars=0)
    with pytest.raises(ValueError):
        ClassifierLoggingSettings(level="NOT_A_LEVEL")


async def test_llm_result_and_applied_policy_correlate_with_request(runtime, caplog):
    agent, model, _, _ = runtime
    enable(agent, content=True)
    assert await agent.respond("telegram:1:2:s", "hello", request_id="classifier-test") == "Привет."
    records = events(caplog)
    assert all(item["request_id"] == "classifier-test" for item in records)
    result = next(item for item in records if item["event"] == "classifier_result")
    assert result["source"] == "llm" and result["model"] == "main"
    assert result["content"]["objective"] == "hello" and result["confidence"] == .99
    applied = next(item for item in records if item["event"] == "classifier_applied")
    assert applied["actual_level"] == "E0" and applied["tools"] == ["query_topology2", "query_monitoring_problems"]
    assert len(model._seen) == 2


async def test_cache_hit_logged_without_extra_classifier_call(runtime, caplog):
    agent, model, _, _ = runtime
    enable(agent)
    hit = SimpleNamespace(understanding=RequestUnderstanding(request_type="conversation", confidence=.99),
                          cache_id="cache-one", similarity=.99)
    agent.understanding_cache = SimpleNamespace(lookup=AsyncMock(return_value=SimpleNamespace(hit=hit)),
                                              store=AsyncMock())
    await agent.respond("telegram:1:2:s", "hello")
    result = next(item for item in events(caplog) if item["event"] == "classifier_result")
    assert result["source"] == "semantic_cache" and result["cache_entry_id"] == "cache-one"
    assert result["cache_similarity"] == .99
    assert not any(item["event"] == "classifier_call" for item in events(caplog))
    assert len(model._seen) == 1


async def test_cache_miss_and_store_outcome_logged(runtime, caplog):
    agent, _, _, _ = runtime
    enable(agent)
    agent.understanding_cache = SimpleNamespace(lookup=AsyncMock(return_value=SimpleNamespace(hit=None)),
                                              store=AsyncMock(return_value=True))
    await agent.respond("telegram:1:2:s", "hello")
    records = events(caplog)
    assert any(item["event"] == "classifier_cache" and item["status"] == "miss" for item in records)
    assert any(item["event"] == "classifier_cache_store" and item["stored"] for item in records)


async def test_classifier_failure_keeps_answer_and_logs_raw_invalid_output(runtime, caplog, monkeypatch):
    agent, _, _, _ = runtime
    enable(agent, content=True)
    original = agent._agent

    def choose(*args, **kwargs):
        if kwargs.get("system_prompt") == agent.routing_system_prompt:
            return SimpleNamespace(ainvoke=AsyncMock(return_value={"messages": [AIMessage(content="invalid JSON")]}))
        return original(*args, **kwargs)

    monkeypatch.setattr(agent, "_agent", choose)
    assert await agent.respond("telegram:1:2:s", "hello") == "Привет."
    records = events(caplog)
    failed = next(item for item in records if item["event"] == "classifier_response")
    assert failed["status"] == "error" and failed["error_type"] == "ValidationError"
    assert failed["content"]["response"] == "invalid JSON"
    assert next(item for item in records if item["event"] == "classifier_result")["source"] == "fallback"


async def test_cache_error_is_visible_and_does_not_block_classifier(runtime, caplog):
    agent, model, _, _ = runtime
    enable(agent)
    agent.understanding_cache = SimpleNamespace(lookup=AsyncMock(side_effect=RuntimeError("unavailable")),
                                              store=AsyncMock(return_value=False))
    assert await agent.respond("telegram:1:2:s", "hello") == "Привет."
    assert any(item["event"] == "classifier_cache" and item["status"] == "error" for item in events(caplog))
    assert len(model._seen) == 2


async def test_history_content_requires_both_switches(runtime, caplog):
    agent, _, sessions, _ = runtime
    history = [{"user_request": "previous private request", "understanding": {"objective": "old"}}]
    sessions.load_context.return_value = {"understanding_history": history}
    enable(agent, content=True, history=True)
    await agent.respond("telegram:1:2:s", "hello")
    start = next(item for item in events(caplog) if item["event"] == "classifier_start")
    assert start["content"]["interpretation_history"][0]["user_request"] == "previous private request"
    caplog.clear()
    enable(agent, content=False, history=True)
    await agent.respond("telegram:1:2:s", "hello")
    assert all("content" not in item for item in events(caplog))


async def test_disabled_classifier_and_deterministic_bypass_are_distinct(runtime, caplog):
    agent, _, _, _ = runtime
    enable(agent)
    agent.context_broker = agent.context_broker.model_copy(update={"classifier_enabled": False})
    await agent.respond("telegram:1:2:s", "hello")
    assert next(item for item in events(caplog) if item["event"] == "classifier_result")["source"] == "disabled"
    caplog.clear()
    agent.nlp_router = SimpleNamespace(detect_language=lambda text: ("ru", 1),
        route=AsyncMock(return_value=SimpleNamespace(as_dict=lambda: {
            "decision_status": "selected", "destination": "execute_action", "route_plan": [
                {"action_id": "host_logs_today", "slots": {"host": "alpha"}}]})))
    await agent.respond("telegram:1:2:s", "логи alpha")
    assert [item["event"] for item in events(caplog)] == ["classifier_bypass"]


async def test_applied_persona_reports_manual_override(runtime, caplog):
    agent, _, sessions, _ = runtime
    root = Path(__file__).parents[1]
    agent.settings.persona = PersonaSettings.model_validate(load_persona_settings({"enabled": True,
        "catalog_file": "prompts/roles/catalog.yml", "styles_file": "prompts/styles.yml"}, relative_to=root))
    sessions.metadata.return_value = {"conversation_id": "telegram:1:0:2"}
    sessions.persona_preferences = AsyncMock(return_value={"role": "mentor", "style": "friendly"})
    enable(agent)
    await agent.respond("telegram:1:2:s", "hello")
    applied = next(item for item in events(caplog) if item["event"] == "classifier_applied")
    assert applied["persona"]["role"] == "mentor" and applied["persona"]["role_source"] == "manual"
    assert applied["persona"]["style"] == "friendly"
