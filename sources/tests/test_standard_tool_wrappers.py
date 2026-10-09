"""Model tools use declared argument structures and the shared execution boundary."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from nerdush.agent import infrastructure_tool, web_tool
from nerdush.config import ToolCacheSettings, ToolLoggingSettings
from nerdush.infrastructure_query.declaration import load_declaration
from nerdush.standards import load_standard

ROOT = Path(__file__).parents[1]


def _interface():
    """Select explicit operator defaults that differ from provider defaults."""
    defaults = {
        "answer": {
            "presentation": {"kind": "auto", "purpose": "overview", "delivery": "page",
                             "language": "", "include_rows": True, "show_references": False,
                             "preserve_columns": False},
            "block": {"kind": "text", "language": ""},
        },
        "request": {"freshness": "auto"},
        "web_search": {"default_max_results": 7, "default_search_depth": "advanced",
                       "default_topic": "finance", "default_include_answer": True},
    }
    standard = load_standard(ROOT / "YAML/standards/interface.yml", defaults)
    declaration = load_declaration(ROOT / "YAML/prompts/e0_contract.yml", standard=standard)
    return standard, declaration


def test_tool_arguments_share_the_declared_types_and_configured_defaults():
    standard, declaration = _interface()
    schema = standard.tool_arguments("search_web", declaration).model_json_schema()
    assert schema["required"] == ["query"]
    assert schema["properties"]["topic"]["default"] == "finance"
    assert schema["properties"]["include_answer"]["default"] is True
    assert schema["properties"]["query"]["description"] == declaration.tools["search_web"].arguments["query"].description
    assert standard.resolve_call("search_web", {"query": "advisory", "topic": None})["topic"] == "finance"
    assert set(schema["properties"]) == set(standard.models["WebSearchCall"].model_fields)


@pytest.mark.asyncio
async def test_web_calls_apply_config_defaults_before_cache_and_provider(monkeypatch):
    standard, declaration = _interface()
    calls, execution = [], []

    async def search(**kwargs):
        """Record provider arguments without accessing the public network."""
        calls.append(kwargs)
        return {"results": []}

    async def execute(name, arguments, operation, *args, **kwargs):
        """Observe the existing shared boundary rather than duplicating its logic."""
        execution.append((name, arguments, kwargs))
        return json.dumps(await operation())

    monkeypatch.setattr(web_tool, "execute_tool", execute)
    service = SimpleNamespace(search=search, settings=SimpleNamespace(max_results_limit=9, cache_freshness_seconds=300))
    tool = web_tool.register_web_tools(
        service, tool_logging=ToolLoggingSettings(enabled=False), tool_result_encoding="json",
        tool_cache=ToolCacheSettings(enabled=True), standard=standard, declaration=declaration)[0]
    await tool.ainvoke({"query": "advisory"})
    await tool.ainvoke({"query": "advisory", "max_results": 20, "topic": None, "include_answer": None})
    assert calls[0] == {"query": "advisory", "max_results": 7, "search_depth": "advanced",
                        "topic": "finance", "include_answer": True}
    assert calls[1] == {**calls[0], "max_results": 9}
    assert execution[0][1] == calls[0]
    assert execution[1][1] == calls[1]
    assert execution[0][2]["cache_enabled"] is True


@pytest.mark.asyncio
async def test_infrastructure_wrapper_preserves_query_scope_and_common_boundary(monkeypatch):
    standard, declaration = _interface()
    seen = []

    async def query(text, *, parameters, freshness, scope):
        """Record a Cypher request, its defaults and runtime isolation scope."""
        seen.append((text, parameters, freshness, scope))
        return {"result_ref": "retained:1"}

    async def execute(name, arguments, operation, *args, **kwargs):
        """Assert that infrastructure acquisition stays in the shared boundary."""
        assert name == "query_infrastructure"
        assert kwargs.get("cache_enabled", True) is True
        assert kwargs["cache_policy"] is None
        assert kwargs["cache_return_reference"] is False
        return json.dumps(await operation())

    monkeypatch.setattr(infrastructure_tool, "execute_tool", execute)
    monkeypatch.setattr(infrastructure_tool, "graph_scope", lambda: "request:7")
    tool = infrastructure_tool.register_infrastructure_tool(
        SimpleNamespace(query=query), tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="json", standard=standard, declaration=declaration)
    query_text = "MATCH (h:Host) RETURN h.name AS host ORDER BY host"
    result = json.loads(await tool.ainvoke({"query": query_text}))
    assert result["result_ref"] == "retained:1"
    assert seen == [(query_text, {}, "auto", "request:7")]


def test_tool_descriptions_must_match_structural_argument_fields(tmp_path):
    standard, _ = _interface()
    document = yaml.safe_load((ROOT / "YAML/prompts/e0_contract.yml").read_text())
    document["tools"]["search_web"]["arguments"].pop("topic")
    path = tmp_path / "missing.yml"
    path.write_text(yaml.safe_dump(document))
    with pytest.raises(ValueError, match="descriptions must match standard arguments"):
        load_declaration(path, standard=standard)



@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', [True, False])
async def test_web_tool_honors_configured_override_outside_agent(enabled):
    from unittest.mock import AsyncMock

    from nerdush.tool_runtime import tool_request_scope

    standard, declaration = _interface()
    policy = ToolCacheSettings.model_validate({
        'tools': {'search_web': {'enabled': enabled, 'ttl_seconds': 1}},
    })
    service = SimpleNamespace(
        search=AsyncMock(return_value={'results': []}),
        settings=SimpleNamespace(max_results_limit=9, cache_freshness_seconds=300),
    )
    tool = web_tool.register_web_tools(
        service, tool_logging=ToolLoggingSettings(enabled=False), tool_result_encoding='json',
        tool_cache=policy, standard=standard, declaration=declaration,
    )[0]
    with tool_request_scope('configured-search', max_identical_model_tool_calls=3) as state:
        await tool.ainvoke({'query': 'advisory'})
        original = next(iter(state.entries.values()))
        await tool.ainvoke({'query': 'advisory'})
        assert service.search.await_count == (1 if enabled else 2)
        assert state.calls[-1].cache_hit is enabled
        original.fetched_monotonic -= 2
        await tool.ainvoke({'query': 'advisory'})
        assert service.search.await_count == (2 if enabled else 3)
        assert not state.calls[-1].cache_hit
