from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from nerdush.agent.service import AgentService
from nerdush.config import AgentSettings
from nerdush.models import ResolvedChatCandidate
from nerdush.tool_runtime import (
    current_tool_state,
    evidence_manifest,
    mark_visible,
    remember_entry,
    remember_model_view,
    tool_call_origin,
    tool_request_scope,
)


class ContractModels:
    # Initialize ContractModels from the supplied settings and collaborators.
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


# Regression case: request routing envelope uses only verified current message.
def test_request_routing_envelope_uses_only_verified_current_message() -> None:
    current = "Show me the status of worker4-hpc"
    state = {
        "user_text": "[Message being replied to]\nShow me pf01\n\n"
        f"[Current user message]\n{current}",
        "routing_text": current,
        "request_fingerprint": hashlib.sha256(current.encode("utf-8")).hexdigest()[:16],
    }

    assert AgentService._verified_routing_text(state) == current
    state["routing_text"] = "Show me pf01"
    with pytest.raises(RuntimeError, match="request_routing_envelope_mismatch"):
        AgentService._verified_routing_text(state)


# Set up the test scenario for sessions.
def _sessions():
    return SimpleNamespace(
        load=AsyncMock(return_value=[]),
        load_context=AsyncMock(return_value={}),
        append_turn=AsyncMock(),
        save_context=AsyncMock(),
        record_llm_usage=AsyncMock(),
    )


# Regression case: evidence manifest has provenance freshness and no raw content.
def test_evidence_manifest_has_provenance_freshness_and_no_raw_content() -> None:
    payload = json.dumps(
        {"error": "upstream unavailable", "secret": "RAW_SECRET"},
        sort_keys=True,
    )
    arguments = {
        "host": "node3",
        "service": "CPU load",
        "password": "TOP_SECRET",
        "query": "free-form user content",
    }

    with (
        tool_request_scope("request-evidence", evidence_ttl_seconds=30.0),
        tool_call_origin("runtime-evidence"),
    ):
        entry = remember_entry(
            name="get_host_context",
            arguments=arguments,
            payload=payload,
            payload_chars=len(payload),
            baseline_chars=len(payload),
            encoding="json",
            visible_to_model=False,
        )
        assert entry is not None
        initial = evidence_manifest()[0]
        mark_visible("get_host_context", arguments)
        visible = evidence_manifest()[0]
        projected = remember_model_view(entry, payload='{"status":"error"}')
        assert projected is not None
        projected_manifest = evidence_manifest()[1]

    assert initial == {
        "evidence_id": "E1",
        "evidence_ref": "request-evidence:E1",
        "source": "checkmk",
        "tool": "get_host_context",
        "normalized_arguments": {"host": "node3", "service": "CPU load"},
        "target": "node3",
        "collected_at": entry.fetched_at,
        "fresh_until": entry.fetched_at + 30.0,
        "status": "error",
        "payload_hash": hashlib.sha256(payload.encode()).hexdigest(),
        "origin": "runtime-evidence",
        "visibility": "runtime",
    }
    assert visible["visibility"] == "runtime"
    assert projected_manifest["visibility"] == "model"
    serialized = json.dumps(initial, ensure_ascii=False)
    assert "RAW_SECRET" not in serialized
    assert "TOP_SECRET" not in serialized
    assert "free-form user content" not in serialized
    assert current_tool_state() is None


