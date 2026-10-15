from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from nerdush.agent.budget_middleware import (
    ModelInputBudgetExceeded,
    ModelInputBudgetMiddleware,
)
from nerdush.agent.model_pipeline import (
    ModelCallCandidate,
    ModelCallPipelineMiddleware,
    _fit_tool_messages,
    selected_model_candidate,
)
from nerdush.agent.progress import progress_callback_scope
from nerdush.config import (
    ConversationSegmentSettings,
    RetrySettings,
    SessionPassportSettings,
)
from nerdush.observability import (
    build_orchestration_baseline,
    llm_request_context,
    orchestration_trace_context,
)
from nerdush.tool_runtime import remember_entry, tool_request_scope
from pydantic import PrivateAttr


# Set up the test scenario for settings.
def _settings(*, context_length: int = 4096) -> ConversationSegmentSettings:
    return ConversationSegmentSettings(
        context_length=context_length,
        max_output_tokens=256,
        tool_result_reserve_tokens=0,
        safety_margin_tokens=0,
        chars_per_token=1,
        per_message_overhead_tokens=0,
        session_passport=SessionPassportSettings(max_input_tokens=1000),
    )


# Set up the test scenario for candidate.
def _candidate(
    label: str,
    *,
    context_length: int = 4096,
    max_output_tokens: int = 256,
) -> ModelCallCandidate:
    model_name, connection_name = label.split("@", 1)
    return ModelCallCandidate(
        label=label,
        model_name=model_name,
        connection_name=connection_name,
        model=SimpleNamespace(label=label),
        static_system_message=SystemMessage(content=f"SYSTEM:{label}"),
        context_length=context_length,
        max_output_tokens=max_output_tokens,
    )


# Regression case: provider fallback reuses accumulated tool exchange.
def test_provider_fallback_reuses_accumulated_tool_exchange() -> None:
    primary = _candidate("primary@openai")
    fallback = _candidate("fallback@fireworks")
    middleware = ModelCallPipelineMiddleware(
        [primary, fallback],
        budget_settings=_settings(),
        tools=[],
    )
    tool_result = ToolMessage(
        content="verified node3 state",
        tool_call_id="tool-1",
    )
    request = ModelRequest(
        model=primary.model,
        messages=[
            primary.static_system_message,
            HumanMessage(content="Check node3"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "tool-1",
                        "name": "get_host_context",
                        "args": {"host": "node3"},
                    }
                ],
            ),
            tool_result,
        ],
    )
    seen_messages: list[list] = []

    # Set up the test scenario for handler.
    async def handler(candidate_request: ModelRequest) -> ModelResponse:
        seen_messages.append(candidate_request.messages)
        if candidate_request.model is primary.model:
            raise RuntimeError("provider unavailable")
        assert candidate_request.messages[-1] is tool_result
        assert candidate_request.messages[0].content == "SYSTEM:fallback@fireworks"
        return ModelResponse(result=[AIMessage(content="node3 is UP")])

    events = []
    with orchestration_trace_context("pipeline-fallback") as trace, llm_request_context("pipeline-fallback"), progress_callback_scope(events.append):
        response = asyncio.run(middleware.awrap_model_call(request, handler))
        baseline = build_orchestration_baseline(
            trace=trace,
            timing=None,
            usage={},
            success=True,
        )

    assert [e.metadata["model"] for e in events if e.phase == "model_call" and e.status == "started"] == ["primary", "fallback"]
    assert any(e.phase == "model_fallback" and e.status == "completed" for e in events)
    assert len(seen_messages) == 2
    assert selected_model_candidate(response.result) == (
        "fallback@fireworks",
        "fallback",
        "fireworks",
    )
    assert baseline["models"]["attempt_count"] == 2
    assert baseline["models"]["model_call_count"] == 1
    assert baseline["models"]["fallback_count"] == 1
    assert [
        item["model_call_index"] for item in baseline["models"]["attempts"]
    ] == [1, 1]


