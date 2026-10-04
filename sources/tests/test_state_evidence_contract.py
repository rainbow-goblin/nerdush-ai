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


# Regression case: load context removes legacy dynamic and tool messages.
