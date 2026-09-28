from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from langchain_core.messages import AIMessage
from nerdush.agent.context_broker import RequestUnderstanding
from nerdush.agent.service import AgentService
from nerdush.config import AgentSettings
from nerdush.models import ResolvedChatCandidate
from nerdush.routing import RouteDecision
from nerdush.tool_runtime import remember_entry


class _Models:
    # Initialize _Models from the supplied settings and collaborators.
    def __init__(self) -> None:
        self.defaults = SimpleNamespace(
            system_prompt="STATIC",
            options={},
            temperature=None,
            mode="tool_agent",
        )

    # Set up the test scenario for connection.
    def connection(self, _name):
        return SimpleNamespace(driver="fireworks")

    # Set up the test scenario for model.
    def model(self, _name):
        return SimpleNamespace(mode="tool_agent", options={})

    # Resolve chat candidates.
    def resolve_chat_candidates(self, *_args, **_kwargs):
        return [ResolvedChatCandidate("primary", "fireworks_primary")]


# Set up the test scenario for sessions.
def _sessions():
    return SimpleNamespace(
        load=AsyncMock(return_value=[]),
        load_context=AsyncMock(return_value={}),
        append_turn=AsyncMock(),
        save_context=AsyncMock(),
        record_llm_usage=AsyncMock(),
    )


class _RuntimeTool:
    # Initialize _RuntimeTool from the supplied settings and collaborators.
    def __init__(self, name: str, payload: dict[str, object]) -> None:
        self.name = name
        self.payload = payload
        self.calls: list[dict] = []

    # Set up the test scenario for ainvoke.
    async def ainvoke(self, arguments: dict) -> str:
        canonical_arguments = {
            key: value for key, value in arguments.items() if key != "force_refresh"
        }
        self.calls.append(canonical_arguments)
        serialized = json.dumps(self.payload)
        remember_entry(
            name=self.name,
            arguments=canonical_arguments,
            payload=serialized,
            payload_chars=len(serialized),
            baseline_chars=len(serialized),
            encoding="json",
            visible_to_model=True,
            replace_existing=True,
        )
        return serialized


class _ConsultTool:
    name = "consult_model"

    # Initialize _ConsultTool from the supplied settings and collaborators.
    def __init__(self) -> None:
        self.calls: list[dict] = []

    # Set up the test scenario for ainvoke.
    async def ainvoke(self, arguments: dict) -> str:
        self.calls.append(arguments)
        return json.dumps(
            {
                "delegated_final": True,
                "level": arguments["level"],
                "profile": "test_e2",
                "answer": "E2 result based on verified evidence.",
                "evidence_ids": arguments["evidence_ids"],
            }
        )


# Set up the test scenario for tools.
def _tools(
    *,
    problem_payload: dict[str, object] | None = None,
    host_found: bool = True,
) -> list:
    return [
        _RuntimeTool(
            "get_host_context",
            {"found": host_found, "host": {"name": "node3"}} if host_found else {},
        ),
        _RuntimeTool("get_problem_services", problem_payload or {"services": []}),
        _RuntimeTool("get_recent_state_changes", {"changes": []}),
        _RuntimeTool("get_downtime_problems", {"downtime": []}),
    ]


# Set up the test scenario for service.
def _service(decision: RouteDecision, tools: list) -> AgentService:
    router = SimpleNamespace(
        detect_language=lambda _text: ("ru", 1.0),
        route=AsyncMock(return_value=decision),
    )
    return AgentService(
        settings=AgentSettings(),
        models=_Models(),
        sessions=_sessions(),
        tools=tools,
        shadow_router=router,
    )


