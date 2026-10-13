"""Operator CLI uses the current topology tool registry and request schema."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_agent_service import runtime as runtime  # noqa: F401 - shared runtime fixture

from nerdush.telegram.handlers import tool_run_disabled_command
from nerdush.config import TelegramSettings
from nerdush.tool_cli import describe_tool, describe_tools, invoke_tool


def test_cli_describes_runtime_tools_and_llm_visibility(runtime) -> None:
    """Expose the real model-visible tools and their complete argument schemas."""
    agent, _, _, _ = runtime
    catalog = {item["name"]: item for item in describe_tools(agent)}

    assert set(catalog) == {"query_topology", "query_monitoring_problems", "query_infrastructure"}
    assert catalog["query_infrastructure"]["llm_visible"]
    assert not catalog["query_topology"]["llm_visible"]
    assert catalog["query_infrastructure"]["description"] == agent.model_tools[0].description
    assert "query" in catalog["query_infrastructure"]["arguments_schema"]["properties"]
    assert all(item["cli_runnable"] for item in catalog.values())


async def test_cli_invokes_named_tool_with_json_object_arguments(runtime) -> None:
    """Run a real static selection locally without a model or source refresh."""
    agent, model, _, _ = runtime
    result = await invoke_tool(agent, "query_infrastructure", {
        "query": "MATCH (h:Host) RETURN h.name AS name ORDER BY name"
    })

    assert result["rows"] == [{"name": "alpha"}]
    assert result["preview"]["total_rows"] == 3
    assert result["result_ref"]
    assert not result["preview"]["complete"]
    assert not model._seen
    assert describe_tool(agent, "query_topology")["name"] == "query_topology"


async def test_cli_rejects_model_consultation_and_unknown_tool(runtime) -> None:
    """Preserve the operator boundary implemented by the generic CLI adapter."""
    agent, _, _, _ = runtime
    with pytest.raises(PermissionError, match="consult_model"):
        await invoke_tool(agent, "consult_model", {})
    with pytest.raises(ValueError, match="unknown tool"):
        await invoke_tool(agent, "not_a_tool", {})


async def test_telegram_rejects_direct_tool_execution_command() -> None:
    """Keep direct operator execution outside the Telegram interface."""
    reply_text = AsyncMock()
    update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply_text))

    container = SimpleNamespace(settings=SimpleNamespace(telegram=TelegramSettings()))
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"container": container}))
    await tool_run_disabled_command(update, context)

    assert "Direct tool execution from Telegram is disabled" in reply_text.await_args.args[0]
