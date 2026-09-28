from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage
from nerdush.agent.context_broker import RequestUnderstanding
from nerdush.agent.service import AgentService
from nerdush.config import AgentSettings
from nerdush.models import ResolvedChatCandidate
from nerdush.routing import RouteDecision


class DecompositionModels:
    # Initialize DecompositionModels from the supplied settings and collaborators.
    def __init__(self, *, candidates: list[ResolvedChatCandidate] | None = None):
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
def _service(*, shadow_router=None) -> AgentService:
    return AgentService(
        settings=AgentSettings(),
        models=DecompositionModels(),
        sessions=_sessions(),
        tools=[],
        shadow_router=shadow_router,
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


# Regression case: outer graph is linear and exposes response boundaries.
def test_outer_graph_is_linear_and_exposes_response_boundaries() -> None:
    graph = _service().graph.get_graph()

    assert list(graph.nodes) == [
        "__start__",
        "load_context",
        "detect_language",
        "route_request",
        "understand_request",
        "clarify_request",
        "execute_action",
        "resolve_target",
        "collect_evidence",
        "plan_context",
        "delegate",
        "report_provenance",
        "plan_response",
        "prepare_prompt",
        "respond",
        "sanitize_output",
        "persist",
        "__end__",
    ]
    assert {(edge.source, edge.target) for edge in graph.edges} == {
        ("__start__", "load_context"),
        ("load_context", "detect_language"),
        ("detect_language", "route_request"),
        ("route_request", "plan_response"),
        ("route_request", "understand_request"),
        ("route_request", "clarify_request"),
        ("route_request", "execute_action"),
        ("route_request", "resolve_target"),
        ("route_request", "report_provenance"),
        ("understand_request", "plan_response"),
        ("understand_request", "plan_context"),
        ("understand_request", "resolve_target"),
        ("understand_request", "clarify_request"),
        ("resolve_target", "collect_evidence"),
        ("resolve_target", "plan_context"),
        ("resolve_target", "clarify_request"),
        ("collect_evidence", "plan_response"),
        ("collect_evidence", "delegate"),
        ("plan_context", "plan_response"),
        ("plan_response", "prepare_prompt"),
        ("prepare_prompt", "respond"),
        ("respond", "sanitize_output"),
        ("delegate", "sanitize_output"),
        ("report_provenance", "sanitize_output"),
        ("clarify_request", "sanitize_output"),
        ("execute_action", "sanitize_output"),
        ("execute_action", "plan_response"),
        ("sanitize_output", "persist"),
        ("persist", "__end__"),
    }


# Regression case: decomposed graph preserves answer and reports each node.
def test_decomposed_graph_preserves_answer_and_reports_each_node(caplog) -> None:
    service = _service()
    service._invoke = AsyncMock(side_effect=_conversation_then("Короткий ответ."))

    with caplog.at_level(logging.INFO, logger="nerdush.orchestration"):
        answer = asyncio.run(
            service.respond(
                "thread-decomposition",
                "Обычный разговор",
                request_id="r-decomposition",
            )
        )

    payload = _baseline_record(caplog)
    node_names = [item["name"] for item in payload["nodes"]["outcomes"]]
    assert answer == "Короткий ответ."
    # A catalog miss now passes through understand_request before the response
    # is planned. Previously `_route_after_decision` looked a fallback decision
    # up by its `destination`, which on a fallback is the RouteDecision
    # dataclass default ("conversation") rather than anything a rule produced,
    # so this node was unreachable for every miss.
    assert node_names == [
        "load_context",
        "detect_language",
        "route_request",
        "understand_request",
        "plan_response",
        "prepare_prompt",
        "respond",
        "sanitize_output",
        "persist",
    ]
    assert payload["nodes"]["completed_count"] == 9
    assert payload["nodes"]["failed_count"] == 0
    assert all(
        item["outcome"] == "success" for item in payload["nodes"]["outcomes"]
    )
    assert {
        "node.load_context",
        "node.detect_language",
        "node.route_request",
        "node.understand_request",
        "node.plan_response",
        "node.prepare_prompt",
        "node.respond",
        "node.sanitize_output",
        "node.persist",
    } <= payload["timings_ms"].keys()
    # route_request still records the compiled router's own verdict, but
    # understand_request overwrites route_decision in state afterwards, so the
    # baseline reports the classifier-owned decision for the turn.
    assert payload["routing"]["path_id"] == "llm_conversation"
    assert payload["routing"]["decision_status"] == "selected"
    assert payload["routing"]["policy"]["understanding_source"] == "llm"
    # Two successful attempts: request-understanding, then the answering call.
    assert payload["models"]["attempt_count"] == 2
    assert payload["tools"]["total_calls"] == 0
    assert payload["persistence"]["completed"] is True
    assert service._invoke.await_count == 2
    service.sessions.append_turn.assert_awaited_once()


# Regression case: request plan and prompt preparation do not invoke model or tools.
def test_request_plan_and_prompt_preparation_do_not_invoke_model_or_tools() -> None:
    service = _service()
    service._invoke = AsyncMock()
    state = {
        "request_id": "r-plan",
        "thread_id": "thread-plan",
        "user_text": "Проведи E3-анализ node3.",
        "user_received_at": 1.0,
        "messages": [],
        "context": {},
        "catalog_context": "",
        "retrieval_context": "",
        "requested_delegation_level": "E3",
        "delegation_evidence_required": True,
        "route_decision": {},
        "route_plan": [],
        "resolved_target": {},
        "evidence_bundle": {},
        "response_plan": {},
        "prepared_messages": [],
        "dynamic_context": "",
        "answer": "",
    }

    planned = asyncio.run(service._plan_response_node(state))
    prepared = asyncio.run(
        service._prepare_prompt_node({**state, **planned})
    )

    plan = planned["response_plan"]
    assert plan["candidates"] == [
        {
            "model_name": "primary",
            "connection_name": "fireworks_primary",
        }
    ]
    assert plan["requested_delegation_level"] == "E3"
    assert plan["delegation_evidence_required"] is True
    assert plan["base_options"]["max_tokens"] == 16_384
    assert prepared["prepared_messages"][-1].content == state["user_text"]
    assert "MANDATORY DELEGATION EVIDENCE CONTRACT" in prepared["dynamic_context"]
    service._invoke.assert_not_awaited()


# Regression case: persist clears transitional request local planning fields.
def test_persist_clears_transitional_request_local_planning_fields() -> None:
    service = _service()
    service._invoke = AsyncMock(side_effect=_conversation_then("Ответ."))

    result = asyncio.run(
        service.graph.ainvoke(
            {
                "request_id": "r-cleanup",
                "thread_id": "thread-cleanup",
                "user_text": "Продолжай.",
                "user_received_at": 1.0,
                "context": {},
                "catalog_context": "",
                "retrieval_context": "",
                "requested_delegation_level": "",
        "delegation_evidence_required": False,
        "route_decision": {},
        "resolved_target": {},
        "evidence_bundle": {},
                "response_plan": {},
                "prepared_messages": [],
                "dynamic_context": "",
                "answer": "",
            }
        )
    )

    assert result["answer"] == "Ответ."
    assert result["response_plan"] == {}
    assert result["prepared_messages"] == []
    assert result["dynamic_context"] == ""
    assert result["route_decision"] == {}
    assert result["route_plan"] == []
    assert result["resolved_target"] == {}
    assert result["evidence_bundle"] == {}


# Regression case: selected infra route asks for target without a resolver.
def test_selected_infra_route_asks_for_target_without_a_resolver(caplog) -> None:
    router = SimpleNamespace(
        route=AsyncMock(
            return_value=RouteDecision(
                path_id="infra_evidence",
                path_map_version="v1",
                destination="infra_evidence",
                similarity=0.91,
                decision_status="selected",
                reason="semantic_match",
            )
        )
    )
    service = _service(shadow_router=router)
    service._invoke = AsyncMock(return_value=AIMessage(content="Ответ."))

    with caplog.at_level(logging.INFO, logger="nerdush.orchestration"):
        answer = asyncio.run(
            service.respond("thread-shadow", "Покажи состояние node3", request_id="r-shadow")
        )

    payload = _baseline_record(caplog)
    assert answer == "Пожалуйста, уточните целевой объект, требуемое действие или область данных."
    assert payload["routing"]["path_id"] == "infra_evidence"
    assert payload["routing"]["decision_status"] == "selected"
    assert payload["models"]["attempt_count"] == 0
    router.route.assert_awaited_once()


# Regression case: incomplete evidence is explained by model.
def test_incomplete_evidence_is_explained_by_model() -> None:
    service = _service()
    state = {
        "route_decision": {"destination": "infra_evidence", "policy": {}},
        "evidence_bundle": {
            "ok": False,
            "unresolved_data_paths": ["logs.system.syslog"],
        },
    }

    assert service._route_after_evidence_collection(state) == "tool_agent"


# Regression case: failed node is identified without error content.
def test_failed_node_is_identified_without_error_content(caplog) -> None:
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
            service.respond(
                "thread-node-failure",
                "test",
                request_id="r-node-failure",
            )
        )

    payload = _baseline_record(caplog)
    assert payload["nodes"]["outcomes"][-1] == {
        "name": "respond",
        "outcome": "failed",
        "error_type": "RuntimeError",
    }
    assert payload["nodes"]["failed_count"] == 1
    assert "No configured chat model" not in json.dumps(payload)


