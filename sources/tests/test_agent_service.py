import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from nerdush.agent.context_broker import InformationRequest, RequestUnderstanding
from nerdush.agent.delegation import (
    delegation_requires_live_evidence,
    explicit_delegation_level,
    extract_host_candidate,
)
from nerdush.agent.service import (
    AgentService,
    _delegated_final_payload,
    _provider_turn_tail,
)
from nerdush.config import AgentSettings
from nerdush.models import ResolvedChatCandidate
from nerdush.tool_prefetch import PrefetchLookup
from nerdush.tool_runtime import remember_entry, tool_request_scope


class FakeModels:
    def __init__(self, driver: str):
        self.defaults = SimpleNamespace(
            system_prompt="STATIC", options={}, temperature=None, mode="tool_agent"
        )
        self._driver = driver

    def connection(self, _name):
        return SimpleNamespace(driver=self._driver)

    def model(self, _name):
        return SimpleNamespace(mode="tool_agent", options={})

    def resolve_chat_candidates(self, *_args, **_kwargs):
        return [ResolvedChatCandidate("primary", f"{self._driver}_primary")]

    def available_chat_profiles(self, model_names):
        return list(model_names)


def _service(driver: str) -> AgentService:
    return AgentService(
        settings=SimpleNamespace(
            max_tool_iterations=12,
            max_concurrent_requests=2,
            max_model_output_tokens=None,
        ),
        models=FakeModels(driver),
        sessions=SimpleNamespace(),
        tools=[],
    )


def test_model_tool_surface_excludes_collectors_but_runtime_keeps_them() -> None:
    facade = SimpleNamespace(name="query_infrastructure")
    collector = SimpleNamespace(name="get_host_context")
    service = AgentService(
        settings=SimpleNamespace(
            max_tool_iterations=12,
            max_concurrent_requests=2,
            max_model_output_tokens=None,
        ),
        models=FakeModels("openai"),
        sessions=SimpleNamespace(),
        tools=[facade, collector],
    )

    assert [item.name for item in service.tools] == ["query_infrastructure"]
    assert service._tools_by_name["get_host_context"] is collector


def test_openai_static_prompt_has_explicit_cache_breakpoint() -> None:
    message = _service("openai")._static_system_message(
        ResolvedChatCandidate("primary", "openai_primary")
    )
    assert isinstance(message, SystemMessage)
    assert message.content[0]["text"] == "STATIC"
    assert message.content[0]["prompt_cache_breakpoint"] == {"mode": "explicit"}


def test_openai_understanding_prefix_has_explicit_cache_breakpoint() -> None:
    service = _service("openai")
    message = service._understanding_prefix_message(
        ResolvedChatCandidate("primary", "openai_primary"),
        "UNDERSTANDING_PREFIX",
    )

    assert isinstance(message, HumanMessage)
    assert message.content[0]["text"] == "UNDERSTANDING_PREFIX"
    assert message.content[0]["prompt_cache_breakpoint"] == {"mode": "explicit"}


def test_fireworks_static_prompt_is_plain_exact_prefix() -> None:
    message = _service("fireworks")._static_system_message(
        ResolvedChatCandidate("fallback", "fireworks_primary")
    )
    assert message.content == "STATIC"


def test_fireworks_understanding_prefix_is_plain_exact_prefix() -> None:
    service = _service("fireworks")
    message = service._understanding_prefix_message(
        ResolvedChatCandidate("fallback", "fireworks_primary"),
        "UNDERSTANDING_PREFIX",
    )

    assert isinstance(message, HumanMessage)
    assert message.content == "UNDERSTANDING_PREFIX"


def test_openai_understanding_cache_boundary_precedes_only_dynamic_suffix() -> None:
    service = _service("openai")
    candidate = ResolvedChatCandidate("primary", "openai_primary")
    prefix = service._understanding_prefix_message(candidate, "STABLE_CATALOG")

    prompt = service._build_prompt_messages(
        candidate,
        [prefix, HumanMessage(content="CURRENT_REQUEST")],
        catalog_context="",
        retrieval_context="",
        dynamic_context="",
        prefetch_context="",
    )

    assert [type(message).__name__ for message in prompt] == [
        "SystemMessage",
        "HumanMessage",
        "HumanMessage",
    ]
    assert prompt[0].content[0]["prompt_cache_breakpoint"] == {"mode": "explicit"}
    assert prompt[1].content[0] == {
        "type": "text",
        "text": "STABLE_CATALOG",
        "prompt_cache_breakpoint": {"mode": "explicit"},
    }
    assert prompt[2].content == "CURRENT_REQUEST"


