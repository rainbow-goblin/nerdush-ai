from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from nerdush.agent.context_broker import RequestUnderstanding
from nerdush.agent.service import AgentService
from nerdush.config import AgentSettings
from nerdush.models import ResolvedChatCandidate
from nerdush.observability import (
    ORCHESTRATION_PROFILE,
    RequestTimingRegistry,
    build_orchestration_baseline,
    orchestration_trace_context,
    record_evidence_manifest,
    record_understanding_provenance,
)
from nerdush.tool_runtime import (
    evidence_manifest,
    mark_visible,
    record_call,
    remember_entry,
    remember_model_view,
    tool_request_scope,
)


class BaselineModels:
    # Initialize BaselineModels from the supplied settings and collaborators.
    def __init__(self, candidates: list[ResolvedChatCandidate] | None = None) -> None:
        self.defaults = SimpleNamespace(
            system_prompt="STATIC",
            options={},
            temperature=None,
            mode="tool_agent",
        )
        self.candidates = candidates or [
            ResolvedChatCandidate("primary", "fireworks_primary")
        ]

    # Set up the test scenario for connection.
    def connection(self, _name):
        return SimpleNamespace(driver="fireworks")

    # Set up the test scenario for model.
    def model(self, _name):
        return SimpleNamespace(mode="tool_agent", options={})

    # Resolve chat candidates.
    def resolve_chat_candidates(self, *_args, **_kwargs):
        return list(self.candidates)


# Set up the test scenario for sessions.
def _sessions():
    return SimpleNamespace(
        load=AsyncMock(return_value=[]),
        load_context=AsyncMock(return_value={}),
        append_turn=AsyncMock(),
        save_context=AsyncMock(),
        record_llm_usage=AsyncMock(),
    )


# Set up the test scenario for service.
def _service(
    *,
    candidates: list[ResolvedChatCandidate] | None = None,
    tools: list | None = None,
) -> AgentService:
    return AgentService(
        settings=AgentSettings(),
        models=BaselineModels(candidates),
        sessions=_sessions(),
        tools=tools or [],
    )


# Set up the test scenario for baseline record.
def _baseline_record(caplog) -> dict[str, object]:
    message = next(
        record.message
        for record in reversed(caplog.records)
        if record.message.startswith("ORCHESTRATION_BASELINE ")
    )
    return json.loads(message.removeprefix("ORCHESTRATION_BASELINE "))


# Set up the test scenario for conversation then.
def _conversation_then(answer: str):
    # Invoke the requested value.
    def invoke(*_args, **kwargs):
        if str(kwargs.get("log_profile", "")).startswith("request-understanding:"):
            return AIMessage(
                content=RequestUnderstanding(
                    request_type="conversation",
                    objective="ordinary conversation",
                    confidence=0.99,
                    explanation="test classifier result",
                ).model_dump_json()
            )
        return AIMessage(content=answer)

    return invoke


# Regression case: understanding provenance is request local and content free.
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


# Regression case: normal conversation emits comparable baseline.
def test_normal_conversation_emits_comparable_baseline(caplog) -> None:
    service = _service()
    service._invoke = AsyncMock(side_effect=_conversation_then("Короткий ответ."))

    with caplog.at_level(logging.INFO, logger="nerdush.orchestration"):
        answer = asyncio.run(
            service.respond("thread-baseline", "Обычный разговор", request_id="r-normal")
        )

    payload = _baseline_record(caplog)
    assert answer == "Короткий ответ."
    assert payload["schema_version"] == 8
    assert payload["orchestration_profile"] == ORCHESTRATION_PROFILE
    assert payload["success"] is True
    assert payload["failure_type"] == ""
    # A catalog miss runs understand_request before the response model, and
    # the fake classifier returns a valid structured conversation decision.
    assert payload["models"]["attempt_count"] == 2
    assert payload["models"]["fallback_count"] == 0
    assert payload["models"]["attempts"][0]["label"].startswith(
        "request-understanding:"
    )
    assert payload["models"]["attempts"][-1]["outcome"] == "success"
    assert payload["tools"]["total_calls"] == 0
    assert "understand_request" in {
        item["name"] for item in payload["nodes"]["outcomes"]
    }
    assert payload["nodes"]["failed_count"] == 0
    # route_request still reports the compiled router's own verdict; the
    # decision understand_request produces afterwards overwrites it in state.
    assert payload["routing"]["path_id"] == "llm_conversation"
    assert payload["routing"]["destination"] == "conversation"
    assert payload["routing"]["decision_status"] == "selected"
    assert payload["routing"]["policy"]["requires_live_evidence"] is False
    assert payload["persistence"]["completed"] is True
    assert "validation" not in payload
    assert {
        "thread_lock_wait",
        "agent_slot_wait",
        "session_context",
        "model_invoke",
        "persist",
        "graph_total",
        "request_total",
    } <= payload["timings_ms"].keys()
    service.sessions.append_turn.assert_awaited_once()


