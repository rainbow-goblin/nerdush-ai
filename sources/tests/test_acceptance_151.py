"""Regressions from the 25-question acceptance run and Telegram screenshots."""

import json
from datetime import UTC, datetime, timedelta
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from nerdush.agent.answer_contract import selection_catalog
from nerdush.agent.service import AgentService
from nerdush.observations.adapters import normalize_result
from nerdush.observations.records import ObservationSettings
from nerdush.presentation.answer import fact_value, scalar_fact_paths
from nerdush.presentation.delivery import RenderedAnswer, TablePolicy
from nerdush.presentation.observations import observation_notes
from nerdush.telegram.handlers import _send_pending_batch
from nerdush.telegram.paging import PendingReply
from test_agent_service import Models, ScriptedModel, runtime as runtime
from test_presentation_profiles import draft_for, render, runtime as _profile_fixture
from test_telegram_paging import environment as telegram_environment


@pytest.fixture
def profile_runtime(monkeypatch):
    return _profile_fixture.__wrapped__(monkeypatch)


def old_checks(count=56):
    when = datetime.now(UTC) - timedelta(hours=2)
    return normalize_result({"source": "livestatus", "query_complete": True,
        "rows": [{"host": f"node-{i:02}", "check": "agent", "last_check": when.timestamp()}
                 for i in range(count)]},
        ObservationSettings(freshness_max_age_seconds={"livestatus": 60}))


def test_scalar_catalog_names_real_paths_without_turning_multirow_fields_into_facts():
    result = {"facts": {"selected_rows": 165, "input": {"selected_rows": 200}},
              "rows": [{"host": "a"}, {"host": "b"}]}
    paths = scalar_fact_paths(result)
    assert paths == ["facts.selected_rows", "facts.input.selected_rows"]
    assert [fact_value(result, path) for path in paths] == [165, 200]
    assert "selected_rows" not in paths and "host" not in paths
    result["rows"] = [{"check.count": 0, "items": [1, 2], "unknown": None}]
    assert {"check.count", "unknown"} <= set(scalar_fact_paths(result))
    assert "items" not in scalar_fact_paths(result)


class FactPathModel(ScriptedModel):
    """Choose one table, then obtain an unrelated result and misname a fact."""

    include_rows: bool = True
    correct_on_repair: bool = False

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._seen.append(list(messages))
        tools = [m for m in messages if isinstance(m, ToolMessage) and m.name == "query_infrastructure"]
        if len(tools) < 2:
            query = ("MATCH (h:Host) RETURN h.name AS host ORDER BY host" if not tools else
                     "MATCH (h:Host) WHERE h.name='alpha' RETURN h.hardware.memory.usable_bytes AS ram")
            message = AIMessage(content="", tool_calls=[{"name": "query_infrastructure", "id": f"q{len(tools)}",
                                                       "args": {"query": query}}])
        else:
            ref = json.loads(tools[0].content)["result_ref"]
            repaired = any(m.additional_kwargs.get("nerdush_context") == "answer_repair" for m in messages)
            key = "selected_rows"
            if repaired and self.correct_on_repair:
                catalog = next(m.content for m in reversed(messages)
                               if m.additional_kwargs.get("nerdush_context") == "answer_repair")
                assert '"scalar_paths"' in catalog and "facts.selected_rows" in catalog
                key = "facts.selected_rows"
            message = self._final_message({"content": {"paragraphs": ["Selected observations."],
                "facts": [{"result_ref": ref, "key": key, "label": "Selected records"}]},
                "presentation": {"kind": "table", "result_refs": [ref], "include_rows": self.include_rows}})
        return ChatResult(generations=[ChatGeneration(message=message)])


@pytest.mark.parametrize("correct_on_repair,status", [(True, "repaired"), (False, "partial")])
async def test_bad_count_path_does_not_discard_the_models_valid_selected_table(runtime, correct_on_repair, status):
    original, _, sessions, graph = runtime
    model = FactPathModel(correct_on_repair=correct_on_repair)
    agent = AgentService(settings=original.settings, models=Models(model), sessions=sessions,
        tools=original.tools, topology2=original.topology2, query_service=graph,
        infrastructure_service=original.infrastructure_service)
    answer = await agent.respond("fact-recovery", "Show the selected observations", request_id="fact-recovery")
    assert all(name in answer for name in ["alpha", "beta", "gamma"])
    assert sum(table.rows for table in answer.tables) == 3
    assert len(answer.result_refs) == 1
    assert "A usable answer could not" not in answer
    summary = agent.request_timings.thread_summary("fact-recovery")["last_answer_contract"]
    assert summary["completion_status"] == status
    plain = answer.replace("**", "")
    assert "Selected records: 3" in plain if correct_on_repair else "Selected records: value unavailable." in plain
    if not correct_on_repair:
        assert "topology2:" not in answer and "selected_rows" not in answer