def test_fireworks_session_affinity_is_stable_opaque_and_session_scoped() -> None:
    service = _service("fireworks")
    first = service._fireworks_session_affinity("telegram:123:0:456:session-123")
    repeated = service._fireworks_session_affinity("telegram:123:0:456:session-123")
    other = service._fireworks_session_affinity("telegram:123:0:456:session-456")

    assert first == repeated
    assert first != other
    assert len(first) == 64
    assert "123" not in first


def test_fireworks_request_receives_session_affinity_header() -> None:
    service = _service("fireworks")
    service._invoke = AsyncMock(return_value=AIMessage(content="ok"))
    state = {
        "request_id": "request-1",
        "thread_id": "telegram:123:0:456:session-123",
        "user_text": "hello",
        "messages": [],
        "context": {},
        "prefetch_context": "",
        "answer": "",
    }

    result = asyncio.run(service._respond_node(state))

    options = service._invoke.await_args.kwargs["options"]
    assert options["default_headers"] == {
        "x-session-affinity": service._fireworks_session_affinity(state["thread_id"])
    }
    assert result["answer"] == "ok"
    assert [type(item).__name__ for item in result["messages"]] == [
        "HumanMessage",
        "AIMessage",
    ]
    assert all(
        not isinstance(item, SystemMessage) for item in result["messages"][1:]
    )


def test_prompt_places_frozen_catalog_before_transcript_and_tail_after_user() -> None:
    service = _service("fireworks")
    candidate = ResolvedChatCandidate("primary", "fireworks_primary")
    messages = [
        HumanMessage(content="first", id="u1"),
        AIMessage(content="answer", id="a1"),
        HumanMessage(content="second", id="u2"),
    ]

    prompt = service._build_prompt_messages(
        candidate,
        messages,
        catalog_context="CATALOG_FROZEN",
        retrieval_context="RETRIEVAL_CURRENT",
        dynamic_context="STATE_CURRENT",
        prefetch_context="PREFETCH_CURRENT",
    )

    assert [type(item).__name__ for item in prompt] == [
        "SystemMessage",
        "SystemMessage",
        "HumanMessage",
        "AIMessage",
        "HumanMessage",
        "SystemMessage",
    ]
    assert prompt[1].content == "CATALOG_FROZEN"
    assert prompt[2].content == "first"
    assert prompt[4].content == "second"
    assert prompt[5].content == (
        "RETRIEVAL_CURRENT\n\nSTATE_CURRENT\n\nPREFETCH_CURRENT"
    )


def test_provider_turn_tail_preserves_tool_exchange() -> None:
    current_user = HumanMessage(content="inspect node3", id="u1")
    result_messages = [
        current_user,
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "get_host_context",
                    "args": {"host": "node3"},
                    "id": "call-1",
                    "type": "tool_call",
                }
            ],
        ),
        ToolMessage(
            content='{"host":"node3","state":"UP"}',
            tool_call_id="call-1",
        ),
        AIMessage(content="node3 is UP"),
    ]

    tail = _provider_turn_tail(result_messages, current_user)

    assert len(tail) == 3
    assert isinstance(tail[0], AIMessage)
    assert tail[0].tool_calls[0]["name"] == "get_host_context"
    assert isinstance(tail[1], ToolMessage)
    assert isinstance(tail[2], AIMessage)


