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
    assert [t.name for t in container.agent.model_tools] == ["search_conversation_segments", "get_conversation_segment", "search_web", "query_infrastructure", "resolve_dns"]
    assert [t.name for t in container.agent.tools] == ["search_conversation_segments", "get_conversation_segment", "search_web", "query_infrastructure", "resolve_dns"]
    assert container.topology2.dns_resolver is container.organizations["evogene"].dns_resolution
    assert container.agent.standard is container.settings.agent.interface_standard
    assert container.agent.infrastructure_service.standard is container.agent.standard
    assert set(container.agent.enabled_collector_sources) <= (
        set(container.agent.infrastructure_service.adapters) | {"web_search"}
    )
    assert not hasattr(container, "topology_repository")
    assert container.topology2.network_discovery is container.organizations["evogene"].network_discovery
    assert container.network_discovery.redis is container.redis.runtime
    assert not hasattr(container, "semantic_catalog")

def test_persistence_and_checkpointing_are_shared(container):
    assert container.agent.sessions is container.sessions
    assert container.agent.segment_manager is container.segment_manager
    assert container.agent.checkpointer is not None
    assert not hasattr(container, "understanding_cache")

def test_graph_nodes_are_the_e0_flow(container):
    assert set(container.agent.graph.nodes) == {"__start__", "load_context", "detect_language", "route_request",
        "execute_action", "prepare_prompt", "respond", "present_answer", "persist"}



@pytest.mark.parametrize("web_enabled", [False, True])
@pytest.mark.parametrize("dns_enabled", [False, True])
async def test_bootstrap_tool_boundary_follows_web_configuration(monkeypatch, web_enabled, dns_enabled):
    """Construct the actual app and prevent accidental legacy-tool registration."""
    for name in ("ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "all_proxy", "https_proxy", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "123456:test-token")
    settings = load_settings(Path(__file__).parents[1] / "config.yml")
    settings.web_search.enabled = web_enabled
    settings.dns_resolution.enabled = dns_enabled
    built = build_container(settings)
    try:
        expected = {"query_infrastructure", "search_web"} if web_enabled else {"query_infrastructure"}
        expected |= {"search_conversation_segments", "get_conversation_segment"}
        if dns_enabled:
            expected.add("resolve_dns")
        assert {tool.name for tool in built.agent.tools} == expected
        assert {tool.name for tool in built.agent.model_tools} == expected
        assert built.agent.infrastructure_service.graph is built.organizations["evogene"].query_service
        assert built.agent.infrastructure_service.repository is built.organizations["evogene"].topology2
        assert built.agent.settings.action_catalog is settings.agent.action_catalog
    finally:
        await built.redis.close()


def test_memory_has_one_owner_for_each_role(container):
    assert not hasattr(container, "l2_profiles")
    assert container.conversation_segments.canonical is container.sessions.redis
    assert container.session_passports.canonical is container.sessions.redis
    assert container.segment_manager.store is container.conversation_segments
    assert container.segment_manager.session_passport_store is container.session_passports
