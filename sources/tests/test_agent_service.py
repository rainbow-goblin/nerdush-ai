"""E0 end-to-end contracts, including real LangChain model/tool middleware."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from nerdush.agent.infrastructure_tool import register_infrastructure_tool
from answer_contract import (
    AnswerContent,
    AnswerDraft,
    Presentation,
)
from nerdush.agent.service import AgentService
from nerdush.agent.topology2_tool import register_topology2_tools
from nerdush.config import ToolLoggingSettings, Topology2QuerySettings, load_settings
from nerdush.infrastructure_query import InfrastructureQueryService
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
    query: bool = False
    repeat_query: bool = False
    malformed: bool = False
    plain_reply: str | list[dict] = ""
    flat_arguments: bool = False
    preview_size: int | None = None
    query_plan: dict | None = None
    answer_presentation: dict | None = None
    unstructured_reply: bool = False
    repair_answer: bool = False
    _seen: list = PrivateAttr(default_factory=list)
    _standard: object = PrivateAttr(default=None)
    _bound_tools: list = PrivateAttr(default_factory=list)
    _bind_options: dict = PrivateAttr(default_factory=dict)

    @property
    def _llm_type(self):
        return "scripted-e0"

    def bind_tools(self, tools, **kwargs):
        self._bound_tools = tools
        self._bind_options = kwargs
        return self

    def _final_message(self, draft):
        if self._standard is None:
            self._standard = load_settings(Path(__file__).parents[1] / "config.yml").agent.interface_standard
        try:
            args = self._standard.encode_answer_transport(draft)
        except ValueError:
            args = self._standard.encode_answer_transport(self._standard.normalize_answer(draft).model_dump())
            if draft.get("presentation", {}).get("kind"):
                args["presentation"]["kind"] = draft["presentation"]["kind"]
        return AIMessage(content="", tool_calls=[{
            "name": self._standard.answer_transport_model.__name__, "id": "answer",
            "args": args}])

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._seen.append(list(messages))
        tool_messages = [m for m in messages if isinstance(m, ToolMessage)]
        if self.query and (not tool_messages or self.repeat_query and len(tool_messages) == 1):
            plan = dict(self.query_plan) if self.query_plan is not None else {
                "query": "MATCH (h:Host) RETURN h.name AS host,h.hardware.memory.usable_bytes AS ram ORDER BY host"}
            arguments = {"query": plan["query"]}
            message = AIMessage(content="", tool_calls=[{"name": "query_infrastructure", "id": "q1", "args": arguments}])
        elif self.plain_reply and not (self.repair_answer and any(
                isinstance(m, HumanMessage) and "final answer contract failed" in str(m.content) for m in messages)):
            if self.unstructured_reply or isinstance(self.plain_reply, str) and self.plain_reply.startswith('{"content":') and not self.plain_reply.endswith("}"):
                message = AIMessage(content=self.plain_reply)
            else:
                try:
                    draft = json.loads(self.plain_reply) if isinstance(self.plain_reply, str) else None
                except ValueError:
                    draft = None
                if not isinstance(draft, dict):
                    text = self.plain_reply if isinstance(self.plain_reply, str) else "\n".join(block.get("text", "") for block in self.plain_reply)
                    draft = {"content": {"paragraphs": [text]}}
                message = self._final_message(draft)
        elif self.malformed:
            message = AIMessage(content="<b>not the requested contract</b>")
        elif self.query:
            payload = json.loads(next(m.content for m in reversed(messages)
                                      if isinstance(m, ToolMessage) and m.name == "query_infrastructure"))
            message = self._final_message({
                "content": {"paragraphs": ["SQL values."]},
                "presentation": {"kind": "table", "result_refs": [payload["result_ref"]],
                    **(self.answer_presentation or {})},
            })
        else:
            message = self._final_message({"content": {"paragraphs": ["Привет."]}})
        return ChatResult(generations=[ChatGeneration(message=message)])


class Models:
    def __init__(self, model):
        self.instance = model
        root = Path(__file__).parents[1]
        self.defaults = SimpleNamespace(
            system_prompt=compose_prompt_files(["YAML/prompts/base.yml", "YAML/prompts/interpret.yml", "YAML/prompts/e0.yml", "YAML/prompts/answer.yml"], relative_to=root),
            options={}, temperature=None,
            execution_levels={},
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
def profile_runtime(monkeypatch):
    """Load the real default contract, including the required YAML profiles."""
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "123456:test-token")
    settings = load_settings(Path(__file__).parents[1] / "config.yml").agent
    settings.conversation_segments.context_length = 196608
    settings.resilience.retries.enabled = False
    repository = Topology2Repository(build_reader("/unused", default_catalogue(), timeout_seconds=2))
    hosts = {f"asset:sha256:{i:064x}": Host(asset=f"asset:sha256:{i:064x}", name=name,
        identity_anchor="serial", platform="linux", machine_type="physical", criticality="normal",
        hardware=Hardware(memory=Memory(usable_bytes=size))) for i, (name, size) in enumerate(
            [("alpha", 512), ("beta", 256), ("gamma", 0)])}
    repository._resident = ResidentGraph(Snapshot(hosts=hosts), "g1", "static-time")
    service = GraphQueryService(repository, Topology2QuerySettings(page_size=1))
    tools = register_topology2_tools(repository, limits=service.limits, service=service,
        tool_logging=ToolLoggingSettings(enabled=False), tool_result_encoding="json")
    infrastructure = InfrastructureQueryService(service, None, repository, priority=["cache"],
        enabled=lambda name: name == "cache", standard=settings.interface_standard,
        settings=settings.infrastructure_query, declaration=settings.e0_declaration)
    tools.append(register_infrastructure_tool(
        infrastructure, standard=settings.interface_standard, declaration=settings.e0_declaration,
        tool_logging=ToolLoggingSettings(enabled=False), tool_result_encoding="json"))
    sessions = SimpleNamespace(load=AsyncMock(return_value=[]), load_context=AsyncMock(return_value={}),
        metadata=AsyncMock(return_value={}), append_turn=AsyncMock(), save_context=AsyncMock(), clear=AsyncMock())
    model = ScriptedModel()
    agent = AgentService(settings=settings, models=Models(model), sessions=sessions, tools=tools,
        topology2=repository, query_service=service, infrastructure_service=infrastructure)
    return agent, model, sessions, service


@pytest.fixture
def runtime(monkeypatch):
    """Exercise the supported catalogue-disabled compatibility contract.

    These model fixtures predate profile declarations. Profile acceptance tests
    use profile_runtime and explicitly exercise the production default instead.
    """
    agent, model, sessions, service = profile_runtime.__wrapped__(monkeypatch)
    agent.settings.e0.presentation.profile_catalog = None
    agent.infrastructure_service.presentation.profile_catalog = None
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
    assert len(model._seen) == 2  # one tool plan and final answer
    assert [tool.name for tool in agent.model_tools] == ["query_infrastructure"]
    assert not hasattr(agent, "topology_repository")
    assert not hasattr(agent, "collector_registry")


async def test_real_e0_loop_searches_history_and_reads_canonical_source(runtime):
    from test_segment_manager import system, turn, freeze, switch
    from nerdush.agent.segment_tools import build_conversation_segment_tools

    s = await system()
    await turn(s, 1, "Exact command: zpool status -v")
    for number in range(2, 5):
        await turn(s, number)
    job = await freeze(s)
    await s.manager.process_segment_archive(job)
    await switch(s, job)
    original, _, _, service = runtime

    class HistoryModel(ScriptedModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self._seen.append(list(messages))
            replies = [m for m in messages if isinstance(m, ToolMessage)]
            if not replies:
                message = AIMessage(content="", tool_calls=[{"name": "search_conversation_segments",
                    "id": "history-search", "args": {"query": "command"}}])
            elif len(replies) == 1:
                found = json.loads(replies[0].content)["results"][0]
                message = AIMessage(content="", tool_calls=[{"name": "get_conversation_segment",
                    "id": "history-read", "args": {"chunk_id": found["chunk_id"], "from_seq": 1, "to_seq": 1}}])
            else:
                page = json.loads(replies[-1].content)
                message = self._final_message({"content": {"paragraphs": [page["messages"][0]["content"]]}})
            return ChatResult(generations=[ChatGeneration(message=message)])

    model = HistoryModel()
    tools = [*original.tools, *build_conversation_segment_tools(s.store, s.sessions, s.passports, s.settings)]
    agent = AgentService(settings=original.settings, models=Models(model), sessions=s.sessions,
        tools=tools, topology2=original.topology2, query_service=service,
        infrastructure_service=original.infrastructure_service, segment_manager=s.manager)
    answer = await agent.respond(s.thread, "Which earlier command did we use?", request_id="history-navigation")
    assert "zpool status -v" in answer
    assert len(model._seen) == 3
    assert {"search_conversation_segments", "get_conversation_segment"} <= {
        t.name for t in agent.model_tools}
    assert (await s.sessions.load_records(s.thread))[-1].content == answer
    assert await agent.respond(s.thread, "Which earlier command did we use?",
                               request_id="history-navigation") == answer
    assert len(model._seen) == 3
async def test_e0_repeated_identical_query_finishes_and_persists_all_rows(runtime):
    """Replay the 1.0.88 failure through model, tool cache and final rendering."""
    agent,model,sessions,service=runtime
    model.query=model.repeat_query=True
    agent.infrastructure_service.query=AsyncMock(wraps=agent.infrastructure_service.query)
    answer=await agent.respond('telegram:1:2:repeat','RAM inventory',request_id='repeated-query')
    assert all(host in answer for host in ('alpha','beta','gamma'))
    assert len(model._seen)==3 and agent.infrastructure_service.query.await_count==1
    sessions.append_turn.assert_awaited_once()
    assert not service.results and not service.active_scopes


async def test_e0_production_call_shape_finishes_without_repair_or_pagination(runtime, caplog):
    """Replay both production mistakes through the actual LangGraph agent loop."""
    agent, model, _, service = runtime
    model.query, model.flat_arguments, model.preview_size = True, True, 100
    with caplog.at_level("INFO", logger="nerdush.orchestration"):
        answer = await agent.respond("telegram:1:2:normalized", "RAM inventory", request_id="normalized-loop")
    assert all(host in answer for host in ("alpha", "beta", "gamma"))
    assert len(model._seen) == 2  # one tool plan and final declaration
    baseline = json.loads(next(record.message.removeprefix("ORCHESTRATION_BASELINE ")
                               for record in caplog.records if record.message.startswith("ORCHESTRATION_BASELINE ")))
    assert baseline["tools"]["total_calls"] == 1
    assert not service.results and not service.active_scopes


@pytest.mark.parametrize("purpose", ["overview", "diagnosis"])
async def test_e0_network_failure_beyond_preview_is_preserved(runtime, purpose):
    from nerdush.topology2.records import Interface, NetworkSection
    agent, model, _, _ = runtime
    host = next(iter(agent.topology2.snapshot.hosts.values()))
    host.network = NetworkSection(interfaces={
        f"eth{i}": Interface(name=f"eth{i}", oper_status=["up", "unknown", None, "down"][i]) for i in range(4)})
    model.query = True
    model.query_plan = {"query": "MATCH (h:Host)-[:HAS_INTERFACE]->(i:Interface) RETURN h.name AS host,i.name AS port,i.oper_status AS oper_status ORDER BY port"}
    model.answer_presentation = {"purpose": purpose, "include_rows": True}
    answer = await agent.respond("telegram:1:2:network", "Обзор интерфейсов и ошибок")
    payload = json.loads(next(m.content for m in model._seen[-1] if isinstance(m, ToolMessage)))
    assert payload["preview"]["total_rows"] == 4 and len(payload["rows"]) == 1
    assert payload["preview"]["complete"] is False
    assert payload["coverage"]["fields"] == "partial"
    assert payload["coverage"]["details"]["fields"]["oper_status"]["unknown"] == 1
    assert all(f"eth{i}" in answer for i in range(4)) and "down" in answer
    assert len(model._seen) == 2


async def test_conversation_persists_only_rendered_final_text(runtime):
    agent, model, _, service = runtime
    answer = await agent.respond("telegram:1:2:session", "привет")
    assert answer == "Привет."
    assert len(model._seen) == 1
    assert all(not isinstance(m, ToolMessage) for call in model._seen for m in call)
    assert not service.results


async def test_grammar_cannot_bypass_model_interpretation_and_clarification(runtime):
    agent, model, _, service = runtime
    agent.nlp_router = SimpleNamespace(detect_language=lambda text: ("ru", 1),
        route=AsyncMock(return_value=SimpleNamespace(as_dict=lambda: {
            "decision_status": "selected", "destination": "execute_action", "route_plan": [
                {"action_id": "host_logs_today", "slots": {"host": "alpha"}}]})))
    model.plain_reply = "Вы имеете в виду сервер monitoring или мониторинг инфраструктуры?"
    answer = await agent.respond("telegram:1:2:s", "Что с monitoring?")
    assert answer == model.plain_reply
    assert len(model._seen) == 1
    assert any(isinstance(message, HumanMessage) and message.content == "Что с monitoring?"
               for message in model._seen[0])
    agent.nlp_router.route.assert_not_awaited()
    assert not service.results
    assert "execute_action" not in agent.graph.nodes


async def test_invalid_model_contract_does_not_escape_as_markup(runtime):
    agent, model, sessions, _ = runtime
    model.malformed = True
    answer = await agent.respond("telegram:1:2:s", "hello")
    assert "not the requested contract" not in answer
    assert len(model._seen) == 3  # two bounded repairs, then explicit failure
    sessions.append_turn.assert_awaited_once()


async def test_repeated_answer_repairs_replace_catalog_and_keep_source_and_tool_messages(runtime):
    agent, model, _, _ = runtime
    model.query = model.malformed = True
    await agent.respond("telegram:1:2:repair-catalog", "RAM inventory", request_id="catalog-repairs")
    attempts = [messages for messages in model._seen if any(
        message.additional_kwargs.get("nerdush_context") == "answer_repair"
        for message in messages)]
    assert len(attempts) >= 2
    for messages in attempts:
        repairs = [message for message in messages
                   if message.additional_kwargs.get("nerdush_context") == "answer_repair"]
        assert len(repairs) == 1 and repairs[0].additional_kwargs["derived_context"]
        assert "result_ref" in repairs[0].content
        assert sum(isinstance(m, HumanMessage) and m.content == "RAM inventory" for m in messages) == 1
        assert any(isinstance(m, ToolMessage) and m.name == "query_infrastructure" for m in messages)


async def test_real_agent_answers_while_archive_model_is_waiting(runtime):
    import asyncio
    from test_segment_manager import system, turn
    from nerdush.memory.outbox import PersistenceWorker

    s = await system()
    s.settings.segment_target_tokens = 100
    s.settings.hot_history_target_tokens = 200
    await turn(s, 0, "historical source " * 100)
    await s.manager.queue_completed_turn(s.thread)
    entered, release = asyncio.Event(), asyncio.Event()
    result = s.summarizer.summarize.return_value

    async def slow_model(_):
        entered.set()
        await release.wait()
        return result

    s.summarizer.summarize.side_effect = slow_model
    worker = PersistenceWorker(
        s.outbox, {"segment_archive": s.manager.process_segment_archive},
        batch_size=1, reclaim_idle_seconds=1, max_attempts=3,
    )
    await worker.initialize()
    task = asyncio.create_task(worker.run_once())
    original, model, _, service = runtime
    agent = AgentService(settings=original.settings, models=Models(model), sessions=s.sessions,
        tools=original.tools, topology2=original.topology2, query_service=service,
        infrastructure_service=original.infrastructure_service, segment_manager=s.manager)
    try:
        await asyncio.wait_for(entered.wait(), 3)
        for number in range(2):
            answer = await asyncio.wait_for(agent.respond(
                s.thread, "hello", request_id=f"while-archiving-{number}"), 5)
            assert answer == "Привет."
            assert not task.done()
        assert len(await s.sessions.load_records(s.thread)) == 6
        assert (await s.sessions.metadata(s.thread))["window_start_seq"] == "1"
    finally:
        release.set()
        await asyncio.wait_for(task, 3)


async def test_result_scope_ttl_and_cleanup(runtime, monkeypatch):
    _, _, _, service = runtime
    query = {"query": "GET hosts\nColumns: name AS host\nOrderBy: name"}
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
        graph = remember_entry(name="query_topology", arguments={"request": {}},
            payload="retained evidence", payload_chars=17, baseline_chars=17,
            encoding="json", visible_to_model=True)
        result = json.loads(await agent.tools[0].ainvoke({
            "request": {"operation": operation, "evidence_refs": graph.evidence_ref}}))
        assert result["error"] == "invalid_tool_arguments"
        assert graph.payload == "retained evidence"
        assert not service.results


async def test_graph_refs_are_never_checkpointed_as_live_evidence(runtime):
    agent, model, _, _ = runtime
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
    query = {"query": "GET hosts\nColumns: name AS host\nOrderBy: name"}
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
    query = {"query": "GET hosts\nColumns: name AS host\nOrderBy: name"}
    results = await asyncio.gather(service.query(query, scope="parallel"), service.query(query, scope="parallel"))
    assert sum("result_ref" in result for result in results) == 1
    assert any(result.get("error", "").startswith("result_retention_limit") for result in results)
    assert len(service.results) == 1 and not service.pending_results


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
    manifest = {"total_calls": 2, "tool_counts": {"query_topology": 2}}
    sessions.load_context.return_value = {"last_execution_manifest": manifest}
    agent.nlp_router = SimpleNamespace(detect_language=lambda text: ("ru", 1),
        route=AsyncMock(return_value=SimpleNamespace(as_dict=lambda: {
            "decision_status": "selected", "destination": "execution_provenance", "route_plan": []})))
    await agent.respond("t", "Какие инструменты ты использовал?")
    assert sessions.save_context.await_args.args[1]["last_execution_manifest"] == manifest


async def test_plain_conversation_normalizes_without_model_repair(runtime, caplog):
    """Replay the production introduction using OpenAI text content blocks."""
    agent, model, sessions, service = runtime
    expected = "I’m Nerdush AI, version 1.0.58, running on scripted-model."
    model.plain_reply = [{"type": "text", "text": expected}]
    with caplog.at_level("WARNING", logger="nerdush.agent.e0_core"):
        answer = await agent.respond("telegram:1:2:intro", "Who are you?")
    assert answer == expected
    assert len(model._seen) == 1  # one answer
    assert "E0_OUTPUT_REPAIR" not in caplog.text
    assert sessions.append_turn.await_args.args[2] == expected
    assert not service.results


async def test_conversation_does_not_accept_broken_json_as_plain_text(runtime):
    agent, model, _, _ = runtime
    model.plain_reply = '{"content":'
    answer = await agent.respond("telegram:1:2:broken", "Who are you?")
    assert model.plain_reply not in answer
    assert len(model._seen) == 3


async def test_plain_infrastructure_answer_still_requires_evidence_contract(runtime):
    agent, model, _, _ = runtime
    model.plain_reply = "Every server is healthy."
    model.unstructured_reply = True
    answer = await agent.respond("telegram:1:2:infra", "Server status")
    assert model.plain_reply not in answer
    assert len(model._seen) == 3


async def test_unavailable_result_preserves_explanation_with_explicit_gap(runtime):
    agent, model, _, _ = runtime
    model.plain_reply = AnswerDraft(content=AnswerContent(paragraphs=["Intro"]),
        presentation=Presentation(result_refs=["unknown-result"])).model_dump_json()
    answer = await agent.respond("telegram:1:2:bad-reference", "Who are you?")
    assert "Intro" not in answer and "unknown-result" not in answer
    assert len(model._seen) == 3


async def test_plain_markdown_link_does_not_trigger_json_repair(runtime):
    agent, model, _, _ = runtime
    model.plain_reply = "[Документация](https://example.org/doc)"
    answer = await agent.respond("t", "Ссылка на документацию")
    assert answer == model.plain_reply and len(model._seen) == 1


async def test_model_markdown_is_preserved_without_attaching_unselected_queries(runtime):
    agent, model, _, _ = runtime
    model.query = True
    model.plain_reply = "| Host | RAM |\n|---|---|\n| alpha | 512 |"
    answer = await agent.respond("t", "Show only alpha")
    assert model.plain_reply == answer and not answer.tables
    assert "beta" not in answer and "gamma" not in answer
    assert any(isinstance(item, ToolMessage) for call in model._seen for item in call)
    assert len(model._seen) == 2


async def test_model_prose_after_queries_is_not_subject_to_semantic_repair(runtime):
    agent, model, _, _ = runtime
    model.query = True
    model.plain_reply = AnswerDraft(content=AnswerContent(paragraphs=["Three hosts were examined."]),
        presentation=Presentation(result_refs=[])).model_dump_json()
    answer = await agent.respond("t", "Summarize hosts")
    assert "Three hosts were examined." == answer and not answer.tables
    assert any(isinstance(item, ToolMessage) for call in model._seen for item in call)
    assert len(model._seen) == 2


async def test_unknown_answer_form_is_repaired_or_fails_explicitly(runtime):
    agent, model, _, _ = runtime
    model.query = True
    model.answer_presentation = {"kind": "unsupported_form"}
    answer = await agent.respond("t", "RAM inventory")
    assert "SQL values." not in answer
    assert len(model._seen) == 4


async def test_presentation_only_reads_retained_results(runtime):
    """Legacy queries execute in the tool service; rendering cannot run them."""
    from nerdush.presentation.answer import render_answer

    agent, _, _, service = runtime
    service.begin_scope("read-only")
    payload = await service.query({"query": "GET hosts\nColumns: name AS host, hardware.memory.usable_bytes AS ram"}, scope="read-only")
    draft = agent.settings.interface_standard.normalize_answer({
        "content": {"paragraphs": ["Retained evidence."],
            "blocks": [{"kind": "unknown_list", "items": ["Preserved block item."]}], "facts": [{
            "result_ref": payload["result_ref"], "key": "rows.0.ram", "label": "Observed RAM"}]},
        "presentation": {"result_refs": [payload["result_ref"]]}})

    class ReadOnlyResults:
        def __init__(self):
            self.calls = []

        def result(self, reference, *, scope):
            self.calls.append((reference, scope))
            return service.result(reference, scope=scope)

    reader = ReadOnlyResults()
    before = service.result(payload["result_ref"], scope="read-only")
    rendered = render_answer(draft, reader, scope="read-only",
        settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration)
    assert "Observed RAM" in rendered and ": 512" in rendered
    assert "Preserved block item." in rendered
    assert all(host in rendered for host in ("alpha", "beta", "gamma"))
    assert all(reference == payload["result_ref"] and scope == "read-only" for reference, scope in reader.calls)
    assert service.result(payload["result_ref"], scope="read-only") == before
    service.release("read-only")


async def test_invalid_fact_path_and_display_unit_preserve_other_evidence(runtime):
    from nerdush.presentation.answer import render_answer

    agent, _, _, service = runtime
    service.begin_scope("display-gap")
    payload = await service.query({"query": "GET hosts\nColumns: name AS host, hardware.memory.usable_bytes AS ram"}, scope="display-gap")
    draft = agent.settings.interface_standard.normalize_answer({"content": {
        "paragraphs": ["Explanation remains available."],
        "facts": [{"result_ref": payload["result_ref"], "key": "rows.0.missing", "label": "Missing scalar"}]},
        "presentation": {"result_refs": [payload["result_ref"]], "columns": [
            {"key": "host", "label": "Host", "unit": "bytes"}, {"key": "ram", "label": "RAM"}]}})
    rendered = render_answer(draft, service, scope="display-gap",
        settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration)
    assert "Explanation remains available." in rendered
    assert "Missing scalar: value unavailable." in rendered and "rows.0.missing" not in rendered
    assert all(host in rendered for host in ("alpha", "beta", "gamma"))
    assert "512" in rendered and "256" in rendered
    draft.presentation.purpose = "details"
    detailed = render_answer(draft, service, scope="display-gap",
        settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration)
    assert "rows.0.missing" in detailed
    service.release("display-gap")


async def test_live_crit_uses_shared_engine_and_full_retained_projection(runtime, monkeypatch):
    """The fixed command uses the same sources and output standard as model calls."""
    from contextlib import asynccontextmanager
    from unittest.mock import MagicMock

    from nerdush.telegram import handlers

    agent, _, _, _ = runtime
    engine = SimpleNamespace(query=AsyncMock(return_value={
        "result_ref": "command-result", "rows": [{"host": "preview-only"}]}))
    retained = SimpleNamespace(begin_scope=MagicMock(), release=MagicMock(),
        result=MagicMock(return_value={"result_ref": "command-result", "rows": [{
            "host": "alpha", "service": "CPU", "state": "CRIT", "plugin_output": "critical"}],
            "source": "livestatus", "query_language": "lql", "query_complete": True,
            "counts": {"services": 1, "hosts": 0}, "filters": {"actionable": True}}))
    container = SimpleNamespace(settings=SimpleNamespace(agent=agent.settings),
        agent=SimpleNamespace(infrastructure_service=engine, query_service=retained))

    @asynccontextmanager
    async def conversation_lock(conversation):
        yield

    runtime_state = SimpleNamespace(conversation_lock=conversation_lock, clear_reply=MagicMock())
    delivery, failure = AsyncMock(), AsyncMock()
    monkeypatch.setattr(handlers, "_container", lambda context: container)
    monkeypatch.setattr(handlers, "_runtime", lambda context: runtime_state)
    monkeypatch.setattr(handlers, "_conversation_id", lambda update: "telegram:command")
    monkeypatch.setattr(handlers, "_deliver_reply", delivery)
    monkeypatch.setattr(handlers, "_reply_live_error", failure)
    update = SimpleNamespace(update_id=123, effective_user=SimpleNamespace(language_code="en"))
    await handlers.live_crit_command(update, SimpleNamespace(args=["alpha"]))
    failure.assert_not_awaited()
    query = engine.query.await_args.args[0]
    assert "CALL infrastructure.problems" in query and "severity:'critical'" in query and "actionable:true" in query
    assert "host:$host" in query
    assert engine.query.await_args.kwargs["parameters"] == {"host": "alpha"}
    rendered = delivery.await_args.kwargs["text"]
    assert "alpha" in rendered and "preview-only" not in rendered
    assert "CRIT" in rendered or "🔴" in rendered
    retained.result.assert_called_once_with("command-result", scope=engine.query.await_args.kwargs["scope"])
    retained.release.assert_called_once_with(engine.query.await_args.kwargs["scope"])


async def test_problem_report_preserves_partial_source_errors(runtime):
    """A healthy monitoring table must survive failure of the other source table."""
    from nerdush.presentation.answer import render_problem_report

    agent, _, _, _ = runtime
    rendered = render_problem_report({"source": "livestatus", "query_complete": False,
        "execution_status": "partial", "coverage": {"objects": "partial", "fields": "complete", "predicates": "complete"},
        "rows": [{"host": "alpha", "service": "CPU", "state": "CRIT", "plugin_output": "hot"}],
        "counts": {"services": 1, "hosts": None}, "filters": {"actionable": True},
        "issues": [{"source": "livestatus:hosts", "code": "source_failed", "error": "Socket read deadline for hosts"}]},
        settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration,
        language="en", presentation=agent.settings.action_catalog.document["commands"]["live_crit"]["presentation"])
    assert "alpha" in rendered and "hot" in rendered
    assert "Socket read deadline for hosts" in rendered


async def test_reference_context_is_portable_budgeted_and_excluded_from_transcript(runtime):
    """Non-OpenAI models receive one reference, with compact tool metadata."""
    agent, model, sessions, _ = runtime
    model.query = True
    await agent.respond("telegram:1:2:session", "RAM inventory", request_id="reference-turn")
    reference = agent._reference_context()
    for messages in model._seen:
        references = [m for m in messages if m.additional_kwargs.get("nerdush_context") == "infrastructure_reference"]
        assert len(references) == 1 and references[0].content == reference.content
    description = agent.model_tools[0].description
    assert "TYPED RECORD FIELDS" not in description
    assert len(description) < 1000
    assert reference.content.count("TYPED RECORD FIELDS") == 1
    assert '"overview"' in reference.content
    assert reference.content not in str(sessions.append_turn.await_args)
    agent.settings.reference_context.mode = "catalogue"
    catalogue_only = agent._reference_context()
    assert '"overview"' not in catalogue_only.content
    assert catalogue_only.map_hash != reference.map_hash
    assert "TYPED RECORD FIELDS" in catalogue_only.content