# Regression case: explicit escalation text is enforced without nlp policy.
def test_explicit_escalation_text_is_enforced_without_nlp_policy(caplog) -> None:
    router = SimpleNamespace(
        detect_language=Mock(return_value=("ru", 1.0)),
        route=AsyncMock(
            return_value=RouteDecision(
                path_id="fallback_conversation",
                path_map_version="v1",
                destination="conversation",
                decision_status="fallback",
                reason="no_pattern_matched",
                language="ru",
                language_confidence=1.0,
            )
        ),
    )
    service = _service(shadow_router=router)
    service._invoke = AsyncMock(side_effect=_conversation_then("Обычный ответ."))

    with caplog.at_level(logging.INFO, logger="nerdush.orchestration"):
        answer = asyncio.run(
            service.respond(
                "thread-no-e3-policy",
                "Сделай E3-анализ node3.",
                request_id="r-no-e3-policy",
            )
        )

    payload = _baseline_record(caplog)
    assert "Анализ уровня E3 не выполнен" in answer
    assert "consult_model_not_available" not in answer
    # The turn now passes through understand_request, which rebuilds
    # route_decision -- so path_id is the classifier-owned id. The explicit
    # E2/E3/E4 directive resolved deterministically in route_request is a
    # contract the classifier may not revoke, so it must survive that rebuild.
    assert payload["routing"]["path_id"] == "llm_conversation"
    assert payload["routing"]["policy"]["delegation_level"] == "E3"
    assert payload["routing"]["policy"]["delegation_source"] == "explicit_request"
    assert payload["routing"]["delegation_policy"] == "disallowed"
    assert payload["final"]["delegation_enforced"] is True
    assert payload["final"]["delegation_level"] == "E3"
    assert payload["final"]["delegation_error"] == "consult_model_not_available"
    # Two attempts: the request-understanding call plus the answering call.
    assert payload["models"]["attempt_count"] == 2
    router.route.assert_awaited_once()
    assert router.route.await_args.kwargs["language"] == "ru"
