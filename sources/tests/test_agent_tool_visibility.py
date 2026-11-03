"""The active executor exposes infrastructure, public search and scoped history."""
from __future__ import annotations

import os
from pathlib import Path

from nerdush.bootstrap import build_container
from nerdush.config import load_settings
from nerdush.tool_cli import describe_tools

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.yml"


def _container():
    os.environ.setdefault("NERDUSH_TELEGRAM_BOT_TOKEN", "123456:test-token")
    return build_container(load_settings(str(CONFIG_PATH)))


def test_model_visible_tools_are_the_configured_query_tools():
    agent = _container().agent
    assert [tool.name for tool in agent.model_tools] == ["search_conversation_segments", "get_conversation_segment", "search_web", "query_infrastructure", "resolve_dns"]


def test_no_hidden_collector_or_delegation_tools_are_wired_to_e0():
    agent = _container().agent
    assert set(agent._tools_by_name) == {
        "query_infrastructure", "search_web", "resolve_dns",
        "search_conversation_segments", "get_conversation_segment",
    }
    assert not hasattr(agent, "topology_repository")
    assert not hasattr(agent, "collector_registry")


def test_cli_reports_the_same_active_tool_surface():
    catalog = describe_tools(_container().agent)
    assert {item["name"] for item in catalog if item["llm_visible"]} == {
        "query_infrastructure", "search_web", "resolve_dns",
        "search_conversation_segments", "get_conversation_segment",
    }
    assert all(not item["llm_visible"] for item in catalog if item["name"] in {
        "query_topology", "query_monitoring_problems", "query_livestatus",
    })


def test_graph_tool_uses_the_shared_request_result_service():
    container = _container()
    assert container.agent.topology2 is container.topology2
    assert container.agent.query_service.repository is container.organizations["evogene"].topology2
    tool = next(tool for tool in container.agent.model_tools if tool.name == "query_infrastructure")
    description = tool.description
    assert "result_ref" in description and "Cypher" in description
    # Paging uses retained presentation; it is not another LLM tool operation.
    assert "operation" not in tool.args_schema.model_json_schema().get("properties", {})
