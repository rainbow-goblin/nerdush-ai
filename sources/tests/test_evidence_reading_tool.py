"""register_evidence_reading_tools no longer needs the whole tool factory
built just to exercise it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import patch

from nerdush.agent.evidence_reading_tool import register_evidence_reading_tools
from nerdush.config import ToolLoggingSettings


def _tools():
    return {
        tool.name: tool
        for tool in register_evidence_reading_tools(
            tool_logging=ToolLoggingSettings(enabled=False),
            tool_result_encoding="compact",
        )
    }


def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


def _entry(**overrides):
    base = {
        "evidence_id": "E1",
        "evidence_ref": "req1:E1",
        "payload": '{"rows": [1, 2, 3]}',
        "visible_to_model": True,
        "evidence_kind": "model_view",
        "status": "ok",
        "name": "get_host_context",
        "source": "checkmk",
        "target": "node2",
        "fetched_at": 1_700_000_000.0,
    }
    base.update(overrides)
    base.setdefault("payload_hash", hashlib.sha256(base["payload"].encode()).hexdigest())
    return SimpleNamespace(**base)


def test_registers_the_one_tool() -> None:
    tools = _tools()
    assert set(tools) == {"read_evidence_parts"}


def test_reports_unavailable_registry_outside_a_request() -> None:
    tools = _tools()
    with patch(
        "nerdush.agent.evidence_reading_tool.current_tool_state",
        return_value=None,
    ):
        result = _invoke(tools["read_evidence_parts"], evidence_refs="req1:E1")
    assert result == {"error": "evidence_registry_unavailable"}


def test_requires_at_least_one_reference() -> None:
    tools = _tools()
    state = SimpleNamespace(entries={})
    with patch(
        "nerdush.agent.evidence_reading_tool.current_tool_state",
        return_value=state,
    ):
        result = _invoke(tools["read_evidence_parts"], evidence_refs="   ")
    assert result == {"error": "evidence_refs_required"}


def test_loads_a_known_reference_and_marks_it_loaded() -> None:
    entry = _entry()
    state = SimpleNamespace(entries={"req1:E1": entry})
    tools = _tools()
    with (
        patch(
            "nerdush.agent.evidence_reading_tool.current_tool_state",
            return_value=state,
        ),
        patch(
            "nerdush.agent.evidence_reading_tool.mark_evidence_parts_loaded"
        ) as marked,
    ):
        result = _invoke(tools["read_evidence_parts"], evidence_refs="req1:E1")

    assert result["coverage"]["complete"] is True
    assert len(result["loaded"]) == 1
    assert result["loaded"][0]["evidence_id"] == "E1"
    marked.assert_called_once()


def test_unknown_reference_is_reported_not_loaded() -> None:
    state = SimpleNamespace(entries={})
    tools = _tools()
    with patch(
        "nerdush.agent.evidence_reading_tool.current_tool_state",
        return_value=state,
    ):
        result = _invoke(tools["read_evidence_parts"], evidence_refs="req1:E99")

    assert result["unknown"] == ["req1:E99"]
    assert result["loaded"] == []
    assert result["coverage"]["complete"] is False


def test_excludes_consult_model_and_itself_from_candidate_entries() -> None:
    hidden = _entry(
        evidence_id="E2",
        evidence_ref="req1:E2",
        name="consult_model",
    )
    state = SimpleNamespace(entries={"req1:E2": hidden})
    tools = _tools()
    with patch(
        "nerdush.agent.evidence_reading_tool.current_tool_state",
        return_value=state,
    ):
        result = _invoke(tools["read_evidence_parts"], evidence_refs="req1:E2")

    assert result["unknown"] == ["req1:E2"]