def test_delegated_final_is_extracted_without_treating_it_as_transcript() -> None:
    current_user = HumanMessage(content="diagnose", id="u1")
    delegated_tool = ToolMessage(
        content=json.dumps(
            {
                "delegated_final": True,
                "level": "E3",
                "profile": "nemotron_ultra",
                "answer": "The final answer.",
            }
        ),
        tool_call_id="consult-1",
        name="consult_model",
    )
    messages = [
        current_user,
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "consult_model",
                    "args": {"level": "E3"},
                    "id": "consult-1",
                    "type": "tool_call",
                }
            ],
        ),
        delegated_tool,
    ]

    payload = _delegated_final_payload(messages)
    assert payload == {
        "delegated_final": True,
        "level": "E3",
        "profile": "nemotron_ultra",
        "answer": "The final answer.",
    }


def test_respond_node_persists_only_delegated_final_answer(caplog) -> None:
    service = _service("fireworks")
    service._invoke = AsyncMock(
        return_value={
            "messages": [
                HumanMessage(content="diagnose"),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "consult_model",
                            "args": {"level": "E3"},
                            "id": "consult-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                ToolMessage(
                    content=json.dumps(
                        {
                            "delegated_final": True,
                            "level": "E3",
                            "profile": "nemotron_ultra",
                            "answer": "The final answer.",
                        }
                    ),
                    tool_call_id="consult-1",
                    name="consult_model",
                ),
            ]
        }
    )
    state = {
        "request_id": "request-1",
        "thread_id": "thread-1",
        "user_text": "diagnose",
        "messages": [],
        "context": {},
        "prefetch_context": "",
        "catalog_context": "",
        "retrieval_context": "",
        "answer": "",
    }

    with caplog.at_level(logging.INFO, logger="nerdush.agent.service"):
        result = asyncio.run(service._respond_node(state))

    assert result["answer"] == "The final answer."
    tail = result["messages"][1:]
    assert all(
        not isinstance(message, ToolMessage)
        and not getattr(message, "tool_calls", None)
        for message in tail
    )
    assert tail[-1].content == "The final answer."
    assert tail[-1].additional_kwargs["delegated_final"] is True
    record = next(
        item.message
        for item in caplog.records
        if item.message.startswith("FINAL_RESPONSE ")
    )
    final_response = json.loads(record.removeprefix("FINAL_RESPONSE "))
    assert final_response["delegated_final"] is True
    assert final_response["delegation_level"] == "E3"
    assert final_response["delegation_profile"] == "nemotron_ultra"


def test_failed_delegation_never_reuses_previous_turn_answer() -> None:
    service = _service("fireworks")
    service._invoke = AsyncMock(
        return_value={
            "messages": [
                HumanMessage(content="old question"),
                AIMessage(content="OLD ANSWER"),
                HumanMessage(content="Проведи диагностику"),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "consult_model",
                            "args": {"level": "E3"},
                            "id": "consult-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                ToolMessage(
                    content=json.dumps(
                        {
                            "delegated_final": False,
                            "level": "E3",
                            "error": "no_configured_delegation_model",
                        }
                    ),
                    tool_call_id="consult-1",
                    name="consult_model",
                ),
            ]
        }
    )
    state = {
        "request_id": "request-stale",
        "thread_id": "thread-1",
        "user_text": "Проведи диагностику",
        "messages": [
            HumanMessage(content="old question"),
            AIMessage(content="OLD ANSWER"),
        ],
        "context": {},
        "prefetch_context": "",
        "catalog_context": "",
        "retrieval_context": "",
        "answer": "",
    }

    result = asyncio.run(service._respond_node(state))

    assert result["answer"] != "OLD ANSWER"
    assert "Анализ уровня E3 сейчас недоступен" in result["answer"]
    assert "no_configured_delegation_model" not in result["answer"]