# Regression case: explicit e2 collects evidence before delegation without primary.
def test_explicit_e2_collects_evidence_before_delegation_without_primary() -> None:
    tools = _tools()
    consult = _ConsultTool()
    tools.append(consult)
    service = _service(
        RouteDecision(
            path_id="explicit_escalation",
            path_map_version="v1",
            destination="explicit_escalation",
            decision_status="selected",
            reason="compiled_pattern_match",
            policy={"delegation_level": "E2", "requires_live_evidence": True},
        ),
        tools,
    )
    service._invoke = AsyncMock()

    answer = asyncio.run(
        service.respond(
            "thread-e2",
            "Проведи E2-анализ node3 по актуальным данным Check_MK.",
            request_id="r-e2",
        )
    )

    assert answer == "E2 result based on verified evidence."
    assert [tool.name for tool in tools[:4] if tool.calls] == [
        "get_host_context",
        "get_problem_services",
        "get_recent_state_changes",
        "get_downtime_problems",
    ]
    assert consult.calls[0]["evidence_ids"] == "E1,E2,E3,E4"
    service._invoke.assert_not_awaited()


# Regression case: partial baseline is explained by requested delegation model.
def test_partial_baseline_is_explained_by_requested_delegation_model() -> None:
    tools = _tools(problem_payload={"error": "source_unavailable"})
    consult = _ConsultTool()
    tools.append(consult)
    service = _service(
        RouteDecision(
            path_id="explicit_escalation",
            path_map_version="v1",
            destination="explicit_escalation",
            decision_status="selected",
            reason="compiled_pattern_match",
            policy={"delegation_level": "E3", "requires_live_evidence": True},
        ),
        tools,
    )
    service._invoke = AsyncMock()

    answer = asyncio.run(
        service.respond(
            "thread-e3",
            "Проведи E3-анализ node3 по актуальным данным Check_MK.",
            request_id="r-e3",
        )
    )

    assert answer == "E2 result based on verified evidence."
    assert len(consult.calls) == 1
    service._invoke.assert_not_awaited()


# Regression case: infra route passes verified evidence to existing agent loop.
def test_infra_route_passes_verified_evidence_to_existing_agent_loop() -> None:
    service = _service(
        RouteDecision(
            path_id="infra_evidence",
            path_map_version="v1",
            destination="infra_evidence",
            decision_status="selected",
            reason="semantic_match",
        ),
        _tools(),
    )
    service._invoke = AsyncMock(return_value=AIMessage(content="node3 is UP"))

    answer = asyncio.run(
        service.respond(
            "thread-infra",
            "Покажи актуальное состояние node3 через Check_MK.",
            request_id="r-infra",
        )
    )

    assert answer == "node3 is UP"
    assert "VERIFIED LIVE EVIDENCE" in service._invoke.await_args.kwargs[
        "dynamic_context"
    ]


# Regression case: selected conversation does not collect evidence.
def test_selected_conversation_does_not_collect_evidence() -> None:
    service = _service(
        RouteDecision(
            path_id="conversation",
            path_map_version="v1",
            destination="conversation",
            decision_status="selected",
            reason="semantic_match",
        ),
        [],
    )
    service._invoke = AsyncMock(return_value=AIMessage(content="Короткий ответ."))

    answer = asyncio.run(
        service.respond("thread-chat", "Объясни L1 и L3", request_id="r-chat")
    )

    assert answer == "Короткий ответ."
    assert "node.collect_evidence" not in service.request_timings.recent(1)[0].phases


# Regression case: no match infra candidate keeps legacy conversation answer.
def test_no_match_infra_candidate_keeps_legacy_conversation_answer() -> None:
    service = _service(
        RouteDecision(
            path_id="infra_evidence",
            path_map_version="v1",
            destination="infra_evidence",
            decision_status="no_match",
            reason="similarity_below_threshold",
        ),
        [],
    )
    service._invoke = AsyncMock(
        side_effect=[
            AIMessage(
                content=RequestUnderstanding(
                    request_type="conversation",
                    objective="explain assistant identity",
                    confidence=0.99,
                    explanation="ordinary conversation",
                ).model_dump_json()
            ),
            AIMessage(content="Я — EvoOpsPilot, инфраструктурный ассистент."),
        ]
    )

    answer = asyncio.run(
        service.respond("thread-identity", "Кто ты?", request_id="r-identity")
    )

    assert answer == "Я — EvoOpsPilot, инфраструктурный ассистент."
    # One tool-free understanding call, then the ordinary answer call.
    assert service._invoke.await_count == 2