# Regression case: transient provider retry stays inside one model call.
def test_transient_provider_retry_stays_inside_one_model_call() -> None:
    primary = _candidate("primary@openai")
    middleware = ModelCallPipelineMiddleware(
        [primary],
        budget_settings=_settings(),
        tools=[],
        retry_settings=RetrySettings(
            provider_max_attempts=2,
            node_max_attempts=1,
            tool_max_attempts=1,
            initial_delay_seconds=0,
            max_delay_seconds=0,
            jitter=False,
        ),
    )
    request = ModelRequest(
        model=primary.model,
        messages=[HumanMessage(content="hello")],
    )
    calls = 0

    # Set up the test scenario for handler.
    async def handler(_request: ModelRequest) -> ModelResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("temporary")
        return ModelResponse(result=[AIMessage(content="ok")])

    events = []
    with orchestration_trace_context("provider-retry") as trace, llm_request_context("provider-retry"), progress_callback_scope(events.append):
        response = asyncio.run(middleware.awrap_model_call(request, handler))
        baseline = build_orchestration_baseline(
            trace=trace,
            timing=None,
            usage={},
            success=True,
        )

    attempts = [e for e in events if e.phase == "model_call" and e.status == "started"]
    assert [e.metadata["attempt"] for e in attempts] == [1, 2]
    assert len({e.operation_id for e in attempts}) == 2
    waiting = [e for e in events if e.phase == "retry_wait" and e.status == "started"]
    assert len(waiting) == 1 and waiting[0].metadata["attempt"] == 2
    assert waiting[0].metadata["reason"] == "transient_timeout_or_connection"
    assert calls == 2
    assert response.result[-1].text == "ok"
    assert baseline["models"]["model_call_count"] == 1
    assert baseline["resilience"]["retry_count"] == 1


class _ScriptedToolModel(BaseChatModel):
    role: str
    calls: int = 0
    _seen: list[list] = PrivateAttr(default_factory=list)

    # Bind tools.
    def bind_tools(self, _tools, **_kwargs):
        return self

    # Set up the test scenario for llm type.
    @property
    def _llm_type(self) -> str:
        return f"scripted-{self.role}"

    # Set up the test scenario for generate.
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._seen.append(list(messages))
        self.calls += 1
        if self.role == "primary" and self.calls == 1:
            message = AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "tool-1",
                        "name": "probe_host",
                        "args": {"host": "node3"},
                    }
                ],
            )
        elif self.role == "primary":
            raise RuntimeError("provider unavailable after tool result")
        else:
            assert any(isinstance(item, ToolMessage) for item in messages)
            message = AIMessage(content="fallback used existing evidence")
        return ChatResult(generations=[ChatGeneration(message=message)])


# Regression case: real agent loop does not repeat tool after model fallback.
def test_real_agent_loop_does_not_repeat_tool_after_model_fallback() -> None:
    calls = 0

    @tool
    def probe_host(host: str) -> str:
        """Read one host state."""

        nonlocal calls
        calls += 1
        return f"{host} UP"

    primary_model = _ScriptedToolModel(role="primary")
    fallback_model = _ScriptedToolModel(role="fallback")
    primary = ModelCallCandidate(
        "primary@openai",
        "primary",
        "openai",
        primary_model,
        SystemMessage(content="SYSTEM:primary"),
        4096,
        256,
    )
    fallback = ModelCallCandidate(
        "fallback@fireworks",
        "fallback",
        "fireworks",
        fallback_model,
        SystemMessage(content="SYSTEM:fallback"),
        4096,
        256,
    )
    middleware = ModelCallPipelineMiddleware(
        [primary, fallback],
        budget_settings=_settings(),
        tools=[probe_host],
    )
    agent = create_agent(
        primary_model,
        tools=[probe_host],
        middleware=[middleware],
    )

    result = asyncio.run(
        agent.ainvoke(
            {
                "messages": [
                    SystemMessage(content="SYSTEM:primary"),
                    HumanMessage(content="Check node3"),
                ]
            }
        )
    )

    assert result["messages"][-1].text == "fallback used existing evidence"
    assert calls == 1
    assert primary_model.calls == 2
    assert fallback_model.calls == 1
    assert any(
        isinstance(item, ToolMessage) for item in fallback_model._seen[-1]
    )


# Regression case: model specific budget fails closed without blind fallback.
def test_model_specific_budget_fails_closed_without_blind_fallback() -> None:
    primary = _candidate("primary@openai", context_length=2048)
    fallback = _candidate("fallback@fireworks", context_length=4096)
    middleware = ModelCallPipelineMiddleware(
        [primary, fallback],
        budget_settings=_settings(),
        tools=[],
    )
    request = ModelRequest(
        model=primary.model,
        messages=[HumanMessage(content="x" * 1900)],
    )
    handler_calls = 0

    # Set up the test scenario for handler.
    async def handler(_request: ModelRequest) -> ModelResponse:
        nonlocal handler_calls
        handler_calls += 1
        return ModelResponse(result=[AIMessage(content="should not run")])

    with pytest.raises(ModelInputBudgetExceeded):
        asyncio.run(middleware.awrap_model_call(request, handler))

    assert handler_calls == 0