async def test_invalid_fact_without_an_explicit_table_selection_does_not_attach_other_data(runtime):
    original, _, sessions, graph = runtime
    model = FactPathModel(include_rows=False)
    agent = AgentService(settings=original.settings, models=Models(model), sessions=sessions,
        tools=original.tools, topology2=original.topology2, query_service=graph,
        infrastructure_service=original.infrastructure_service)
    answer = await agent.respond("fact-only", "Give the selected scalar", request_id="fact-only")
    assert not answer.tables and not answer.result_refs
    assert "A usable answer could not" in answer


def test_repair_catalog_exposes_canonical_count_paths(profile_runtime):
    agent, _, _, graph = profile_runtime
    result = graph.retain_report({"rows": [{"host": "a"}, {"host": "b"}], "query_complete": True}, scope="paths")
    catalog = selection_catalog(graph, "paths")
    item = next(item for item in catalog if item["result_ref"] == result["result_ref"])
    assert "facts.selected_rows" in item["scalar_paths"]
    assert item["rows"] == item["facts"]["selected_rows"] == 2


def test_many_stale_targets_form_one_source_notice_but_diagnosis_retains_targets(profile_runtime):
    formats = profile_runtime[0].settings.e0.presentation.message_formats
    result = old_checks()
    ordinary = observation_notes(result, formats, "en")
    detail = observation_notes(result, formats, "en", diagnosis=True)
    assert len(ordinary) == 1 and ordinary[0].startswith("livestatus:")
    assert "node-" not in ordinary[0]
    assert len(detail) == 56 and all("node-" in note for note in detail)


@pytest.mark.parametrize("purpose,targets", [("list", False), ("diagnosis", True), ("details", True)])
def test_paging_keeps_explicit_diagnosis_when_reassessing_freshness(profile_runtime, purpose, targets):
    formats = profile_runtime[0].settings.e0.presentation.message_formats
    result = old_checks(2)
    answer = RenderedAnswer("| Value |\n|---|\n| 1 |", observation_contexts=[result], presentation={"purpose": purpose})
    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=80, formats=formats)
    pending.prepare_observation_updates()
    assert ("node-00" in "\n".join(pending.observation_fragments)) == targets


async def test_telegram_sends_requested_rows_before_the_stale_source_summary(profile_runtime):
    formats = profile_runtime[0].settings.e0.presentation.message_formats
    result = old_checks()
    table = "| Host | Check |\n|---|---|\n" + "\n".join(f"| node-{i:02} | agent |" for i in range(56))
    answer = RenderedAnswer(table, observation_contexts=[result])
    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=80, formats=formats)
    pending.view_mode = "table"
    message, update, *_ = telegram_environment()
    await _send_pending_batch(update, pending, 10, 30)
    texts = [call.args[0] for call in message.reply_text.await_args_list]
    assert pending.shown == 10
    assert "node-00" in texts[0]
    assert len([text for text in texts if "stale observations" in text]) == 1
    assert "stale observations" in texts[-1]
    assert not pending.observation_fragments


@pytest.mark.parametrize("preserve", [False, True])
def test_interleaved_owners_keep_rows_and_disclosures_in_complete_groups(preserve):
    rows = [[provider, f"n{i}.example", f"192.0.2.{i}"] for i in range(1, 4) for provider in ["pf01", "pf02"]]
    text = "| Host | Name | Address |\n|---|---|---|\n" + "\n".join("| " + " | ".join(row) + " |" for row in rows)
    answer = RenderedAnswer(text, tables=[TablePolicy(headers=("Host", "Name", "Address"), rows=6,
        owner_column=0, title="Configured records", preserve_columns=preserve,
        detail_headers=("Record",), detail_rows=tuple(((str(i),),) for i in range(6)))])
    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=80)
    pending.view_mode = "table"
    pages = pending.pages(6)
    tables = [block for page in pages for block in (page.rich_message or {}).get("blocks", []) if block["type"] == "table"]
    assert [len(table["cells"]) - 1 for table in tables] == ([6] if preserve else [3, 3])
    assert [unit.row_index for unit in pending.units] == ([1, 2, 3, 4, 5, 6] if preserve else [1, 3, 5, 2, 4, 6])
    assert all(unit.detail_rows == ((str(unit.row_index - 1),),) for unit in pending.units)
    assert sorted(unit.row for unit in pending.units) == sorted(rows)