# Regression case: selected nlp live evidence route uses target resolution.
def test_selected_nlp_live_evidence_route_uses_target_resolution() -> None:
    service = _service(
        RouteDecision(
            path_id="inspect_current_state",
            path_map_version="v1",
            destination="infra_evidence",
            decision_status="selected",
            reason="compiled_pattern_match",
            policy={"requires_live_evidence": True},
        ),
        _tools(host_found=False),
    )
    service._invoke = AsyncMock(return_value=AIMessage(content="incorrect"))

    answer = asyncio.run(
        service.respond(
            "thread-node4",
            "Покажи актуальное состояние node4 через Check_MK.",
            request_id="r-node4",
        )
    )

    assert answer == "Пожалуйста, уточните целевой объект, требуемое действие или область данных."
    service._invoke.assert_not_awaited()


# Regression case: understood seed is resolved without reparsing generic monitoring word.
def test_understood_seed_is_resolved_without_reparsing_generic_monitoring_word() -> None:
    resolver = _RuntimeTool(
        "resolve_host_identity",
        {
            "status": "verified",
            "canonical_name": "worker4-hpc",
            "asset_id": "host:worker4-hpc",
        },
    )
    host_context = _RuntimeTool(
        "get_host_context",
        {"found": True, "host": {"name": "worker4-hpc"}},
    )
    service = _service(
        RouteDecision(
            path_id="fallback_conversation",
            path_map_version="v1",
            destination="conversation",
            decision_status="fallback",
            reason="verified_asset_no_intent_match",
        ),
        [resolver, host_context],
    )
    service._invoke = AsyncMock(
        side_effect=[
            AIMessage(
                content=RequestUnderstanding(
                    request_type="infrastructure_query",
                    objective="Show monitoring status for worker4-hpc",
                    seed_entities=["worker4-hpc"],
                    confidence=0.99,
                    explanation="one exact host",
                ).model_dump_json()
            ),
            AIMessage(content="worker4-hpc is UP"),
        ]
    )

    answer = asyncio.run(
        service.respond(
            "thread-worker4",
            "Show the monitoring status for worker4-hpc.",
            request_id="r-worker4",
        )
    )

    assert answer == "worker4-hpc is UP"
    assert resolver.calls == [{"query": "worker4-hpc", "from_text": False}]
    assert service._invoke.await_count == 2


# Regression case: language mismatch is not rejected or rewritten.
def test_language_mismatch_is_not_rejected_or_rewritten() -> None:
    service = _service(
        RouteDecision(
            path_id="conversation",
            path_map_version="v1",
            destination="conversation",
            decision_status="selected",
            reason="semantic_match",
        ),
        [],
    )
    service._invoke = AsyncMock(return_value=AIMessage(content="עובדות " * 20))

    answer = asyncio.run(
        service.respond(
            "thread-language",
            "Объясни текущее состояние системы по-русски.",
            request_id="r-language",
        )
    )

    assert answer == ("עובדות " * 20).strip()
    assert service._invoke.await_count == 1


# Regression case: unsatisfactory language does not trigger a second model call.
def test_unsatisfactory_language_does_not_trigger_a_second_model_call() -> None:
    service = _service(
        RouteDecision(
            path_id="conversation",
            path_map_version="v1",
            destination="conversation",
            decision_status="selected",
            reason="semantic_match",
        ),
        [],
    )
    service._invoke = AsyncMock(return_value=AIMessage(content="עובדות " * 20))

    answer = asyncio.run(
        service.respond(
            "thread-repair",
            "Объясни текущее состояние системы по-русски.",
            request_id="r-repair",
        )
    )

    assert answer == ("עובדות " * 20).strip()
    assert service._invoke.await_count == 1