def test_explicit_level_forces_runtime_consultation_when_model_skips_tool() -> None:
    consult = SimpleNamespace(
        name="consult_model",
        ainvoke=AsyncMock(
            return_value=json.dumps(
                {
                    "delegated_final": True,
                    "level": "E3",
                    "profile": "nemotron_ultra",
                    "evidence_ids": ["E1"],
                    "answer": "Итоговый RCA по-русски.",
                }
            )
        ),
    )
    service = AgentService(
        settings=SimpleNamespace(
            max_tool_iterations=12,
            max_concurrent_requests=2,
            max_model_output_tokens=None,
        ),
        models=FakeModels("fireworks"),
        sessions=SimpleNamespace(),
        tools=[consult],
    )
    service._invoke = AsyncMock(
        return_value=AIMessage(content="Here's a thinking process:\ninternal")
    )
    state = {
        "request_id": "request-enforced",
        "thread_id": "thread-1",
        "user_text": "Проведи углублённый RCA уровня E3.",
        "messages": [],
        "context": {},
        "prefetch_context": "",
        "catalog_context": "",
        "retrieval_context": "",
        "requested_delegation_level": "E3",
        "delegation_evidence_required": False,
        "answer": "",
    }

    with tool_request_scope("request-enforced", user_text=state["user_text"]):
        remember_entry(
            name="get_host_context",
            arguments={"host": "node3"},
            payload='{"host":"node3","state":"UP"}',
            payload_chars=29,
            baseline_chars=29,
            encoding="compact",
            visible_to_model=True,
        )
        result = asyncio.run(service._respond_node(state))

    assert result["answer"] == "Итоговый RCA по-русски."
    call = consult.ainvoke.await_args.args[0]
    assert call["level"] == "E3"
    assert call["task"] == state["user_text"]
    assert call["evidence_ids"] == "E1"
    assert "thinking process" not in result["answer"].lower()
    assert result["messages"][-1].additional_kwargs["delegated_final"] is True


def test_explicit_level_parsing() -> None:
    assert explicit_delegation_level("Use E2, but perform E4.") == "E4"
    assert explicit_delegation_level("Проведи E2-анализ node3") == "E2"
    assert explicit_delegation_level("Run an E3-analysis of node3") == "E3"
    assert explicit_delegation_level("Проведи E4–анализ node3") == "E4"
    assert explicit_delegation_level("Проведи E4—анализ node3") == "E4"
    assert explicit_delegation_level("host-e3-cache") is None


def test_live_evidence_contract_and_host_extraction_are_multilingual() -> None:
    requests = [
        "Проведи E4 для node3 по актуальным данным Check_MK.",
        "Run an E3 analysis of node3 using current Check_MK data.",
        "בצע ניתוח E3 עבור node3 לפי נתונים עדכניים של Check_MK.",
        "Realiza un análisis E2 de node3 con datos actuales de Check_MK.",
        "Faça uma análise E3 do node3 usando dados atuais do Check_MK.",
    ]

    assert all(delegation_requires_live_evidence(item) for item in requests)
    assert [extract_host_candidate(item) for item in requests] == ["node3"] * 5
    assert extract_host_candidate("Check the host state for E4.") is None


def _runtime_tool(name: str, *, fail: bool = False):
    async def invoke(arguments):
        if fail:
            raise RuntimeError(f"{name} failed")
        canonical_arguments = {
            key: value for key, value in arguments.items() if key != "force_refresh"
        }
        payload = json.dumps(
            {"tool": name, "arguments": canonical_arguments}, ensure_ascii=False
        )
        remember_entry(
            name=name,
            arguments=canonical_arguments,
            payload=payload,
            payload_chars=len(payload),
            baseline_chars=len(payload),
            encoding="json",
            visible_to_model=True,
        )
        return payload

    return SimpleNamespace(name=name, ainvoke=AsyncMock(side_effect=invoke))


