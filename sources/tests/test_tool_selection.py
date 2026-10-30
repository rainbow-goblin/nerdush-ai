"""Direct tool choice inside the primary call, without a classifier or selector call."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr
from test_agent_service import ScriptedModel
from test_agent_service import runtime as runtime  # noqa: PLC0414 - pytest fixture export

from nerdush.agent.web_tool import register_web_tools
from nerdush.config import TavilySettings, ToolCacheSettings, ToolLoggingSettings


class SelectionModel(ScriptedModel):
    task: str = "plain"
    structured_answer: bool = False
    _visible: list = PrivateAttr(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        self._visible.append([t.name for t in tools])
        return super().bind_tools(tools, **kwargs)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._seen.append(list(messages))
        if self.task == "plain":
            reply = self._final_message({"content": {"paragraphs": ["Жил-был маленький фонарик."]}})
        else:
            tool = "search_web" if self.task == "web" else "query_infrastructure"
            done = any(isinstance(m, ToolMessage) and m.name == tool for m in messages)
            if done:
                content = next(m.content for m in reversed(messages) if isinstance(m, ToolMessage) and m.name == tool)
                payload = json.loads(content) if self.task != "web" else {}
                draft = {"content": {"paragraphs": [str(content) if self.task == "web" else "Готово."]}}
                if self.task != "web":
                    draft["presentation"] = {"kind": "table", "result_refs": [payload["result_ref"]]}
                reply = self._final_message(draft)
            else:
                args = {"query": "documentation"} if self.task == "web" else {"query": "MATCH (h:Host) RETURN h.name AS host ORDER BY host"}
                reply = AIMessage(content="", tool_calls=[{"id": "data", "name": tool, "args": args}])
        return ChatResult(generations=[ChatGeneration(message=reply)])


def use_model(runtime, **options):
    agent, _, _, _ = runtime
    model = SelectionModel(**options)
    agent.models.instance = model
    return agent, model


async def test_conversation_answers_in_one_call_without_invoking_tools(runtime):
    agent, model = use_model(runtime)
    answer = await agent.respond("t", "Расскажи сказку")
    assert answer == "Жил-был маленький фонарик."
    assert model._visible == [["query_infrastructure", agent.standard.answer_transport_model.__name__]]
    assert len(model._seen) == 1
    assert "Role and evidence" in model._seen[0][0].text
    assert not any(isinstance(m, ToolMessage) for m in model._seen[0])


async def test_infrastructure_tool_is_available_on_first_model_call(runtime):
    agent, model = use_model(runtime, task="infrastructure", structured_answer=True)
    answer = await agent.respond("t", "Покажи серверы")
    assert all(name in answer for name in ("alpha", "beta", "gamma"))
    assert model._visible[0] == ["query_infrastructure", agent.standard.answer_transport_model.__name__]
    assert len(model._seen) == 2  # Tool plan, then evidence-based answer.


async def test_web_tool_is_available_without_capability_or_classifier_call(runtime):
    agent, model = use_model(runtime, task="web")
    search = SimpleNamespace(settings=TavilySettings(cache_freshness_seconds=0), search=AsyncMock(
        return_value={"results": [{"url": "https://example.org/doc", "title": "Doc", "content": "Evidence"}]}))
    tools = register_web_tools(search, tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="json", tool_cache=ToolCacheSettings(enabled=False),
        standard=agent.standard, declaration=agent.settings.e0_declaration)
    agent.enabled_collector_sources = frozenset({*agent.enabled_collector_sources, "web_search"})
    agent.tools.extend(tools)
    agent.model_tools.extend(tools)
    agent._tools_by_name.update({tool.name: tool for tool in tools})
    answer = await agent.respond("t", "Найди документацию в интернете")
    assert "https://example.org/doc" in answer
    search.search.assert_awaited_once()
    assert "search_web" in model._visible[0]
    assert len(model._seen) == 2


async def test_following_conversation_does_not_reuse_tool_results(runtime):
    agent, model = use_model(runtime, task="infrastructure")
    await agent.respond("t", "Покажи серверы")
    model.task = "plain"
    answer = await agent.respond("t", "Расскажи сказку")
    assert "фонарик" in answer
    assert not any(isinstance(m, ToolMessage) for m in model._seen[-1])
    assert len(model._seen) == 3


async def test_explicit_result_refs_preserve_complete_selection(runtime):
    agent, _ = use_model(runtime, task="infrastructure", structured_answer=True)
    answer = await agent.respond("t", "Покажи серверы")
    assert all(name in answer for name in ("alpha", "beta", "gamma"))
