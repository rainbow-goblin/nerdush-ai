"""E0 end-to-end contracts, including real LangChain model/tool middleware."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from nerdush.agent.intent import RequestUnderstanding
from nerdush.agent.presentation import (
    AnswerContent,
    AnswerDraft,
    Presentation,
)
from nerdush.agent.service import AgentService
from nerdush.agent.topology2_tool import register_topology2_tools
from nerdush.config import AgentSettings, ToolLoggingSettings, Topology2QuerySettings
from nerdush.models import ResolvedChatCandidate
from nerdush.prompts import compose_prompt_files
from nerdush.tool_runtime import remember_entry, tool_request_scope
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.livestatus import build_reader
from nerdush.topology2.model import Snapshot
from nerdush.topology2.query import GraphQueryService, QueryError
from nerdush.topology2.records import Hardware, Host, Memory
from nerdush.topology2.repository import ResidentGraph, Topology2Repository
from pydantic import PrivateAttr


class ScriptedModel(BaseChatModel):
    classifier_role: str = "auto"
    query: bool = False
    malformed: bool = False
    plain_reply: str | list[dict] = ""
    flat_arguments: bool = False
    preview_size: int | None = None
    query_plan: dict | None = None
    answer_presentation: dict | None = None
    _seen: list = PrivateAttr(default_factory=list)

    @property
    def _llm_type(self):
        return "scripted-e0"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._seen.append(list(messages))
        if "ROUTING ONLY" in messages[0].text:
            message = AIMessage(content=json.dumps({"request_type": "conversation", "objective": "hello", "role": self.classifier_role, "confidence": .99}))
        elif self.query and not any(isinstance(m, ToolMessage) for m in messages):
            plan = dict(self.query_plan) if self.query_plan is not None else {
                "sql": "SELECT name AS host, hardware.memory.usable_bytes AS ram FROM hosts ORDER BY name"}
            if self.preview_size is not None:
                plan["page_size"] = self.preview_size
            arguments = plan if self.flat_arguments else {"request": plan}
            message = AIMessage(content="", tool_calls=[{"name": "query_topology2", "id": "q1", "args": arguments}])
        elif self.plain_reply:
            message = AIMessage(content=self.plain_reply)
        elif self.malformed:
            message = AIMessage(content="<b>not the requested contract</b>")
        elif self.query:
            payload = json.loads(next(m.content for m in reversed(messages) if isinstance(m, ToolMessage)))
            message = AIMessage(content=AnswerDraft(content=AnswerContent(paragraphs=["SQL values." ]),
                presentation=Presentation(**{"kind": "table", "result_refs": [payload["result_ref"]],
                    **(self.answer_presentation or {})})).model_dump_json())
        else:
            message = AIMessage(content=AnswerDraft(content=AnswerContent(paragraphs=["Привет."])).model_dump_json())
        return ChatResult(generations=[ChatGeneration(message=message)])


class Models:
    def __init__(self, model):
        self.instance = model
        root = Path(__file__).parents[1]
        self.defaults = SimpleNamespace(
            system_prompt=compose_prompt_files(["prompts/base.yml", "prompts/e0.yml", "prompts/answer.yml"], relative_to=root),
            routing_prompt=compose_prompt_files(["prompts/base.yml", "prompts/understand.yml"], relative_to=root),
            options={}, temperature=None,
            level_routing_enabled=False, execution_levels={},
        )
    def resolve_chat_candidates(self, *args, **kwargs):
        return [ResolvedChatCandidate("main", "openai")]
    def model(self, name):
        return SimpleNamespace(model="scripted-model", context_length=196608, max_output_tokens=2400, options={})
    def connection(self, name):
        return SimpleNamespace(driver="openai")
    def chat(self, *args, **kwargs):
        return self.instance


@pytest.fixture
def runtime():
    repository = Topology2Repository(build_reader("/unused", default_catalogue(), timeout_seconds=2))
    hosts = {f"asset:sha256:{i:064x}": Host(asset=f"asset:sha256:{i:064x}", name=name,
        identity_anchor="serial", platform="linux", machine_type="physical", criticality="normal",
        hardware=Hardware(memory=Memory(usable_bytes=size))) for i, (name, size) in enumerate(
            [("alpha", 512), ("beta", 256), ("gamma", 0)])}
    repository._resident = ResidentGraph(Snapshot(hosts=hosts), "g1", "static-time")
    service = GraphQueryService(repository, Topology2QuerySettings(page_size=1))
    tools = register_topology2_tools(repository, limits=service.limits, service=service,
        tool_logging=ToolLoggingSettings(enabled=False), tool_result_encoding="json")
    sessions = SimpleNamespace(load=AsyncMock(return_value=[]), load_context=AsyncMock(return_value={}),
        metadata=AsyncMock(return_value={}), append_turn=AsyncMock(), save_context=AsyncMock(), clear=AsyncMock())
    settings = AgentSettings(conversation_segments={"context_length": 196608, "model_call_context_cap": 196608},
        context_broker={"classifier_models": []}, resilience={"retries": {"enabled": False}})
    model = ScriptedModel()
    agent = AgentService(settings=settings, models=Models(model), sessions=sessions, tools=tools,
        topology2=repository, query_service=service)
    return agent, model, sessions, service


async def test_e0_real_loop_renders_all_rows_after_first_page(runtime):
    agent, model, sessions, service = runtime
    model.query = True
    answer = await agent.respond("telegram:1:2:session", "RAM inventory", request_id="turn")
    assert "alpha" in answer and "beta" in answer and "gamma" in answer
    assert "512" in answer and "256" in answer and "0" in answer
    sessions.append_turn.assert_awaited_once()
    assert sessions.append_turn.await_args.args[2] == answer
    assert not service.results and not service.cursors and not service.active_scopes
    assert len(model._seen) == 3  # route, graph tool selection, semantic answer
    assert [tool.name for tool in agent.tools] == ["query_topology2", "query_monitoring_problems"]
    assert not hasattr(agent, "topology_repository")
    assert not hasattr(agent, "collector_registry")


async def test_e0_production_call_shape_finishes_without_repair_or_pagination(runtime, caplog):
    """Replay both production mistakes through the actual LangGraph agent loop."""
    agent, model, _, service = runtime
    model.query, model.flat_arguments, model.preview_size = True, True, 100
    with caplog.at_level("INFO", logger="nerdush.orchestration"):
        answer = await agent.respond("telegram:1:2:normalized", "RAM inventory", request_id="normalized-loop")
    assert all(host in answer for host in ("alpha", "beta", "gamma"))
    assert len(model._seen) == 3  # classifier, one plan, final declaration
    baseline = json.loads(next(record.message.removeprefix("ORCHESTRATION_BASELINE ")
                               for record in caplog.records if record.message.startswith("ORCHESTRATION_BASELINE ")))
    assert baseline["tools"]["total_calls"] == 1
    assert not service.results and not service.active_scopes


@pytest.mark.parametrize("purpose", ["overview", "diagnosis"])
async def test_e0_network_summary_sees_failure_beyond_preview_in_one_plan(runtime, caplog, purpose):
    from nerdush.topology2.records import Interface, NetworkSection

    agent, model, _, service = runtime
    host = next(iter(agent.topology2.snapshot.hosts.values()))
    host.network = NetworkSection(interfaces={
        f"eth{i}": Interface(name=f"eth{i}", oper_status=["up", "unknown", None, "down"][i])
        for i in range(4)})
    model.query = True
    model.query_plan = {
        "sql": "SELECT h.name AS host,i.name AS port,i.oper_status FROM interface i JOIN hosts h ON h.ref=i.host_ref ORDER BY port",
        "summaries": {
            "coverage": {"sql": "SELECT count(*) AS inputs,count(oper_status) AS reported,count(*) FILTER(WHERE oper_status IS NOT NULL AND oper_status<>'unknown') AS known,count(*) FILTER(WHERE oper_status IS NULL OR oper_status='unknown') AS unknown FROM interface"},
            "exceptions": {"sql": "SELECT h.name AS host,i.name AS failed_port,i.oper_status FROM interface i JOIN hosts h ON h.ref=i.host_ref WHERE i.oper_status='down'"},
        },
    }
    model.answer_presentation = {
        "purpose": purpose, "include_rows": False,
        "summary_columns": {
            "coverage": [{"key": "inputs", "label": "inputs"}, {"key": "unknown", "label": "unknown"}],
            "exceptions": [{"key": "failed_port", "label": "port"}, {"key": "oper_status", "label": "state"}],
        },
    }
    with caplog.at_level("INFO", logger="nerdush.orchestration"):
        answer = await agent.respond("telegram:1:2:network", "Обзор интерфейсов и ошибок", request_id="network-loop")
    payload = json.loads(next(m.content for m in model._seen[-1] if isinstance(m, ToolMessage)))
    assert payload["row_count"] == 4 and len(payload["rows"]) == 1
    assert payload["rows"][0]["port"] == "eth0"
    assert payload["summaries"]["coverage"] == [{"inputs": 4, "reported": 3, "known": 2, "unknown": 2}]
    assert "eth3" in answer and "down" in answer and "unknown" in answer
    assert "eth0" not in answer and "eth1" not in answer
    assert len(model._seen) == 3  # classifier, one SQL plan, final declaration
    baseline = json.loads(next(record.message.removeprefix("ORCHESTRATION_BASELINE ")
                               for record in caplog.records if record.message.startswith("ORCHESTRATION_BASELINE ")))
    assert baseline["tools"]["total_calls"] == 1
    assert baseline["final"]["purpose"] == purpose
    assert baseline["final"]["include_rows"] is False
    assert not service.results and not service.cursors and not service.active_scopes


async def test_conversation_persists_only_rendered_final_text(runtime):
    agent, model, sessions, service = runtime
    answer = await agent.respond("telegram:1:2:session", "привет")
    assert answer == "Привет."
    assert len(model._seen) == 2
    assert all(not isinstance(m, ToolMessage) for call in model._seen for m in call)
    assert not service.results


async def test_semantic_cache_hit_skips_llm_router(runtime):
    agent, model, _, _ = runtime
    hit = SimpleNamespace(understanding=RequestUnderstanding(request_type="conversation", confidence=.99),
        cache_id="id", similarity=.99)
    agent.understanding_cache = SimpleNamespace(lookup=AsyncMock(return_value=SimpleNamespace(hit=hit)), store=AsyncMock())
    assert await agent.respond("telegram:1:2:s", "hello") == "Привет."
    assert len(model._seen) == 1
    agent.understanding_cache.store.assert_not_awaited()


async def test_disabled_classifier_goes_directly_to_main_model(runtime):
    agent, model, _, _ = runtime
    cache = AsyncMock()
    agent.understanding_cache = cache
    agent.context_broker = agent.context_broker.model_copy(
        update={
            "classifier_enabled": False,
            "semantic_cache": agent.context_broker.semantic_cache.model_copy(
                update={"enabled": False}
            ),
        }
    )
    assert await agent.respond("telegram:1:2:s", "hello") == "Привет."
    assert len(model._seen) == 1
    cache.lookup.assert_not_awaited()
    cache.store.assert_not_awaited()


async def test_deterministic_nlp_action_uses_graph_and_renderer_without_llm(runtime):
    agent, model, _, _ = runtime
    agent.nlp_router = SimpleNamespace(detect_language=lambda text: ("ru", 1),
        route=AsyncMock(return_value=SimpleNamespace(as_dict=lambda: {
            "decision_status": "selected", "destination": "execute_action", "route_plan": [
                {"action_id": "host_logs_today", "slots": {"host": "alpha"}}]})))
    answer = await agent.respond("telegram:1:2:s", "логи alpha")
    assert "отсутствуют в topology2" in answer
    assert not model._seen


@pytest.mark.parametrize("role", ["auto", "conversation"])
async def test_invalid_model_contract_does_not_escape_as_markup(runtime, role):
    agent, model, sessions, _ = runtime
    model.malformed = True
    model.classifier_role = role
    answer = await agent.respond("telegram:1:2:s", "hello")
    assert "not the requested contract" not in answer and "<b>" not in answer
    assert len(model._seen) == 3  # route plus bounded answer repair
    sessions.append_turn.assert_awaited_once()


async def test_result_scope_ttl_and_cleanup(runtime, monkeypatch):
    _, _, _, service = runtime
    query = {"sql": "SELECT name AS host FROM hosts ORDER BY name"}
    service.begin_scope("owner")
    result = await service.query(query, scope="owner")
    with pytest.raises(QueryError):
        service.result(result["result_ref"], scope="other")
    monkeypatch.setattr("nerdush.topology2.query.time.monotonic", lambda: 10**15)
    assert len(service.result(result["result_ref"], scope="owner")["rows"]) == 3
    continuation = await service.query({"operation": "continue", "cursor": result["next_cursor"]}, scope="owner")
    assert continuation["rows"] == [{"host": "beta"}]
    service.release("owner")
    with pytest.raises(QueryError):
        service.result(result["result_ref"], scope="owner")


@pytest.mark.parametrize("operation", ["schema", "continue", "read_result"])
async def test_model_cannot_start_preparatory_evidence_cascades(runtime, operation):
    agent, _, _, service = runtime
    with tool_request_scope("parts", evidence_part_tokens=128):
        graph = remember_entry(name="query_topology2", arguments={"request": {}},
            payload="retained evidence", payload_chars=17, baseline_chars=17,
            encoding="json", visible_to_model=True)
        result = json.loads(await agent.tools[0].ainvoke({
            "request": {"operation": operation, "evidence_refs": graph.evidence_ref}}))
        assert result["error"] == "invalid_tool_arguments"
        assert graph.payload == "retained evidence"
        assert not service.results


async def test_graph_refs_are_never_checkpointed_as_live_evidence(runtime):
    agent, model, sessions, _ = runtime
    model.query = True
    from langgraph.checkpoint.memory import InMemorySaver
    # Compile exactly the production graph with a local durable checkpoint.
    agent.graph.checkpointer = InMemorySaver()
    await agent.respond("telegram:1:2:s", "RAM inventory")
    state = await agent.graph.aget_state({"configurable": {"thread_id": "telegram:1:2:s"}})
    assert [type(m) for m in state.values["messages"]] == [HumanMessage, AIMessage]
    assert "draft" not in state.values and "prepared_messages" not in state.values


async def test_concurrent_turns_never_evict_each_others_active_selections(runtime):
    _, _, _, service = runtime
    service.limits = service.limits.model_copy(update={"max_retained_results": 1})
    service.begin_scope("a")
    service.begin_scope("b")
    query = {"sql": "SELECT name AS host FROM hosts ORDER BY name"}
    a = await service.query(query, scope="a")
    b = await service.query(query, scope="b")
    assert len(service.result(a["result_ref"], scope="a")["rows"]) == 3
    assert len(service.result(b["result_ref"], scope="b")["rows"]) == 3
    blocked = await service.query(query, scope="a")
    assert blocked["error"].startswith("result_retention_limit")
    assert (await service.query({"operation": "continue", "cursor": a["next_cursor"]}, scope="a"))["rows"] == [{"host": "beta"}]
    service.release("a")
    assert len(service.results) == 1


async def test_parallel_queries_reserve_retention_before_collection(runtime):
    import asyncio
    _, _, _, service = runtime
    service.limits = service.limits.model_copy(update={"max_retained_results": 1})
    service.begin_scope("parallel")
    query = {"sql": "SELECT name AS host FROM hosts ORDER BY name"}
    results = await asyncio.gather(service.query(query, scope="parallel"), service.query(query, scope="parallel"))
    assert sum("result_ref" in result for result in results) == 1
    assert any(result.get("error", "").startswith("result_retention_limit") for result in results)
    assert len(service.results) == 1 and not service.pending_results


async def test_routing_prefix_is_stable_and_excludes_execution_contract(runtime):
    agent, model, _, _ = runtime
    await agent.respond("telegram:1:2:prefix", "Привет")
    await agent.respond("telegram:1:2:prefix", "Hello again")
    routing = [call[0].text for call in model._seen if "ROUTING ONLY" in call[0].text]
    execution = [call[0].text for call in model._seen if "ROUTING ONLY" not in call[0].text]
    assert len(routing) == 2 and routing[0] == routing[1]
    assert len(execution) == 2 and execution[0] == execution[1]
    assert routing[0] != execution[0]
    assert "# Nerdush answer contract" not in routing[0]
    assert "# Nerdush E0" not in routing[0]
    assert "# RequestUnderstanding contract" in routing[0]
    assert "# Nerdush answer contract" in execution[0]
    assert all(text.startswith("# Nerdush AI — identity and behaviour") for text in [*routing, *execution])


async def test_transition_cleans_old_tool_payloads_from_checkpoint(runtime):
    agent, _, _, _ = runtime
    original = [SystemMessage(content="old inventory"), HumanMessage(content="old question"),
        AIMessage(content="", tool_calls=[{"name": "old_tool", "args": {}, "id": "old"}]),
        ToolMessage(content="old raw evidence", tool_call_id="old"), AIMessage(content="old answer")]
    update = await agent._load_context({"messages": original, "thread_id": "t", "user_text": "new question"})
    assert [type(message) for message in update["messages"][1:]] == [HumanMessage, AIMessage]
    assert all("old raw evidence" not in str(message.content) for message in update["messages"])


async def test_meta_question_retains_previous_process_provenance(runtime):
    agent, _, sessions, _ = runtime
    manifest = {"total_calls": 2, "tool_counts": {"query_topology2": 2}}
    sessions.load_context.return_value = {"last_execution_manifest": manifest}
    agent.nlp_router = SimpleNamespace(detect_language=lambda text: ("ru", 1),
        route=AsyncMock(return_value=SimpleNamespace(as_dict=lambda: {
            "decision_status": "selected", "destination": "execution_provenance", "route_plan": []})))
    await agent.respond("t", "Какие инструменты ты использовал?")
    assert sessions.save_context.await_args.args[1]["last_execution_manifest"] == manifest


async def test_plain_conversation_normalizes_without_model_repair(runtime, caplog):
    """Replay the production introduction using OpenAI text content blocks."""
    agent, model, sessions, service = runtime
    model.classifier_role = "conversation"
    expected = "I’m Nerdush AI, version 1.0.58, running on scripted-model."
    model.plain_reply = [{"type": "text", "text": expected}]
    with caplog.at_level("WARNING", logger="nerdush.agent.e0_core"):
        answer = await agent.respond("telegram:1:2:intro", "Who are you?")
    assert answer == expected
    assert len(model._seen) == 2  # classifier and one answer
    assert "E0_OUTPUT_REPAIR" not in caplog.text
    assert sessions.append_turn.await_args.args[2] == expected
    assert not service.results


async def test_conversation_does_not_accept_broken_json_as_plain_text(runtime):
    agent, model, _, _ = runtime
    model.classifier_role = "conversation"
    model.plain_reply = '{"content":'
    answer = await agent.respond("telegram:1:2:broken", "Who are you?")
    assert model.plain_reply not in answer
    assert len(model._seen) == 3


async def test_plain_infrastructure_answer_still_requires_evidence_contract(runtime):
    agent, model, _, _ = runtime
    model.plain_reply = "Every server is healthy."
    answer = await agent.respond("telegram:1:2:infra", "Server status")
    assert model.plain_reply not in answer
    assert len(model._seen) == 3


async def test_conversation_still_validates_declared_result_references(runtime):
    agent, model, _, _ = runtime
    model.classifier_role = "conversation"
    model.plain_reply = AnswerDraft(content=AnswerContent(paragraphs=["Intro"]),
        presentation=Presentation(result_refs=["unknown-result"])).model_dump_json()
    answer = await agent.respond("telegram:1:2:bad-reference", "Who are you?")
    assert "Intro" not in answer and "unknown-result" not in answer
    assert len(model._seen) == 3