def test_explicit_live_e4_collects_runtime_baseline_before_consultation() -> None:
    baseline_names = (
        "get_host_context",
        "get_problem_services",
        "get_recent_state_changes",
        "get_downtime_problems",
    )
    baseline_tools = [_runtime_tool(name) for name in baseline_names]

    async def consult_result(arguments):
        assert arguments["level"] == "E4"
        assert arguments["evidence_ids"] == "E1,E2,E3,E4"
        return json.dumps(
            {
                "delegated_final": True,
                "level": "E4",
                "profile": "openai_gpt56_sol",
                "evidence_ids": ["E1", "E2", "E3", "E4"],
                "answer": "E4-анализ выполнен по актуальным данным.",
            },
            ensure_ascii=False,
        )

    consult = SimpleNamespace(
        name="consult_model",
        ainvoke=AsyncMock(side_effect=consult_result),
    )
    service = AgentService(
        settings=AgentSettings(),
        models=FakeModels("fireworks"),
        sessions=SimpleNamespace(),
        tools=[*baseline_tools, consult],
    )
    service._invoke = AsyncMock(
        return_value=AIMessage(content="Here's a thinking process:\ninternal")
    )
    user_text = (
        "Выполни исключительный анализ уровня E4 для node3. "
        "Используй только актуальные данные Check_MK."
    )
    state = {
        "request_id": "request-e4-baseline",
        "thread_id": "thread-1",
        "user_text": user_text,
        "messages": [],
        "context": {},
        "prefetch_context": "",
        "catalog_context": "",
        "retrieval_context": "",
        "requested_delegation_level": "E4",
        "delegation_evidence_required": True,
        "answer": "",
    }

    with tool_request_scope("request-e4-baseline", user_text=user_text):
        result = asyncio.run(service._respond_node(state))

    assert result["answer"] == "E4-анализ выполнен по актуальным данным."
    assert service._invoke.await_args.kwargs["options"]["max_tokens"] == 16_384
    assert "MANDATORY DELEGATION EVIDENCE CONTRACT" in (
        service._invoke.await_args.kwargs["dynamic_context"]
    )
    assert all(tool.ainvoke.await_count == 1 for tool in baseline_tools)
    consult.ainvoke.assert_awaited_once()


def test_explicit_live_e4_does_not_consult_when_baseline_is_incomplete() -> None:
    baseline_tools = [
        _runtime_tool("get_host_context"),
        _runtime_tool("get_problem_services"),
        _runtime_tool("get_recent_state_changes"),
        _runtime_tool("get_downtime_problems", fail=True),
    ]
    consult = SimpleNamespace(name="consult_model", ainvoke=AsyncMock())
    service = AgentService(
        settings=AgentSettings(),
        models=FakeModels("fireworks"),
        sessions=SimpleNamespace(),
        tools=[*baseline_tools, consult],
    )
    service._invoke = AsyncMock(return_value=AIMessage(content="primary output"))
    user_text = "Проведи E4 для node3 по актуальным данным Check_MK."
    state = {
        "request_id": "request-e4-failed-baseline",
        "thread_id": "thread-1",
        "user_text": user_text,
        "messages": [],
        "context": {},
        "prefetch_context": "",
        "catalog_context": "",
        "retrieval_context": "",
        "requested_delegation_level": "E4",
        "delegation_evidence_required": True,
        "answer": "",
    }

    with tool_request_scope("request-e4-failed-baseline", user_text=user_text):
        result = asyncio.run(service._respond_node(state))

    assert "необходимые инфраструктурные данные недоступны" in result["answer"]
    assert "insufficient_evidence_for_delegation" not in result["answer"]
    consult.ainvoke.assert_not_awaited()


def test_normal_request_keeps_compact_primary_output_limit() -> None:
    service = AgentService(
        settings=AgentSettings(),
        models=FakeModels("fireworks"),
        sessions=SimpleNamespace(),
        tools=[],
    )
    service._invoke = AsyncMock(return_value=AIMessage(content="Normal answer."))
    state = {
        "request_id": "request-normal-limit",
        "thread_id": "thread-1",
        "user_text": "Explain the architecture.",
        "messages": [],
        "context": {},
        "prefetch_context": "",
        "catalog_context": "",
        "retrieval_context": "",
        "answer": "",
    }

    result = asyncio.run(service._respond_node(state))

    assert result["answer"] == "Normal answer."
    assert service._invoke.await_args.kwargs["options"]["max_tokens"] == 2400


def test_hidden_reasoning_is_removed_without_provider_fallback() -> None:
    service = _service("fireworks")
    service.models.model = lambda _name: SimpleNamespace(
        mode="plain_chat", options={}
    )
    service.models.resolve_chat_candidates = lambda *_args, **_kwargs: [
        ResolvedChatCandidate("primary", "fireworks_primary"),
        ResolvedChatCandidate("fallback", "fireworks_fallback"),
    ]
    service._invoke = AsyncMock(
        return_value=AIMessage(content="<think>private reasoning</think>Safe final answer.")
    )
    state = {
        "request_id": "request-guard",
        "thread_id": "thread-1",
        "user_text": "Diagnose the issue.",
        "messages": [],
        "context": {},
        "prefetch_context": "",
        "catalog_context": "",
        "retrieval_context": "",
        "answer": "",
    }

    result = asyncio.run(service._respond_node(state))

    assert result["answer"] == "Safe final answer."
    assert service._invoke.await_count == 1


