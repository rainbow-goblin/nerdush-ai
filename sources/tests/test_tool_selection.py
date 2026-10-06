"""Primary-loop recovery, task-only schemas and isolation of request capabilities."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr
from test_agent_service import ScriptedModel  # noqa: PLC0414
from test_agent_service import runtime as runtime

from nerdush.agent.intent import RequestUnderstanding
from nerdush.agent.tool_selection import (
    ToolSelectionMiddleware,
    initial_domains,
    request_tools,
)
from nerdush.agent.web_search_tool import register_web_search_tools
from nerdush.config import TavilySettings, ToolCacheSettings, ToolLoggingSettings


class SelectionModel(ScriptedModel):
    route_type: str = "conversation"
    task: str = "plain"
    structured_answer: bool = False
    _visible: list = PrivateAttr(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        self._visible.append([t.name for t in tools])
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._seen.append(list(messages))
        if "ROUTING ONLY" in messages[0].text:
            reply = AIMessage(content=RequestUnderstanding(request_type=self.route_type, role="creative", confidence=.99).model_dump_json())
        elif self.task == "plain":
            reply = AIMessage(content="Жил-был маленький фонарик.")
        else:
            tool = "search_web" if self.task == "web" else "query_topology"
            done = any(isinstance(m, ToolMessage) and m.name == tool for m in messages)
            if done:
                reply = AIMessage(content='{"content":{"paragraphs":["Готово."]}}' if self.structured_answer else "Готово." if self.task != "web" else "Источник: https://example.org/doc")
            elif tool not in self._visible[-1]:
                reply = AIMessage(content="", tool_calls=[{"id": "enable", "name": "request_tools",
                    "args": {"domains": ["web" if self.task == "web" else "infrastructure"]}}])
            else:
                args = {"query": "documentation"} if self.task == "web" else {"query": "GET hosts\nColumns: name AS host\nOrderBy: name"}
                reply = AIMessage(content="", tool_calls=[{"id": "data", "name": tool, "args": args}])
        return ChatResult(generations=[ChatGeneration(message=reply)])


def use_model(runtime, **options):
    agent, _, _, _ = runtime
    model = SelectionModel(**options)
    agent.models.instance = model
    return agent, model


@pytest.mark.parametrize("classifier", [True, False])
async def test_creative_conversation_has_no_data_schemas_or_json_repair(runtime, classifier):
    agent, model = use_model(runtime)
    agent.context_broker.classifier_enabled = classifier
    answer = await agent.respond("t", "Расскажи сказку")
    assert answer == "Жил-был маленький фонарик."
    assert model._visible == [["request_tools"]]
    assert len(model._seen) == (2 if classifier else 1)


@pytest.mark.parametrize("classifier,route", [(False, "unknown"), (True, "conversation"), (True, "infrastructure_query")])
async def test_disabled_or_wrong_classifier_recovers_in_same_turn(runtime, classifier, route):
    agent, model = use_model(runtime, task="infrastructure", route_type=route)
    agent.context_broker.classifier_enabled = classifier
    answer = await agent.respond("t", "Покажи серверы")
    assert all(name in answer for name in ("alpha", "beta", "gamma"))
    initial = ["query_topology", "query_monitoring_problems", "request_tools"] if route == "infrastructure_query" and classifier else ["request_tools"]
    assert model._visible[0] == initial
    assert model._visible[-1] == ["query_topology", "query_monitoring_problems", "request_tools"]
    assert all("search_web" not in names for names in model._visible)
    assert len(model._seen) == (3 if not classifier else 3 if route == "infrastructure_query" else 4)


@pytest.mark.parametrize("route", ["web_search", "conversation"])
async def test_web_search_opens_tavily_without_inventory_schema(runtime, route):
    agent, model = use_model(runtime, task="web", route_type=route)
    search = SimpleNamespace(settings=TavilySettings(cache_freshness_seconds=0), search=AsyncMock(
        return_value={"results": [{"url": "https://example.org/doc", "title": "Doc", "content": "Evidence"}]}))
    agent.tools.extend(register_web_search_tools(search, tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="json", tool_cache=ToolCacheSettings(enabled=False)))
    answer = await agent.respond("t", "Найди документацию в интернете")
    assert "https://example.org/doc" in answer
    search.search.assert_awaited_once()
    assert all("query_topology" not in names and "query_monitoring_problems" not in names for names in model._visible)
    assert "search_web" in model._visible[-1]


async def test_following_conversation_resets_capabilities(runtime):
    agent, model = use_model(runtime, task="infrastructure", route_type="infrastructure_query")
    await agent.respond("t", "Покажи серверы")
    model.task, model.route_type = "plain", "conversation"
    answer = await agent.respond("t", "Расскажи сказку")
    assert "фонарик" in answer and model._visible[-1] == ["request_tools"]


def test_domains_are_independent_of_persona_and_old_cache_fields():
    assert initial_domains({"request_type": "conversation", "role": "devops"}) == []
    assert initial_domains({"request_type": "infrastructure_query", "role": "creative"}) == ["infrastructure"]
    assert initial_domains({"request_type": "infrastructure_query", "tool_domains": ["web"]}) == ["infrastructure", "web"]


async def test_concurrent_model_requests_keep_separate_tool_sets():
    import asyncio
    from dataclasses import dataclass, replace
    @dataclass
    class Request:
        state: dict
        tools: list
        def override(self, **changes):
            return replace(self, **changes)
    tools = [request_tools, SimpleNamespace(name="query_topology"), SimpleNamespace(name="search_web")]
    middleware = ToolSelectionMiddleware()
    async def handler(request):
        await asyncio.sleep(0)
        return [tool.name for tool in request.tools]
    results = await asyncio.gather(*[middleware.awrap_model_call(Request({"tool_domains": selected}, tools), handler)
                                    for selected in (["web"], ["infrastructure"], [])])
    assert results == [["request_tools", "search_web"], ["request_tools", "query_topology"], ["request_tools"]]


async def test_hidden_data_tool_cannot_bypass_domain_selection():
    middleware = ToolSelectionMiddleware()
    handler = AsyncMock()
    result = await middleware.awrap_tool_call(SimpleNamespace(
        tool_call={"id": "hidden", "name": "search_web"}, state={"tool_domains": []}), handler)
    assert json.loads(result.content)["error"] == "tool_domain_not_enabled"
    handler.assert_not_awaited()


async def test_structured_answer_without_refs_keeps_this_turns_full_selection(runtime):
    agent, _ = use_model(runtime, task="infrastructure", route_type="infrastructure_query", structured_answer=True)
    answer = await agent.respond("t", "Покажи серверы")
    assert all(name in answer for name in ("alpha", "beta", "gamma"))
