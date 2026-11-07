"""Session continuation, terminal normalization and source-bound final views."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr
from redis.exceptions import ConnectionError
from test_agent_service import ScriptedModel
from test_agent_service import profile_runtime
from test_agent_service import runtime as runtime  # noqa: PLC0414
from test_topology2_query import environment as environment  # noqa: PLC0414

from answer_contract import AnswerDraft, render_answer
from nerdush.config import Topology2QuerySettings
from nerdush.memory.selections import SelectionArchive, selection_context
from nerdush.telegram.paging import PendingReply
from nerdush.topology2.query import QueryError


class SharedRedis:
    """Represent a shared session Redis across fresh worker/archive instances."""

    def __init__(self):
        self.data, self.expiry = {}, {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, *, ex):
        self.data[key], self.expiry[key] = value, ex

    async def delete(self, key):
        self.data.pop(key, None)


class PlanModel(ScriptedModel):
    """Replay provider tool calls through the real graph, not renderer mocks."""

    actions: list[dict]
    _step: int = PrivateAttr(default=0)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._seen.append(list(messages))
        action = self.actions[self._step]
        self._step += 1
        payload = next((json.loads(m.content) for m in reversed(messages)
                        if isinstance(m, ToolMessage) and m.name == "query_infrastructure"), {})

        def resolve(value):
            if value == "@result":
                assert "result_ref" in payload, payload
                return payload["result_ref"]
            if isinstance(value, dict):
                return {resolve(key): resolve(item) for key, item in value.items()}
            if isinstance(value, list):
                return [resolve(item) for item in value]
            return value

        args = resolve(action["args"])
        message = self._final_message(args) if action["name"] == "answer" else AIMessage(content="", tool_calls=[{
            "name": action["name"], "id": f"call-{self._step}", "args": args}])
        return ChatResult(generations=[ChatGeneration(message=message)])


def query_action(query, **request):
    return {"name": "query_infrastructure", "args": {"query": query, **request}}


def finish_action(**presentation):
    return {"name": "answer", "args": {
        "content": {}, "presentation": {"result_refs": ["@result"], **presentation}}}


def install(agent, actions):
    model = PlanModel(actions=actions)
    agent.models.instance = model
    agent._agents.clear()
    return model


@pytest.mark.parametrize("stream", [False, True])
async def test_followup_restores_full_previous_selection_across_worker_restart(runtime, stream):
    agent, _, _, service = runtime
    redis = SharedRedis()
    agent.selection_archive = SelectionArchive(service.limits, redis)
    first_model = install(agent, [query_action(
        "MATCH (h:Host) RETURN h.name AS host,h.hardware.memory.usable_bytes AS ram ORDER BY host"),
        finish_action(kind="table", purpose="list", delivery="all")])
    first = await agent.respond("telegram:1:2:selection", "RAM inventory", request_id="first")
    original_ref = first.result_refs[0]
    original = (await agent.selection_archive.load("telegram:1:2:selection"))["results"][original_ref]
    assert len(original["rows"]) == 3 and len(first_model._seen) == 2
    assert first.delivery == "all"  # Preserve the declared mode without reparsing the question.
    assert not service.results and not service.inherited_results

    agent.selection_archive = SelectionArchive(service.limits, redis)
    service.repository._resident = None  # Any fresh graph lookup would fail.
    model = install(agent, [query_action("CALL topology.result($ref) YIELD row WHERE row.ram>300 RETURN row.host AS host,row.ram AS ram",
                                         parameters={"ref": "previous"}),
                            finish_action(kind="table", purpose="list")])
    followup = await agent.respond("telegram:1:2:selection", "Which of those exceed 300?",
                                  request_id="second", progress_callback=(lambda event: None) if stream else None)
    assert "alpha" in followup and "beta" not in followup and "gamma" not in followup
    assert len(model._seen) == 2 and "PREVIOUS FINAL SELECTION" in str(model._seen[0])
    archive = await agent.selection_archive.load("telegram:1:2:selection")
    assert archive["results"][original_ref] == original
    selected = archive["results"][followup.result_refs[0]]
    assert selected["source_dependencies"][0]["result_ref"] == original_ref
    assert selected["observations"]["groups"] == original["observations"]["groups"]
    assert selected["selection_reuse"] == {"kind": "session"}
    assert "previously selected data" in followup
    pending = PendingReply.parse(followup, chunk_size=4000, page_rows=10, width_chars=72)
    pending.prepare_observation_updates()
    assert any("previously selected data" in note for note in pending.observation_batch_notes)
    assert selection_context(archive)["previous_result"] == followup.result_refs[0]
    assert await agent.selection_archive.load("telegram:1:3:selection") == {}
    service.begin_scope("foreign")
    with pytest.raises(QueryError, match="result_expired_or_unknown"):
        service.result(original_ref, scope="foreign")
    service.release("foreign")
    await agent.clear_thread("telegram:1:2:selection")
    assert await agent.selection_archive.load("telegram:1:2:selection") == {}


async def test_multiresult_network_repeat_restores_the_complete_saved_presentation(monkeypatch):
    agent, _, _, graph = profile_runtime.__wrapped__(monkeypatch)
    scope, thread = 'seed-view', 'telegram:1:2:network-view'
    graph.begin_scope(scope)
    adapters = [{'host': 'node1', 'interface': f'eno{i}', 'speed': 10000 if i < 3 else None}
                for i in range(6)]
    addresses = [{'host': 'node1', 'interface': f'eno{i}', 'ipv4_cidr': f'192.0.{i}.{j + 1}/24'}
                 for i in range(3) for j in range(3)]
    selected, profiles = {}, {}
    for rows, columns in [(adapters, ['interface', 'speed']), (addresses, ['interface', 'ipv4_cidr'])]:
        ref = graph.retain_report({'rows': rows, 'columns': list(rows[0]), 'query_complete': True},
                                  scope=scope)['result_ref']
        selected[ref] = graph.result(ref, scope=scope)
        profiles[ref] = {'profile': 'custom', 'reason': 'Saved requested network view.', 'owner': 'host',
                         'columns': [{'key': key, 'label': key} for key in columns],
                         'row_keys': columns if 'ipv4_cidr' in columns else ['interface']}
    presentation = agent.standard.answer_model.model_validate({'presentation': {
        'kind': 'table', 'result_refs': list(selected), 'result_profiles': profiles,
        'result_titles': dict(zip(selected, ['Adapters node1', 'Addresses node1'])),
        'delivery': 'all', 'language': 'en'}}).presentation.model_dump()
    redis = SharedRedis()
    archive = SelectionArchive(graph.limits, redis)
    assert await archive.save(thread, selected, presentation)
    graph.release(scope)
    agent.selection_archive = SelectionArchive(graph.limits, redis)
    graph.repository._resident = None

    class RepeatModel(ScriptedModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self._seen.append(list(messages))
            context = next(m.content for m in messages if isinstance(m, SystemMessage)
                           and 'PREVIOUS FINAL SELECTION' in m.content)
            raw = context.split('PREVIOUS FINAL SELECTION (historical observations; not a fresh check)\n', 1)[1]
            previous, _ = json.JSONDecoder().raw_decode(raw)
            assert previous['presentation'] == presentation
            assert {r['result_ref'] for r in previous['results']} == set(selected)
            return ChatResult(generations=[ChatGeneration(message=self._final_message({
                'content': {}, 'presentation': previous['presentation']}))])

    model = RepeatModel()
    agent.models.instance = model
    agent._agents.clear()
    answer = await agent.respond(thread, 'Repeat the same saved selection without collection',
                                 request_id='repeat-network')
    assert set(answer.result_refs) == set(selected)
    assert sum(t.rows for t in answer.tables) == 15
    assert all(row['ipv4_cidr'] in answer for row in addresses)
    assert all(row['interface'] in answer for row in adapters)
    assert len(model._seen) == 1 and not graph.inherited_presentation
    assert (await agent.selection_archive.load(thread))['presentation'] == presentation


async def test_catalogue_keeps_original_population_after_filter_topic_change_and_restart(runtime):
    agent, _, _, service = runtime
    thread = "telegram:1:2:older-selection"
    redis = SharedRedis()
    agent.selection_archive = SelectionArchive(service.limits, redis)
    install(agent, [query_action("MATCH (h:Host) RETURN h.name AS host,h.hardware.memory.usable_bytes AS ram ORDER BY host"),
                    finish_action(kind="table")])
    first = await agent.respond(thread, "Show all RAM", request_id="older-full")
    original_ref = first.result_refs[0]
    install(agent, [query_action("CALL topology.result($ref) YIELD row WHERE row.ram>300 RETURN row.host AS host,row.ram AS ram",
                                parameters={"ref": "previous"}), finish_action(kind="table")])
    filtered = await agent.respond(thread, "Only above 300", request_id="older-filter")
    install(agent, [query_action("MATCH (h:Host) RETURN h.name AS host,h.platform AS platform"),
                    finish_action(kind="table")])
    latest = await agent.respond(thread, "Now show operating systems", request_id="other-topic")
    archive = await agent.selection_archive.load(thread)
    context = selection_context(archive)
    assert context["previous_result"] == latest.result_refs[0]
    assert context["primary_result_refs"] == list(latest.result_refs)
    catalogue = {item["result_ref"]: item for item in context["results"]}
    assert catalogue[original_ref]["retained_rows"] == 3 and not catalogue[original_ref]["primary"]
    assert catalogue[filtered.result_refs[0]]["retained_rows"] == 1
    assert all("rows" not in item for item in context["results"])

    agent.selection_archive = SelectionArchive(service.limits, redis)
    service.repository._resident = None
    install(agent, [query_action("CALL topology.result($ref) YIELD row RETURN count(row.host) AS hosts,sum(row.ram) AS ram",
                                parameters={"ref": original_ref}), finish_action(kind="table")])
    answer = await agent.respond(thread, "Total the original full RAM selection", request_id="older-return")
    retained = (await agent.selection_archive.load(thread))["results"][answer.result_refs[0]]
    assert retained["rows"] == [{"hosts": 3, "ram": sum(row["ram"] for row in archive["results"][original_ref]["rows"])}]


async def test_only_explicit_final_result_is_archived(runtime):
    agent, _, _, _ = runtime
    agent.settings.max_model_tool_calls = 12
    model = install(agent, [query_action("MATCH (h:Host) RETURN h.name AS name"),
                            query_action("MATCH (h:Host) WHERE h.name='beta' RETURN h.name AS name"),
                            finish_action(kind="table")])
    answer = await agent.respond("telegram:1:2:final", "Show beta", request_id="final")
    archive = await agent.selection_archive.load("telegram:1:2:final")
    assert list(archive["results"]) == list(answer.result_refs)
    assert len(archive["results"]) == 1 and len(model._seen) == 3
    assert next(iter(archive["results"].values()))["rows"] == [{"name": "beta"}]


async def test_model_owns_selection_and_presentation_despite_matching_grammar(runtime):
    agent, model, _, _ = runtime
    agent.nlp_router = SimpleNamespace(detect_language=lambda text: ("en", 1),
        route=AsyncMock(return_value=SimpleNamespace(as_dict=lambda: {
            "decision_status": "selected", "destination": "execute_action",
            "route_plan": [{"action_id": "fleet_resources", "slots": {}}]})))
    model.query = True
    model.answer_presentation = {"purpose": "list"}
    answer = await agent.respond("telegram:1:2:nlp", "List all fleet resources in a table")
    assert len(model._seen) == 2 and answer.delivery == "page"
    assert not answer.presentation["preserve_columns"] and answer.presentation["kind"] == "table"
    agent.nlp_router.route.assert_not_awaited()
    assert answer.presentation["purpose"] == "list" and sum(table.rows for table in answer.tables) == 3
    assert len((await agent.selection_archive.load("telegram:1:2:nlp"))["results"]) == 1


async def test_question_keywords_do_not_override_model_card_and_detail_declarations(runtime):
    agent, _, _, _ = runtime
    install(agent, [query_action("MATCH (h:Host) RETURN h.name AS host,h.platform AS platform"),
                    finish_action(kind="card", purpose="details")])
    answer = await agent.respond("telegram:1:2:table", "Show hosts in a table")
    assert answer.presentation["kind"] == "card" and answer.presentation["purpose"] == "details"
    assert all(value in answer for value in ("alpha", "beta", "gamma", "linux"))


def test_plain_model_table_does_not_infer_equality_from_rounded_strings():
    pending = PendingReply.parse("| Host | RAM |\n|---|---|\n| node1 | 376.57 GiB |\n| node2 | 376.57 GiB |",
                                chunk_size=4000, page_rows=10, width_chars=72)
    assert all(not unit.shared_fields for unit in pending.units if unit.row)
    assert "RAM" in pending.pages(None)[0].text


@pytest.mark.parametrize("user_text,delivery", [("RAM inventory", "page"), ("List all RAM inventory", "page"), ("Show the entire table of RAM inventory", "all")])
async def test_terminal_extra_arguments_require_bounded_repair(runtime, user_text, delivery):
    agent, _, _, _ = runtime
    args = agent.standard.encode_answer_transport({"content": {"paragraphs": ["Inventory ready."]},
        "presentation": {"kind": "table", "result_refs": ["@result"]}})
    args.update({"urls": ["https://example.invalid"], "response_time": 0.1})
    rejected = {"name": agent.standard.answer_transport_model.__name__, "args": args}
    finish = finish_action(kind="table", purpose="list", delivery=delivery)
    finish["args"]["content"] = {"paragraphs": ["Inventory ready."]}
    model = install(agent, [query_action("MATCH (h:Host) RETURN h.name AS host"), rejected, finish])
    answer = await agent.respond("telegram:1:2:normalize", user_text)
    assert all(text in answer for text in ("Inventory ready.", "alpha", "beta", "gamma"))
    assert not any(text in answer for text in ("validation error", "urls", "response_time"))
    assert len(model._seen) == 3 and answer.delivery == delivery


async def test_cypher_top_n_materializes_exact_final_rows_without_third_call(runtime):
    agent, _, _, service = runtime
    model = install(agent, [query_action(
        "MATCH (h:Host) RETURN h.name AS host,h.hardware.memory.usable_bytes AS ram ORDER BY ram DESC LIMIT 2"),
        finish_action(kind="table", purpose="list")])
    answer = await agent.respond("telegram:1:2:top", "Show the two largest hosts")
    assert "alpha" in answer and "beta" in answer and "gamma" not in answer
    archive = await agent.selection_archive.load("telegram:1:2:top")
    final = archive["results"][answer.result_refs[0]]
    assert final["facts"]["selected_rows"] == 2 and final["facts"]["matched_rows"] == 3
    assert final["observations"]["selection"]["selected_rows"] == 2
    assert len(model._seen) == 2 and not service.results


async def test_cypher_stats_facts_are_computed_and_archived_without_rows(runtime):
    agent, _, _, _ = runtime
    finish = finish_action(kind="text", purpose="overview", include_rows=False)
    finish["args"]["content"]["facts"] = [
        {"result_ref": "@result", "key": "rows.0.total_bytes", "label": "Total", "unit": "bytes", "display_unit": "bytes"},
        {"result_ref": "@result", "key": "rows.0.average_bytes", "label": "Average", "unit": "bytes", "display_unit": "bytes"}]
    model = install(agent, [query_action(
        "MATCH (h:Host) RETURN sum(h.hardware.memory.usable_bytes) AS total_bytes,avg(h.hardware.memory.usable_bytes) AS average_bytes"), finish])
    answer = await agent.respond("telegram:1:2:stats", "Total and average RAM?")
    assert "768 bytes" in answer and "256.0 bytes" in answer
    assert "alpha" not in answer and "beta" not in answer and len(model._seen) == 2
    assert len((await agent.selection_archive.load("telegram:1:2:stats"))["results"]) == 1


async def test_facts_count_complete_rows_and_severities_not_preview(environment):
    service = environment[0]
    rows = [{"host": f"node-{i % 13}", "state": 2 if i < 5 else 1, "output": "alarm"} for i in range(27)]
    preview = service.retain_report({"rows": rows, "source": "livestatus", "query_language": "lql",
        "query_complete": True, "columns": list(rows[0])}, scope="turn")
    assert len(preview["rows"]) == 2
    assert preview["facts"]["selected_rows"] == 27
    assert preview["facts"]["distinct"]["host"] == 13
    assert preview["facts"]["states"] == {"2": 5, "1": 22}
    draft = AnswerDraft.model_validate({"content": {"facts": [
        {"result_ref": preview["result_ref"], "key": "facts.distinct.host", "label": "Hosts"},
        {"result_ref": preview["result_ref"], "key": "facts.states.2", "label": "Critical"}]}})
    answer = render_answer(draft, service, scope="turn")
    assert "**Hosts**: 13" in answer and "**Critical**: 5" in answer
    assert "alarm" not in answer and answer.result_refs == (preview["result_ref"],)


async def test_comparison_preserves_columns_and_distinguishes_close_values(environment):
    service = environment[0]
    reference = service.retain_report({"rows": [
        {"host": f"node{i}", "installed": 412316860416, "usable": value}
        for i, value in enumerate((404339134464, 404339142656, 404339183616), 1)],
        "source": "topology", "query_complete": True}, scope="turn")["result_ref"]
    answer = render_answer(AnswerDraft.model_validate({"content": {}, "presentation": {
        "purpose": "comparison", "result_refs": [reference], "columns": [
            {"key": "host", "label": "Host"},
            {"key": "installed", "label": "Installed", "unit": "bytes"},
            {"key": "usable", "label": "Usable", "unit": "bytes"}]}}), service, scope="turn")
    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=72)
    units = [unit for unit in pending.units if unit.row]
    assert len(units) == 3 and all(len(unit.row) == 3 and unit.force_grid for unit in units)
    assert len({unit.row[2] for unit in units}) == 3
    assert all(len(unit.row[2].split()[0].partition(".")[2]) <= 6 for unit in units)
    output = "\n".join(page.text for page in pending.pages(None))
    assert all(text in output for text in ("Installed", "Usable", "384", "node1", "node3"))


async def test_final_comparison_merge_preserves_independently_selected_fact(environment):
    service = environment[0]
    refs = [service.retain_report({"rows": [{"host": str(i), "ram": i}], "query_complete": True},
                                  scope="turn")["result_ref"] for i in range(3)]
    reference = await service.final_view(refs[:2], scope="turn", merge=True, protected_refs=(refs[2],))
    assert len(service.result(reference, scope="turn")["rows"]) == 2
    assert service.result(refs[2], scope="turn")["rows"][0]["ram"] == 2


async def test_final_view_replaces_atomically_and_keeps_parallel_session_budgets(environment):
    service = environment[0]
    service.limits = service.limits.model_copy(update={"max_retained_results": 1})
    service.begin_scope("a")
    service.begin_scope("b")
    refs = {scope: service.retain_report({"rows": [{"n": 1}, {"n": 2}], "query_complete": True},
                                        scope=scope)["result_ref"] for scope in ("a", "b")}
    final = await service.final_view([refs["a"]], scope="a", query="GET result\nLimit: 1")
    assert len(service.result(final, scope="a")["rows"]) == 1
    assert len(service.result(refs["b"], scope="b")["rows"]) == 2
    service.limits = service.limits.model_copy(update={"max_result_bytes": 1024})
    with pytest.raises(QueryError, match="result_bytes_limit"):
        await service.final_view([refs["b"]], scope="b", query="GET result\nLimit: 1")
    assert len(service.result(refs["b"], scope="b")["rows"]) == 2


async def test_archive_io_timeout_does_not_block_answer_path():
    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()

    archive = SelectionArchive(Topology2QuerySettings(session_result_io_timeout_seconds=.01),
                               SimpleNamespace(get=stalled, set=stalled))
    assert await archive.load("session") == {}
    assert not await archive.save("session", {"r": {"rows": []}}, {})


async def test_archive_bounds_expiry_and_redis_failure_do_not_corrupt_results(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("nerdush.memory.selections.time.monotonic", lambda: clock[0])
    limits = Topology2QuerySettings(max_session_results=2, session_result_ttl_seconds=10)
    archive = SelectionArchive(limits)
    for ref in ("a", "b", "c"):
        assert await archive.save("session", {ref: {"rows": [{"n": ref}], "observed_at": "original"}}, {})
    value = await archive.load("session")
    assert list(value["results"]) == ["b", "c"] and value["primary_refs"] == ["c"]
    assert value["results"]["b"]["observed_at"] == "original"
    clock[0] = 111
    assert await archive.load("session") == {}

    async def unavailable(*args, **kwargs):
        raise ConnectionError("offline")

    failed = SelectionArchive(limits, SimpleNamespace(get=unavailable, set=unavailable))
    assert await failed.load("session") == {}
    assert not await failed.save("session", {"r": {"rows": []}}, {})


async def test_archive_byte_limit_checks_utf8_and_rejects_corrupt_rows():
    limits = Topology2QuerySettings(max_session_result_bytes=1024)
    redis = SharedRedis()
    archive = SelectionArchive(limits, redis)
    redis.data[archive.key("session")] = json.dumps({"schema": "nerdush-selection/v1",
        "results": {"r": {"rows": [{"n": "я" * 600}]}}}, ensure_ascii=False)
    assert await archive.load("session") == {}
    assert not await archive.save("session", {"r": {"rows": [{"n": "x" * 1100}]}}, {})
    redis.data[archive.key("session")] = json.dumps({"schema": "nerdush-selection/v1",
        "results": {"r": {"rows": ["invalid"]}}})
    assert await archive.load("session") == {}


async def test_collection_counts_keep_confirmed_matches_and_unknown_separate(environment):
    service = environment[0]
    reference = service.retain_report({"rows": [
        {"host": "a", "disks": [{"type": "nvme"}, {"type": None}, {"type": "sas"}]},
        {"host": "b", "disks": []}, {"host": "c", "disks": None}],
        "query_complete": True}, scope="turn")["result_ref"]
    request = {"operation": "result", "result_ref": reference,
        "query": 'GET result\nColumns: host, count_where(disks, "type = nvme") AS strict, '
                 'count_known_where(disks, "type = nvme") AS confirmed, '
                 'count_unknown_where(disks, "type = nvme") AS unknown'}
    result = await service.query(request, scope="turn")
    full = service.result(result["result_ref"], scope="turn")["rows"]
    assert full == [{"host": "a", "strict": None, "confirmed": 1, "unknown": 1},
                    {"host": "b", "strict": 0, "confirmed": 0, "unknown": 0},
                    {"host": "c", "strict": None, "confirmed": None, "unknown": None}]
    request["query"] = 'GET result\nColumns: host\nFilter: count_known_where(disks, "type = nvme")\t>\t0'
    assert (await service.query(request, scope="turn"))["rows"] == [{"host": "a"}]


@pytest.mark.parametrize("punctuation", [".", ":", ",", "!", "?", ")"])
async def test_identity_match_accepts_sentence_punctuation_without_prefix_matches(environment, punctuation):
    repository = environment[1]
    host = next(iter(environment[2].hosts.values()))
    host.aliases = ("Reader-Alias",)
    result = await repository.find_host_references(f"Check Reader-Alias{punctuation}")
    assert len(result["references"]) == 1 and result["references"][0]["text"] == "Reader-Alias"
    for suffix in (".example.org", "-extra", ":123", "XYZ"):
        assert not (await repository.find_host_references("Check alpha" + suffix))["references"]


@pytest.mark.parametrize("reference", ["OMG", "CPU", "node-1", "192.0.2.1"])
async def test_short_reference_uses_stable_conversation_language(runtime, reference):
    agent = runtime[0]
    agent.nlp_router = SimpleNamespace(detect_language=lambda text: ("en", .99) if " " in text else ("pt", .99))
    state = {"user_text": reference, "request_id": "language",
             "messages": [HumanMessage(content="Check the current infrastructure status")]}
    assert (await agent._detect_language_node(state))["detected_language"] == "en"
    agent.settings.response_language.inherit_short_reference_language = False
    assert (await agent._detect_language_node(state))["detected_language"] == "pt"