def test_prefetch_node_respects_persistent_user_no_live_policy() -> None:
    experience = SimpleNamespace(begin=AsyncMock())
    service = AgentService(
        settings=AgentSettings(),
        models=FakeModels("openai"),
        sessions=SimpleNamespace(),
        tools=[],
        tool_experience=experience,
    )
    state = {
        "request_id": "request-1",
        "thread_id": "thread-1",
        "user_text": "Продолжим с правилами reconciliation.",
        "messages": [
            HumanMessage(content="Только проектирование: не запускай инструменты."),
            AIMessage(content="Принял."),
            HumanMessage(content="Продолжим с правилами reconciliation."),
        ],
        "context": {},
        "prefetch_context": "",
        "answer": "",
    }

    result = asyncio.run(service._prefetch_node(state))

    assert result == {"prefetch_context": ""}
    experience.begin.assert_not_awaited()


def test_prefetch_plan_uses_unambiguous_similarity_names(caplog) -> None:
    experience = SimpleNamespace(
        begin=AsyncMock(
            return_value=PrefetchLookup(
                observation_id="observation-1",
                suggestions=[],
                neighbor_count=2,
                max_similarity=0.61,
                neighbor_similarities=[0.61, 0.42],
            )
        )
    )
    service = AgentService(
        settings=AgentSettings(),
        models=FakeModels("openai"),
        sessions=SimpleNamespace(),
        tools=[],
        tool_experience=experience,
    )
    state = {
        "request_id": "request-1",
        "thread_id": "thread-1",
        "user_text": "Спроектируй интеграцию Check_MK.",
        "messages": [HumanMessage(content="Спроектируй интеграцию Check_MK.")],
        "context": {},
        "prefetch_context": "",
        "answer": "",
    }

    with caplog.at_level(logging.INFO, logger="nerdush.agent.service"):
        result = asyncio.run(service._prefetch_node(state))

    record = next(
        item.message
        for item in caplog.records
        if item.message.startswith("PREFETCH_PLAN ")
    )
    payload = json.loads(record.removeprefix("PREFETCH_PLAN "))
    assert result == {"prefetch_context": ""}
    assert payload["retrieved_similarities"] == [0.61, 0.42]
    assert payload["best_match_similarity"] == 0.61
    assert payload["similarity_threshold"] == 0.8
    assert "min_similarity" not in payload
    assert "max_similarity" not in payload


def test_canonical_checkpoint_turn_is_append_only_until_rollover() -> None:
    service = _service("openai")
    state = {
        "user_text": "next",
        "segment_rolled_over": False,
    }

    appended = service._checkpoint_turn_update(state, "answer", metadata={})
    rolled = service._checkpoint_turn_update(
        {**state, "segment_rolled_over": True},
        "answer",
        metadata={},
        prepared_messages=[
            HumanMessage(content="overlap"),
            AIMessage(content="prior"),
            HumanMessage(content="next"),
        ],
    )

    assert [type(item).__name__ for item in appended] == [
        "HumanMessage",
        "AIMessage",
    ]
    assert getattr(rolled[0], "id", None) == REMOVE_ALL_MESSAGES
    assert [item.content for item in rolled[1:]] == [
        "overlap",
        "prior",
        "next",
        "answer",
    ]


def test_load_context_does_not_rewrite_canonical_checkpoint() -> None:
    sessions = SimpleNamespace(load_context=AsyncMock(return_value={}))
    service = AgentService(
        settings=AgentSettings(),
        models=FakeModels("openai"),
        sessions=sessions,
        tools=[],
    )
    messages = [HumanMessage(content="one"), AIMessage(content="two")]

    update = asyncio.run(
        service._load_context(
            {
                "request_id": "request-load",
                "thread_id": "thread-load",
                "user_text": "three",
                "messages": messages,
            }
        )
    )

    assert "messages" not in update