def test_configured_dns_comparison_keeps_providers_in_one_table(profile_runtime):
    agent, _, _, graph = profile_runtime
    rows = [{"name": "alias.example", "ip": "192.0.2.1", "providers": ["pf01", "pf02"]},
            {"name": "node.example", "ip": "192.0.2.1", "providers": ["pf01", "pf02"]},
            {"name": "node.example", "ip": "192.0.2.2", "providers": ["pf02"]}]
    draft, ref = draft_for(agent, graph, rows, "configured_dns_comparison",
                          {"dns_name": "name", "address": "ip", "providers": "providers"})
    answer = render(agent, graph, draft)
    assert answer.tables[0].headers == ("Name", "Address", "Providers")
    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=80,
                                 formats=agent.settings.e0.presentation.message_formats)
    pending.view_mode = "table"
    tables = [block for page in pending.pages(10) for block in (page.rich_message or {}).get("blocks", [])
              if block["type"] == "table"]
    assert len(tables) == 1 and len(tables[0]["cells"]) == 4
    assert all(unit.shared_host is None for unit in pending.units)
    assert graph.result(ref, scope="profiles")["rows"] == rows


async def test_flag_counts_use_all_retained_rows_and_preserve_unknown_flags(profile_runtime):
    agent, _, _, graph = profile_runtime
    graph.limits.page_size = 5
    rows = [{"name": f"node-{i}", "active_checks_enabled": None if i >= 73 else int(i >= 20),
             "accept_passive_checks": int(i < 60)} for i in range(75)]
    preview = graph.retain_report({"rows": rows, "query_complete": True}, scope="flags")
    assert len(preview["rows"]) == 5
    query = """CALL topology.result($ref) YIELD row
        RETURN count(CASE WHEN row.active_checks_enabled=0 THEN 1 END) AS active_disabled,
        count(CASE WHEN row.accept_passive_checks=1 THEN 1 END) AS passive_enabled,
        count(CASE WHEN row.active_checks_enabled IS NULL THEN 1 END) AS active_unknown"""
    result = await agent.infrastructure_service.query(query, parameters={"ref": preview["result_ref"]}, scope="flags")
    assert result["rows"] == [{"active_disabled": 20, "passive_enabled": 60, "active_unknown": 2}]
    assert graph.result(preview["result_ref"], scope="flags")["rows"] == rows


async def test_power_supply_selection_does_not_count_airflow_as_physical_components(profile_runtime):
    from nerdush.topology2.records import EnvironmentObservation

    agent, _, _, graph = profile_runtime
    host = next(iter(agent.topology2.snapshot.hosts.values()))
    host.hardware.environment = [EnvironmentObservation(name=f"Power Supply {i}", category="Power", status="OK")
                                 for i in range(4)] + [
        EnvironmentObservation(name=f"Power Supply {i} Airflow", category="Power", status="OK", comment="Front to back")
        for i in range(2)]
    base = "MATCH (h:Host)-[:HAS_HARDWARE]->(hw:Hardware) WHERE h.name=$host UNWIND hw.environment AS e "
    supply = await agent.infrastructure_service.query(base + "WHERE e.category='Power' AND NOT toLower(e.name) CONTAINS 'airflow' "
        "RETURN e.name AS component,e.status AS status ORDER BY component", parameters={"host": host.name}, scope="psu")
    flow = await agent.infrastructure_service.query(base + "WHERE toLower(e.name) CONTAINS 'airflow' "
        "RETURN e.name AS observation,e.comment AS airflow ORDER BY observation", parameters={"host": host.name}, scope="psu")
    assert len(graph.result(supply["result_ref"], scope="psu")["rows"]) == 4
    assert len(graph.result(flow["result_ref"], scope="psu")["rows"]) == 2
    assert all("Airflow" not in row["component"] for row in supply["rows"])