def test_large_input_reaches_a_model_with_a_larger_context_window() -> None:
    """Keep the complete request above 64K when the selected model can accept it."""
    candidate = _candidate("primary@openai", context_length=196_608)
    middleware = ModelCallPipelineMiddleware(
        [candidate], budget_settings=_settings(), tools=[],
    )
    content = "x" * 70_000
    request = ModelRequest(model=candidate.model, messages=[HumanMessage(content=content)])
    seen = []

    async def handler(bound_request: ModelRequest) -> ModelResponse:
        seen.append(bound_request.messages[-1].content)
        return ModelResponse(result=[AIMessage(content="complete")])

    response = asyncio.run(middleware.awrap_model_call(request, handler))
    assert seen == [content]
    assert response.result[-1].content == "complete"


# Regression case: hidden reasoning is removed without model fallback.
def test_hidden_reasoning_is_removed_without_model_fallback() -> None:
    primary = _candidate("primary@openai")
    fallback = _candidate("fallback@fireworks")
    middleware = ModelCallPipelineMiddleware(
        [primary, fallback],
        budget_settings=_settings(),
        tools=[],
    )
    request = ModelRequest(
        model=primary.model,
        messages=[HumanMessage(content="Diagnose node3")],
    )

    # Set up the test scenario for handler.
    async def handler(candidate_request: ModelRequest) -> ModelResponse:
        if candidate_request.model is primary.model:
            return ModelResponse(
                result=[
                    AIMessage(content="<think>private</think>Primary final answer")
                ]
            )
        return ModelResponse(result=[AIMessage(content="Safe final answer")])

    response = asyncio.run(middleware.awrap_model_call(request, handler))

    assert response.result[-1].text == "Primary final answer"
    assert selected_model_candidate(response.result)[0] == "primary@openai"


# Regression case: older tool message moves to retrievable reference when window fills.
def test_older_tool_message_moves_to_retrievable_reference_when_window_fills() -> None:
    budget = ModelInputBudgetMiddleware(_settings(), [])
    old_result = "x" * 3600
    messages = [
        HumanMessage(content="Compare the observations"),
        AIMessage(content="", tool_calls=[
            {"name": "large_inventory", "args": {}, "id": "old", "type": "tool_call"},
            {"name": "small_inventory", "args": {}, "id": "new", "type": "tool_call"},
        ]),
        ToolMessage(content=old_result, tool_call_id="old", name="large_inventory"),
        ToolMessage(content="new evidence", tool_call_id="new", name="small_inventory"),
    ]
    with tool_request_scope("window"):
        entry = remember_entry(
            name="large_inventory", arguments={}, payload=old_result,
            payload_chars=len(old_result), baseline_chars=len(old_result),
            encoding="json", visible_to_model=True,
        )
        compacted = _fit_tool_messages(messages, budget)
        assert entry is not None
        assert entry.payload == old_result
        assert entry.evidence_ref in compacted[2].content
        assert compacted[3].content == "new evidence"
        assert budget.remaining_tokens(compacted) >= 512


def test_history_compaction_preserves_newest_source_page_until_model_reads_it():
    settings = ConversationSegmentSettings(context_length=8192, max_output_tokens=1024,
        tool_result_reserve_tokens=4096, safety_margin_tokens=1500)
    budget = ModelInputBudgetMiddleware(settings, [])
    page = json.dumps({"messages": [{"content": "source " * 850}], "next_cursor": "next", "complete": False})
    messages = [HumanMessage(content="Find the exact earlier command"),
        AIMessage(content="", tool_calls=[{"name": "get_conversation_segment", "id": "old-page",
            "args": {"chunk_id": "s:0001"}}]),
        ToolMessage(content=page, tool_call_id="old-page", name="get_conversation_segment"),
        AIMessage(content="", tool_calls=[{"name": "get_conversation_segment", "id": "new-page",
            "args": {"chunk_id": "s:0001", "cursor": "next"}}]),
        ToolMessage(content=page, tool_call_id="new-page", name="get_conversation_segment")]
    with tool_request_scope("history-pages"):
        compacted = _fit_tool_messages(messages, budget)
    assert "conversation-history-reference/v2" in compacted[2].content
    assert compacted[4].content == page
    assert compacted[4].tool_call_id == "new-page"
    budget.check_messages(compacted)