def test_persist_registers_tool_experience_in_durable_outbox() -> None:
    sessions = SimpleNamespace(persist_turn=AsyncMock())
    experience = SimpleNamespace(
        prepare_completion=lambda snapshot: {
            "agent_tools": [{"name": "get_problem_services"}],
            "prefetched_tools": [],
        }
    )
    outbox = SimpleNamespace()
    service = AgentService(
        settings=AgentSettings(),
        models=FakeModels("openai"),
        sessions=sessions,
        tools=[],
        tool_experience=experience,
        persistence_outbox=outbox,
    )
    service._active_tool_observations["request-persist"] = "obs-7"
    state = {
        "request_id": "request-persist",
        "thread_id": "thread-persist",
        "user_text": "question",
        "user_received_at": 10.0,
        "answer": "answer",
        "context": {},
        "messages": [HumanMessage(content="question"), AIMessage(content="answer")],
        "route_decision": {},
    }

    with tool_request_scope("request-persist", user_text="question"):
        asyncio.run(service._persist(state))

    kwargs = sessions.persist_turn.await_args.kwargs
    assert kwargs["outbox"] is outbox
    assert len(kwargs["outbox_jobs"]) == 2
    l2_job = next(
        item for item in kwargs["outbox_jobs"] if item.kind == "l2_profile_update"
    )
    assert l2_job.payload == {"thread_id": "thread-persist"}
    job = next(
        item
        for item in kwargs["outbox_jobs"]
        if item.kind == "tool_experience_complete"
    )
    assert job.job_id == "tool-experience:obs-7"
    assert job.kind == "tool_experience_complete"
    assert job.payload == {
        "observation_id": "obs-7",
        "agent_tools": [{"name": "get_problem_services"}],
        "prefetched_tools": [],
    }
    assert "request-persist" not in service._active_tool_observations


def test_route_node_enforces_explicit_level_over_nlp_policy() -> None:
    service = _service("openai")
    decision = SimpleNamespace(
        as_dict=lambda: {
            "path_map_version": "v1",
            "language": "ru",
            "decision_status": "matched",
            "path_id": "generic",
            "destination": "answer",
            "matched_record_ids": [],
            "route_plan": [],
            "policy": {"delegation_level": "E3"},
        }
    )
    service.nlp_router = SimpleNamespace(route=AsyncMock(return_value=decision))

    result = asyncio.run(
        service._route_request_node(
            {
                "request_id": "request-explicit-e4",
                "routing_text": "Проведи E4-анализ node3.",
                "messages": [],
                "detected_language": "ru",
                "language_confidence": 0.99,
            }
        )
    )

    assert result["requested_delegation_level"] == "E4"
    assert result["route_decision"]["policy"]["delegation_level"] == "E4"
    assert result["route_decision"]["policy"]["delegation_source"] == "explicit_request"

def test_understanding_cache_hit_bypasses_llm_and_uses_rebound_target() -> None:
    service = _service("openai")
    cached = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="Покажи проблемы node2",
        seed_entities=["node2"],
        information_needed=[
            InformationRequest(
                subject="Проблемы node2",
                target="node2",
                information_kind="service_health",
                data_paths=["system.summary"],
            )
        ],
        confidence=0.97,
        explanation="Cached intent rebound to current host",
    )
    cache = SimpleNamespace(
        lookup=AsyncMock(
            return_value=SimpleNamespace(
                hit=SimpleNamespace(
                    cache_id="cache-1",
                    similarity=0.98,
                    understanding=cached,
                )
            )
        ),
        store=AsyncMock(),
    )
    service.understanding_cache = cache
    service._invoke = AsyncMock(side_effect=AssertionError("LLM must not run"))
    state = {
        "request_id": "request-1",
        "thread_id": "thread-1",
        "user_text": "Покажи проблемы node2",
        "detected_language": "ru",
        "language_confidence": 0.99,
        "messages": [],
        "context": {},
        "route_decision": {
            "decision_status": "fallback",
            "path_id": "fallback_investigation",
            "destination": "conversation",
            "evidence_requirements": {},
            "policy": {},
        },
    }

    result = asyncio.run(service._understand_request_node(state))

    service._invoke.assert_not_awaited()
    cache.store.assert_not_awaited()
    assert result["request_understanding"]["seed_entities"] == ["node2"]
    assert result["request_understanding"]["information_needed"][0]["target"] == "node2"
    assert result["route_decision"]["path_id"] == "cache_infrastructure_query"
    assert (
        result["route_decision"]["policy"]["understanding_source"]
        == "semantic_cache"
    )
    assert (
        result["route_decision"]["policy"]["understanding_cache_similarity"]
        == 0.98
    )

