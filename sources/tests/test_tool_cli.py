from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from nerdush.telegram.handlers import tool_run_disabled_command
from nerdush.tool_cli import describe_tool, describe_tools, invoke_tool


class _Arguments(BaseModel):
    host: str
    limit: int = 100


class _Tool:
    args_schema = _Arguments

    # Initialize _Tool from the supplied settings and collaborators.
    def __init__(self, name: str, description: str, result: object) -> None:
        self.name = name
        self.description = description
        self.result = result
        self.calls: list[dict] = []

    # Set up the test scenario for ainvoke.
    async def ainvoke(self, arguments: dict) -> object:
        self.calls.append(arguments)
        return self.result


# Set up the test scenario for agent.
def _agent() -> tuple[SimpleNamespace, _Tool]:
    visible = _Tool(
        "query_infrastructure",
        "Query retained infrastructure data exactly as supplied to the LLM.",
        '{"hosts":{"up":93}}',
    )
    internal = _Tool(
        "get_monitoring_summary",
        "Get live Check_MK host and service state totals.",
        '{"hosts":{"up":93}}',
    )
    denied = _Tool("consult_model", "Delegate analysis to a configured model.", "{}")
    return (
        SimpleNamespace(
            tools=[visible, denied],
            _tools_by_name={
                visible.name: visible,
                internal.name: internal,
                denied.name: denied,
            },
        ),
        visible,
    )


# Regression case: cli describes runtime tools and llm visibility.
def test_cli_describes_runtime_tools_and_llm_visibility() -> None:
    agent, _ = _agent()

    catalog = {item["name"]: item for item in describe_tools(agent)}

    assert catalog["query_infrastructure"]["llm_visible"] is True
    assert catalog["query_infrastructure"]["visibility"] == "llm"
    assert catalog["get_monitoring_summary"]["llm_visible"] is False
    assert catalog["get_monitoring_summary"]["visibility"] == "internal"
    assert catalog["query_infrastructure"]["description"] == (
        "Query retained infrastructure data exactly as supplied to the LLM."
    )
    assert catalog["query_infrastructure"]["arguments_schema"]["properties"]["host"][
        "type"
    ] == "string"


# Regression case: cli invokes named tool with json object arguments.
def test_cli_invokes_named_tool_with_json_object_arguments() -> None:
    agent, tool = _agent()

    result = asyncio.run(invoke_tool(agent, "query_infrastructure", {"host": "node3"}))

    assert result == {"hosts": {"up": 93}}
    assert tool.calls == [{"host": "node3"}]
    assert describe_tool(agent, "query_infrastructure")["name"] == "query_infrastructure"


# Regression case: cli rejects model consultation and unknown tool.
def test_cli_rejects_model_consultation_and_unknown_tool() -> None:
    agent, _ = _agent()

    with pytest.raises(PermissionError, match="consult_model"):
        asyncio.run(invoke_tool(agent, "consult_model", {}))
    with pytest.raises(ValueError, match="unknown tool"):
        asyncio.run(invoke_tool(agent, "not_a_tool", {}))


# Regression case: telegram rejects direct tool execution command.
def test_telegram_rejects_direct_tool_execution_command() -> None:
    reply_text = AsyncMock()
    update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply_text))

    asyncio.run(tool_run_disabled_command(update, SimpleNamespace()))

    assert "Direct tool execution from Telegram is disabled" in reply_text.await_args.args[0]