# Regression case: checkpoint contains only canonical transcript and context.
def test_checkpoint_contains_only_canonical_transcript_and_context() -> None:
    checkpointer = InMemorySaver()
    service = AgentService(
        settings=AgentSettings(),
        models=ContractModels(),
        sessions=_sessions(),
        tools=[],
        checkpointer=checkpointer,
    )
    # This test drives _invoke by invocation index. A catalog miss now reaches
    # understand_request first, so keep the classifier out of that count: the
    # subject here is what the checkpoint retains, not request classification.
    service.context_broker = service.context_broker.model_copy(
        update={"classifier_enabled": False}
    )
    invocations: list[list] = []

    # Invoke the requested value.
    async def invoke(_candidate, messages, **_kwargs):
        invocations.append(list(messages))
        if len(invocations) == 1:
            raw_payload = '{"host":"node3","secret":"RAW_LIVE_PAYLOAD"}'
            remember_entry(
                name="get_host_context",
                arguments={"host": "node3", "password": "TOP_SECRET"},
                payload=raw_payload,
                payload_chars=len(raw_payload),
                baseline_chars=len(raw_payload),
                encoding="json",
                visible_to_model=True,
            )
            current_user = messages[-1]
            return {
                "messages": [
                    current_user,
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "get_host_context",
                                "args": {"host": "node3"},
                                "id": "tool-1",
                                "type": "tool_call",
                            }
                        ],
                    ),
                    ToolMessage(content=raw_payload, tool_call_id="tool-1"),
                    AIMessage(content="node3 is UP"),
                ]
            }
        runtime = current_tool_state()
        assert runtime is not None
        assert runtime.entries == {}
        return AIMessage(content="No stale evidence was reused")

    service._invoke = invoke
    first = asyncio.run(
        service.respond("thread-contract", "Inspect node3", request_id="request-1")
    )

    config = {"configurable": {"thread_id": "thread-contract"}}
    first_checkpoint = service.graph.get_state(config).values
    assert first == "node3 is UP"
    assert set(first_checkpoint) == {"messages", "context"}
    assert [type(item).__name__ for item in first_checkpoint["messages"]] == [
        "HumanMessage",
        "AIMessage",
    ]
    evidence_ref = first_checkpoint["messages"][-1].additional_kwargs[
        "evidence_refs"
    ][0]
    assert evidence_ref["evidence_ref"] == "request-1:E1"
    assert evidence_ref["normalized_arguments"] == {"host": "node3"}

    serialized = json.dumps(first_checkpoint, default=str, ensure_ascii=False)
    for forbidden in (
        "RAW_LIVE_PAYLOAD",
        "TOP_SECRET",
        "ToolMessage",
        "SystemMessage",
                "dynamic_context",
        "request_id",
        "user_text",
        "response_plan",
    ):
        assert forbidden not in serialized

    second = asyncio.run(
        service.respond("thread-contract", "Continue", request_id="request-2")
    )
    assert second == "No stale evidence was reused"
    assert [type(item).__name__ for item in invocations[1]] == [
        "HumanMessage",
        "AIMessage",
        "HumanMessage",
    ]
    assert all(
        not isinstance(item, (SystemMessage, ToolMessage)) for item in invocations[1]
    )
    second_checkpoint = service.graph.get_state(config).values
    assert set(second_checkpoint) == {"messages", "context"}
    assert [type(item).__name__ for item in second_checkpoint["messages"]] == [
        "HumanMessage",
        "AIMessage",
        "HumanMessage",
        "AIMessage",
    ]


# Regression case: load context removes legacy dynamic and tool messages.
def test_load_context_removes_legacy_dynamic_and_tool_messages() -> None:
    service = AgentService(
        settings=AgentSettings(),
        models=ContractModels(),
        sessions=_sessions(),
        tools=[],
    )
    state = {
        "request_id": "request-migration",
        "thread_id": "thread-migration",
        "user_text": "Continue",
        "user_received_at": 0.0,
        "messages": [
            HumanMessage(content="Inspect node3"),
            SystemMessage(content="[Dynamic conversation state] STALE"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "get_host_context",
                        "args": {"host": "node3"},
                        "id": "legacy-tool",
                        "type": "tool_call",
                    }
                ],
            ),
            ToolMessage(content="RAW_LEGACY", tool_call_id="legacy-tool"),
            AIMessage(content="node3 is UP"),
        ],
        "context": {},
    }

    result = asyncio.run(service._load_context(state))

    assert [type(item).__name__ for item in result["messages"][1:]] == [
        "HumanMessage",
        "AIMessage",
    ]
    assert "STALE" not in str(result["messages"])
    assert "RAW_LEGACY" not in str(result["messages"])