def _understanding_state(user_text: str) -> dict:
    return {
        "request_id": "request-understanding",
        "thread_id": "thread-understanding",
        "user_text": user_text,
        "detected_language": "ru",
        "language_confidence": 0.99,
        "messages": [],
        "context": {},
        "route_decision": {
            "decision_status": "fallback",
            "path_id": "fallback_conversation",
            "destination": "conversation",
            "evidence_requirements": {},
            "policy": {},
        },
    }


def test_understanding_llm_receives_host_identity_catalog() -> None:
    service = _service("openai")
    service.topology_repository = SimpleNamespace(
        host_identity_catalog=AsyncMock(
            return_value=[
                {
                    "name": "monitoring",
                    "aliases": ["monitoring.evogene.secure"],
                    "ips": ["192.168.52.22"],
                }
            ]
        )
    )
    trained = RequestUnderstanding(
        request_type="conversation",
        objective="Привет",
        confidence=0.99,
        explanation="Greeting",
    )
    service._invoke = AsyncMock(
        return_value=AIMessage(content=trained.model_dump_json())
    )

    asyncio.run(service._understand_request_node(_understanding_state("Привет")))

    service.topology_repository.host_identity_catalog.assert_awaited_once_with(
        limit=500,
    )
    messages = service._invoke.await_args.args[1]
    assert [type(message).__name__ for message in messages] == [
        "HumanMessage",
        "HumanMessage",
    ]
    prompt_prefix = messages[0].content[0]["text"]
    prompt_request = messages[1].content
    assert (
        '{"name":"monitoring","aliases":["monitoring.evogene.secure"],'
        '"ips":["192.168.52.22"]}'
        in prompt_prefix
    )
    assert "JSON schema:" in prompt_prefix
    assert "Current user request:" not in prompt_prefix
    assert "Current user request:\nПривет" in prompt_request
    assert "Known infrastructure hosts" not in prompt_request


def test_successful_understanding_llm_call_trains_cache() -> None:
    service = _service("openai")
    probe = SimpleNamespace(hit=None)
    cache = SimpleNamespace(
        lookup=AsyncMock(return_value=probe),
        store=AsyncMock(return_value=True),
    )
    service.understanding_cache = cache
    trained = RequestUnderstanding(
        request_type="conversation",
        objective="Объясни HNSW",
        confidence=0.96,
        explanation="General technical question",
    )
    service._invoke = AsyncMock(
        return_value=AIMessage(content=trained.model_dump_json())
    )

    result = asyncio.run(
        service._understand_request_node(
            _understanding_state("Объясни HNSW")
        )
    )

    service._invoke.assert_awaited_once()
    cache.store.assert_awaited_once()
    assert cache.store.await_args.args[0] is probe
    assert cache.store.await_args.args[1] == trained
    assert result["route_decision"]["policy"]["understanding_source"] == "llm"


def test_understanding_cache_failure_falls_back_to_llm() -> None:
    service = _service("openai")
    cache = SimpleNamespace(
        lookup=AsyncMock(side_effect=RuntimeError("redis unavailable")),
        store=AsyncMock(),
    )
    service.understanding_cache = cache
    trained = RequestUnderstanding(
        request_type="conversation",
        objective="Привет",
        confidence=0.99,
        explanation="Greeting",
    )
    service._invoke = AsyncMock(
        return_value=AIMessage(content=trained.model_dump_json())
    )

    result = asyncio.run(
        service._understand_request_node(_understanding_state("Привет"))
    )

    service._invoke.assert_awaited_once()
    cache.store.assert_not_awaited()
    assert result["request_understanding"]["request_type"] == "conversation"
    assert result["route_decision"]["policy"]["understanding_source"] == "llm"