# Regression case: provider fallback is visible without changing result.
def test_provider_fallback_is_visible_without_changing_result(caplog) -> None:
    candidates = [
        ResolvedChatCandidate("primary", "fireworks_primary"),
        ResolvedChatCandidate("fallback", "fireworks_fallback"),
    ]
    service = _service(candidates=candidates)
    # This test is about provider failover inside `respond`, so keep the
    # request-understanding classifier out of the scripted side_effect list.
    # A catalog miss now reaches understand_request, and leaving the
    # classifier enabled would consume the two scripted responses before
    # respond ever runs.
    service.context_broker = service.context_broker.model_copy(
        update={"classifier_enabled": False}
    )
    service.models.model = lambda _name: SimpleNamespace(
        mode="plain_chat", options={}
    )
    service._invoke = AsyncMock(
        side_effect=[RuntimeError("provider unavailable"), AIMessage(content="Fallback")]
    )

    with caplog.at_level(logging.INFO, logger="nerdush.orchestration"):
        answer = asyncio.run(
            service.respond("thread-fallback", "Продолжай", request_id="r-fallback")
        )

    payload = _baseline_record(caplog)
    assert answer == "Fallback"
    assert payload["models"]["fallback_count"] == 1
    assert payload["models"]["model_call_count"] == 1
    assert [item["outcome"] for item in payload["models"]["attempts"]] == [
        "failed",
        "success",
    ]
    assert payload["models"]["attempts"][0]["error_type"] == "RuntimeError"
    assert payload["final"]["model"] == "fallback"


# Regression case: explicit escalation levels preserve delegated final.
@pytest.mark.parametrize("level", ["E2", "E3", "E4"])
def test_explicit_escalation_levels_preserve_delegated_final(level: str) -> None:
    # Set up the test scenario for consult.
    async def consult(arguments):
        return json.dumps(
            {
                "delegated_final": True,
                "level": arguments["level"],
                "profile": f"baseline_{arguments['level'].lower()}",
                "evidence_ids": [],
                "answer": f"Итог {arguments['level']}",
            },
            ensure_ascii=False,
        )

    tool = SimpleNamespace(name="consult_model", ainvoke=AsyncMock(side_effect=consult))
    service = _service(tools=[tool])
    service._invoke = AsyncMock(return_value=AIMessage(content="primary"))
    state = {
        "request_id": f"r-{level.lower()}",
        "thread_id": "thread-escalation",
        "user_text": f"Выполни анализ уровня {level}.",
        "messages": [],
        "context": {},
        "catalog_context": "",
        "retrieval_context": "",
        "requested_delegation_level": level,
        "delegation_evidence_required": False,
        "answer": "",
    }

    with tool_request_scope(state["request_id"], user_text=state["user_text"]):
        result = asyncio.run(service._respond_node(state))

    assert result["answer"] == f"Итог {level}"
    assert result["messages"][-1].additional_kwargs["delegation_level"] == level
    assert tool.ainvoke.await_args.args[0]["level"] == level


# Regression case: tool and evidence metrics are bounded and content free.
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


# Regression case: hard failure emits failure baseline without persistence.
def test_hard_failure_emits_failure_baseline_without_persistence(caplog) -> None:
    service = _service()
    service.models.candidates = []
    service.context_broker = service.context_broker.model_copy(
        update={"classifier_enabled": False}
    )

    with (
        caplog.at_level(logging.INFO, logger="nerdush.orchestration"),
        pytest.raises(RuntimeError, match="No configured chat model"),
    ):
        asyncio.run(
            service.respond("thread-failure", "test", request_id="r-failure")
        )

    payload = _baseline_record(caplog)
    assert payload["success"] is False
    assert payload["failure_type"] == "RuntimeError"
    assert payload["models"]["attempt_count"] == 0
    assert payload["persistence"]["completed"] is False
