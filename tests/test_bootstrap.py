"""Build the real E0 container without connecting to external services."""
from pathlib import Path

import pytest
from nerdush.bootstrap import build_container
from nerdush.config import load_settings


@pytest.fixture
def container(monkeypatch):
    for name in ("ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "all_proxy", "https_proxy", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "123456:test-token")
    return build_container(load_settings(Path(__file__).parents[1] / "config.yml"))

def test_only_current_graph_is_wired(container):
    assert container.agent.topology2 is container.topology2
    assert container.agent.query_service is container.query_service
    assert container.agent.nlp_router is container.nlp_router
    assert [t.name for t in container.agent.model_tools] == ["search_web", "query_infrastructure"]
    assert [t.name for t in container.agent.tools] == [
        "query_topology", "query_monitoring_problems", "query_livestatus",
        "search_web", "query_infrastructure",
    ]
    assert set(container.agent.enabled_collector_sources) <= {"cache", "checkmk", "web_search"}
    assert not hasattr(container, "topology_repository")
    assert not hasattr(container, "network_discovery")
    assert not hasattr(container, "semantic_catalog")

def test_persistence_and_checkpointing_are_shared(container):
    assert container.agent.sessions is container.sessions
    assert container.agent.segment_manager is container.segment_manager
    assert container.agent.checkpointer is not None
    assert not hasattr(container, "understanding_cache")

def test_graph_nodes_are_the_e0_flow(container):
    assert set(container.agent.graph.nodes) == {"__start__", "load_context", "detect_language", "route_request",
        "execute_action", "prepare_prompt", "respond", "present_answer", "persist"}

