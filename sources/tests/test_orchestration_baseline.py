"""Comparable orchestration metrics for the topology2 E0 runtime."""
from __future__ import annotations

import json
import logging

import pytest
from nerdush.models import ResolvedChatCandidate
from nerdush.observability import (
    ORCHESTRATION_PROFILE, RequestTimingRegistry, build_orchestration_baseline,
    orchestration_trace_context, record_evidence_manifest, record_understanding_provenance,
)
from nerdush.tool_runtime import (
    evidence_manifest, mark_visible, record_call, remember_entry,
    remember_model_view, tool_request_scope,
)
from test_agent_service import ScriptedModel, runtime as _runtime

e0_runtime = _runtime


def _baseline_record(caplog):
    message = next(record.message for record in reversed(caplog.records)
                   if record.message.startswith("ORCHESTRATION_BASELINE "))
    return json.loads(message.removeprefix("ORCHESTRATION_BASELINE "))


async def test_normal_e0_conversation_emits_comparable_baseline(e0_runtime, caplog):
    service, _, sessions, _ = e0_runtime
    with caplog.at_level(logging.INFO, logger="nerdush.orchestration"):
        answer = await service.respond("telegram:1:2:baseline", "Обычный разговор", request_id="r-normal")
    payload = _baseline_record(caplog)
    assert answer == "Привет."
    assert payload["schema_version"] == 8
    assert payload["orchestration_profile"] == ORCHESTRATION_PROFILE
    assert payload["success"] is True and payload["failure_type"] == ""
    assert payload["models"]["attempt_count"] == 2
    assert payload["models"]["fallback_count"] == 0
    assert payload["tools"]["total_calls"] == 0
    assert {"route_llm", "respond", "present_answer"} <= {
        item["name"] for item in payload["nodes"]["outcomes"]}
    assert payload["nodes"]["failed_count"] == 0
    assert payload["routing"]["destination"] == "e0"
    assert payload["routing"]["profile"] == "E0"
    assert payload["persistence"]["completed"] is True
    assert {"thread_lock_wait", "agent_slot_wait", "persist", "graph_total", "request_total"} <= payload["timings_ms"].keys()
    sessions.append_turn.assert_awaited_once()


async def test_e0_provider_fallback_is_visible_without_changing_result(e0_runtime, caplog):
    service, model, _, _ = e0_runtime
    class FailedModel(ScriptedModel):
        def _generate(self, *args, **kwargs):
            raise RuntimeError("provider unavailable")
    failed = FailedModel()
    service.context_broker = service.context_broker.model_copy(update={"classifier_enabled": False})
    service.models.resolve_chat_candidates = lambda *args, **kwargs: [
        ResolvedChatCandidate("primary", "openai"), ResolvedChatCandidate("fallback", "openai")]
    service.models.chat = lambda name, *args, **kwargs: failed if name == "primary" else model
    with caplog.at_level(logging.INFO, logger="nerdush.orchestration"):
        answer = await service.respond("telegram:1:2:fallback", "Продолжай", request_id="r-fallback")
    payload = _baseline_record(caplog)
    assert answer == "Привет."
    assert payload["models"]["fallback_count"] == 1
    assert [item["outcome"] for item in payload["models"]["attempts"]] == ["failed", "success"]
    assert payload["models"]["attempts"][0]["error_type"] == "RuntimeError"
    assert payload["final"]["model"] == "fallback"


async def test_hard_failure_emits_failure_baseline_without_persistence(e0_runtime, caplog):
    service, _, sessions, graph = e0_runtime
    service.context_broker = service.context_broker.model_copy(update={"classifier_enabled": False})
    def unavailable(*args, **kwargs):
        raise RuntimeError("No configured chat model")
    service.models.resolve_chat_candidates = unavailable
    with caplog.at_level(logging.INFO, logger="nerdush.orchestration"), pytest.raises(RuntimeError, match="No configured chat model"):
        await service.respond("telegram:1:2:failure", "test", request_id="r-failure")
    payload = _baseline_record(caplog)
    assert payload["success"] is False and payload["failure_type"] == "RuntimeError"
    assert payload["models"]["attempt_count"] == 0
    assert payload["persistence"]["completed"] is False
    sessions.append_turn.assert_not_awaited()
    assert not graph.active_scopes and not graph.results

def test_understanding_provenance_is_request_local_and_content_free() -> None:
    with orchestration_trace_context("receipt-request") as trace:
        record_understanding_provenance(
            source="semantic_cache",
            cache_entry_id="cache-123",
            cache_similarity=0.987,
            request_type="infrastructure_query",
            language="en",
            prompt_version="understand-v2",
            catalog_version="tool-catalog-v1",
            schema_version="v2",
        )

    assert trace.understanding == {
        "source": "semantic_cache",
        "cache_entry_id": "cache-123",
        "cache_similarity": 0.987,
        "request_type": "infrastructure_query",
        "language": "en",
        "prompt_version": "understand-v2",
        "catalog_version": "tool-catalog-v1",
        "schema_version": "v2",
    }


def test_tool_and_evidence_metrics_are_bounded_and_content_free() -> None:
    registry = RequestTimingRegistry()
    registry.start("r-tools", "thread-tools")
    registry.add("r-tools", "persist", 0.1)

    with (
        orchestration_trace_context("r-tools") as trace,
        tool_request_scope("r-tools", user_text="secret user text"),
    ):
        arguments = {"host": "secret-host", "password": "secret-password"}
        entry = remember_entry(
            name="get_host_context",
            arguments=arguments,
            payload="secret evidence payload",
            payload_chars=23,
            baseline_chars=23,
            encoding="json",
            visible_to_model=False,
        )
        assert entry is not None
        mark_visible("get_host_context", arguments)
        remember_model_view(entry, payload='{"state":"UP"}')
        record_evidence_manifest(evidence_manifest())
        for cache_hit in (False, True):
            record_call(
                name="get_host_context",
                arguments=arguments,
                evidence_id=entry.evidence_id,
                cache_hit=cache_hit,
                returned_reference=cache_hit,
                result_chars=10,
                baseline_result_chars=23,
                duration_ms=1,
            )

    payload = build_orchestration_baseline(
        trace=trace,
        timing=registry.finish("r-tools", success=True),
        usage={},
        success=True,
    )
    serialized = json.dumps(payload, ensure_ascii=False)
    assert payload["tools"] == {
        "total_calls": 2,
        "by_name": {"get_host_context": 2},
        "cache_hits": 1,
        "reference_returns": 1,
        "repeated_calls": 1,
    }
    assert payload["evidence"]["visible_ids"] == ["E2"]
    assert payload["evidence"]["records"][0]["status"] == "ok"
    assert payload["evidence"]["records"][0]["source"] == "checkmk"
    assert "secret-host" not in serialized
    assert "secret-password" not in serialized
    assert "secret evidence payload" not in serialized
    assert "secret user text" not in serialized

