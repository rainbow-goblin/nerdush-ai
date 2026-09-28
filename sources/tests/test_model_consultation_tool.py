"""register_model_consultation_tools no longer needs the whole tool factory
built just to exercise it. consult_model has the most branches of any tool
in this split, so these tests focus on the registration guard and the
handful of policy branches that don't require faking the full
tool_runtime request-state machinery.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nerdush.agent.model_consultation_tool import register_model_consultation_tools
from nerdush.config import (
    DelegationLevelSettings,
    DelegationSettings,
    ToolLoggingSettings,
)


# Set up the test scenario for delegation.
def _delegation(**overrides):
    base = {
        "enabled": True,
        "max_level": 3,
        "max_calls_per_request": 2,
        "levels": {
            "E2": DelegationLevelSettings(models=["strong-model"], min_evidence_calls=0),
        },
    }
    base.update(overrides)
    return DelegationSettings(**base)


# Set up the test scenario for tools.
def _tools(*, enable_model_consultation=True, delegation=None, models=None):
    models = models or SimpleNamespace(
        consultation_profiles=lambda: ["strong-model"],
        chat=AsyncMock(),
    )
    return {
        tool.name: tool
        for tool in register_model_consultation_tools(
            models,
            enable_model_consultation=enable_model_consultation,
            delegation=delegation if delegation is not None else _delegation(),
            tool_logging=ToolLoggingSettings(enabled=False),
            tool_result_encoding="compact",
        )
    }


# Invoke the requested value.
def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


# Regression case: registers nothing when model consultation is disabled.
def test_registers_nothing_when_model_consultation_is_disabled() -> None:
    tools = _tools(enable_model_consultation=False)
    assert tools == {}


# Regression case: registers nothing when delegation itself is disabled.
def test_registers_nothing_when_delegation_itself_is_disabled() -> None:
    tools = _tools(delegation=DelegationSettings(enabled=False))
    assert tools == {}


# Regression case: registers the one tool when enabled.
def test_registers_the_one_tool_when_enabled() -> None:
    tools = _tools()
    assert set(tools) == {"consult_model"}


# Regression case: invalid delegation level is rejected.
def test_invalid_delegation_level_is_rejected() -> None:
    tools = _tools()
    with patch(
        "nerdush.agent.model_consultation_tool.current_tool_state",
        return_value=None,
    ):
        result = _invoke(tools["consult_model"], level="not-a-level", task="help")
    assert result == {
        "delegated_final": False,
        "error": "invalid_delegation_level",
        "level": "NOT-A-LEVEL",
    }


# Regression case: level above max level is rejected.
def test_level_above_max_level_is_rejected() -> None:
    tools = _tools(delegation=_delegation(max_level=1))
    with patch(
        "nerdush.agent.model_consultation_tool.current_tool_state",
        return_value=None,
    ):
        result = _invoke(tools["consult_model"], level="E2", task="help")
    assert result == {
        "delegated_final": False,
        "error": "delegation_level_not_allowed",
        "max_level": 1,
    }


# Regression case: unconfigured level is rejected.
def test_unconfigured_level_is_rejected() -> None:
    tools = _tools(delegation=_delegation(levels={}))
    with patch(
        "nerdush.agent.model_consultation_tool.current_tool_state",
        return_value=None,
    ):
        result = _invoke(tools["consult_model"], level="E2", task="help")
    assert result == {
        "delegated_final": False,
        "error": "delegation_level_not_configured",
    }


# Regression case: action evidence requires action dsl origin.
def test_action_evidence_requires_action_dsl_origin() -> None:
    tools = _tools()
    with patch(
        "nerdush.agent.model_consultation_tool.current_origin",
        return_value="agent",
    ):
        result = _invoke(
            tools["consult_model"],
            level="E2",
            task="help",
            action_evidence={"foo": "bar"},
        )
    assert result == {
        "delegated_final": False,
        "error": "action_evidence_not_permitted",
    }


# Regression case: successful delegation removes reasoning and keeps the model answer.
def test_successful_delegation_removes_reasoning_and_keeps_the_model_answer() -> None:
    chat_response = SimpleNamespace(
        content="<reasoning>private</reasoning>the final answer"
    )
    models = SimpleNamespace(
        consultation_profiles=lambda: ["strong-model"],
        chat=lambda profile, **kwargs: SimpleNamespace(
            ainvoke=AsyncMock(return_value=chat_response)
        ),
    )
    tools = _tools(models=models)
    state = SimpleNamespace(
        user_text="check node2",
        calls=[],
        entries={},
    )
    with (
        patch(
            "nerdush.agent.model_consultation_tool.current_tool_state",
            return_value=state,
        ),
        patch(
            "nerdush.agent.model_consultation_tool.explicit_delegation_level",
            return_value="E2",
        ),
        patch(
            "nerdush.agent.model_consultation_tool.delegation_requires_live_evidence",
            return_value=False,
        ),
        patch(
            "nerdush.agent.model_consultation_tool.delegation_is_mandatory",
            return_value=True,
        ),
    ):
        result = _invoke(
            tools["consult_model"],
            level="E2",
            task="diagnose node2",
            evidence_ids="",
        )

    assert result["delegated_final"] is True
    assert result["answer"] == "the final answer"
    assert result["profile"] == "strong-model"
