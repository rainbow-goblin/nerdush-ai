"""Replay the 1.0.91 delivery incident through the active query/answer paths."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import ToolMessage
from pydantic import ValidationError
from test_agent_service import runtime as runtime  # noqa: PLC0414
from test_answer_contract import fleet

from nerdush.presentation.answer import render_answer
from nerdush.telegram.paging import PendingReply
from nerdush.topology2.schema import Declaration, SchemaError


async def test_explicit_field_coverage_uses_all_78_retained_rows(runtime):
    agent, model, _ = fleet(runtime)
    agent.settings.e0.presentation.message_formats.table_rendering.field_coverage = "always"
    agent.nlp_router = SimpleNamespace(detect_language=lambda _: ("ru", 1.0),
        route=AsyncMock(return_value=SimpleNamespace(as_dict=dict)))
    for index, host in enumerate(agent.topology2.snapshot.hosts.values()):
        if index < 8:
            host.machine_type = "unknown"
    answer = await agent.respond("inventory:78", "Сделай алфавитную таблицу хостов с типом и IP", request_id="inventory-78")
    assert all(f"host-{index:02d}" in answer for index in range(78))
    assert sum(table.rows for table in answer.tables) == 78
    assert "Физический / виртуальный: не определено в 8 из 78 записей." in answer
    assert "Тип устройства: не указано в 4 из 78 записей." in answer
    assert "IP-адрес: не указано в 1 из 78 записей." in answer
    assert "Физический" in answer and "Виртуальный" in answer
    assert agent.settings.e0.presentation.message_formats.unknown_value in answer
    for internal in ("coverage /", "matched_field_counts", "aggregate_operands", "device_type", "предварительном просмотре"):
        assert internal not in answer
    assert "давность исходных наблюдений неизвестна" not in answer
    payload = json.loads(next(message.content for message in model._seen[1]
                             if isinstance(message, ToolMessage) and message.name == "query_infrastructure"))
    assert payload["execution_status"] == "complete"
    assert payload["coverage"]["objects"] == "complete" and payload["coverage"]["fields"] == "partial"
    assert payload["coverage"]["field_counts"]["machine_type"] == {
        "known": 70, "unknown": 8, "present": 78, "missing": 0, "uncertain": 8}
    assert payload["facts"]["known"]["machine_type"] == 70
    assert payload["preview"]["returned_rows"] == 50 and payload["preview"]["total_rows"] == 78
    assert len(model._seen) == 2


async def test_recorded_preview_caveat_is_rejected_and_repaired_without_a_source_reread(runtime, monkeypatch):
    agent, model, _ = fleet(runtime)
    bad = "В выборке 78 хостов, но в предварительном просмотре доступны только 50. Чтобы выдать полную таблицу, нужно отобразить сохранённый полный результат, а не ограничиваться видимыми строками."
    original = type(model)._final_message
    def final_message(self, draft):
        message = original(self, draft)
        if len(self._seen) == 2:
            message.tool_calls[0]["args"]["content"]["caveats"] = [bad]
        return message
    monkeypatch.setattr(type(model), "_final_message", final_message)
    agent.infrastructure_service.query = AsyncMock(wraps=agent.infrastructure_service.query)
    answer = await agent.respond("inventory:repair", "Сделай таблицу хостов", request_id="inventory-repair")
    assert bad not in answer and sum(table.rows for table in answer.tables) == 78
    assert len(model._seen) == 3 and agent.infrastructure_service.query.await_count == 1
    assert agent.request_timings.thread_summary("inventory:repair")["last_answer_contract"]["completion_status"] == "repaired"


def test_model_cannot_author_runtime_notices_but_internal_compatibility_retains_them(runtime):
    agent, _, _, _ = runtime
    standard = agent.standard
    wire = standard.encode_answer_transport({"content": {"paragraphs": ["Answer"], "caveats": ["Runtime note"]}})
    assert "caveats" not in wire["content"]
    assert standard.answer_model.model_validate({"content": {"caveats": ["Runtime note"]}}).content.caveats == ["Runtime note"]
    wire["content"]["caveats"] = ["Model note"]
    with pytest.raises(ValidationError):
        standard.decode_answer_transport(wire)


def test_model_catalogue_publishes_schema_uncertainty(runtime):
    _, _, _, graph = runtime
    catalogue = graph.schema.model_catalogue()
    assert "machine_type:enum[physical|virtual|unknown]{uncertain:unknown}" in catalogue


@pytest.mark.parametrize("reply", [
    "The query could not be completed.",
    "Requested diagnostic: unknown_field: Host.type; inspect the declared Host fields.",
])
async def test_failed_query_stays_in_tool_evidence_without_automatic_answer_notice(runtime, reply):
    agent, model, _, _ = runtime
    model.query = True
    model.query_plan = {"query": "MATCH (h:Host) RETURN h.type"}
    model.plain_reply = reply
    answer = await agent.respond("inventory:failed", "Show a host table", request_id="inventory-failed")
    assert answer == model.plain_reply
    envelope = json.loads(next(message.content for message in model._seen[1]
                              if isinstance(message, ToolMessage) and message.name == "query_infrastructure"))
    assert envelope["execution_status"] == "failed"
    assert any("unknown_field: Host.type" in issue.get("message", "") for issue in envelope["issues"])
    assert not answer.tables and len(model._seen) == 2
    assert agent.request_timings.thread_summary("inventory:failed")["last_answer_contract"]["completion_status"] == "valid"


@pytest.mark.parametrize("language,physical,virtual", [
    ("ru", "Физический", "Виртуальный"),
    ("en", "Physical", "Virtual"),
    ("he", "פיזי", "וירטואלי"),
    ("es", "Físico", "Virtual"),
    ("pt", "Físico", "Virtual"),
])
async def test_schema_semantics_and_localization_survive_aliases_and_saved_transformations(runtime, language, physical, virtual):
    agent, _, _, graph = runtime
    for host, value in zip(agent.topology2.snapshot.hosts.values(), ["physical", "virtual", "unknown"], strict=True):
        host.machine_type = value
    graph.begin_scope("local")
    first = await agent.infrastructure_service.query("MATCH (h:Host) RETURN h.name AS host,h.machine_type AS placement ORDER BY host", scope="local")
    second = await agent.infrastructure_service.query("CALL topology.result($ref) YIELD row RETURN row.host AS host,row.placement AS category ORDER BY host",
        parameters={"ref": first["result_ref"]}, scope="local")
    full = graph.result(second["result_ref"], scope="local")
    before = deepcopy(full)
    assert full["execution_status"] == "complete"
    assert full["coverage"]["field_counts"]["category"]["known"] == 2
    assert full["coverage"]["field_counts"]["category"]["uncertain"] == 1
    draft = agent.standard.answer_model.model_validate({"presentation": {"kind": "table", "result_refs": [second["result_ref"]]}})
    answer = render_answer(draft, graph, scope="local", language=language,
                          settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration)
    pending = PendingReply.parse(answer, chunk_size=4096, page_rows=10, width_chars=64,
                                language=language, formats=agent.settings.e0.presentation.message_formats)
    # Declared uncertain enum values use the configured missing-value marker;
    # known values remain localized and the saved raw enum remains unchanged.
    assert [unit.row[-1] for unit in pending.units if unit.row is not None] == [
        physical, virtual, agent.settings.e0.presentation.message_formats.unknown_value]
    assert full == before
    assert [row["category"] for row in full["rows"]] == ["physical", "virtual", "unknown"]


async def test_ordinary_unknown_string_is_not_a_classification_gap(runtime):
    agent, _, _, graph = runtime
    graph.begin_scope("literal")
    result = await agent.infrastructure_service.query("RETURN 'unknown' AS value", scope="literal")
    assert result["coverage"]["fields"] == "complete"
    assert result["coverage"]["field_counts"]["value"]["known"] == 1


@pytest.mark.parametrize("spec", [
    {"type": "str", "unknown_values": [0]},
    {"type": "enum", "values": ["physical"], "unknown_values": ["unknown"]},
])
def test_uncertainty_policy_must_match_declared_scalar_type_and_enum_values(spec):
    with pytest.raises(SchemaError, match="unknown_values"):
        Declaration({"scalars": ["str"], "kinds": {"Record": {"fields": {"value": spec}}}})


def test_string_uncertainty_is_explicit_and_type_checked():
    declaration = Declaration({"scalars": ["str"], "kinds": {"Record": {"fields": {
        "value": {"type": "str", "unknown_values": [""]}}}}})
    assert declaration.kinds["Record"]["fields"]["value"]["unknown_values"] == [""]


async def test_full_coverage_metadata_is_configurable_without_changing_retained_results(runtime):
    agent, _, _, graph = runtime
    graph.begin_scope("diagnostic")
    result = await agent.infrastructure_service.query("MATCH (h:Host) RETURN h.device_type AS device_type", scope="diagnostic")
    before = deepcopy(graph.result(result["result_ref"], scope="diagnostic"))
    draft = agent.standard.answer_model.model_validate({"presentation": {
        "kind": "table", "purpose": "details", "result_refs": [result["result_ref"]]}})
    agent.settings.e0.presentation.message_formats.table_rendering.coverage_detail = "full"
    answer = render_answer(draft, graph, scope="diagnostic", language="ru",
                          settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration)
    assert "coverage / field_counts" in answer
    assert graph.result(result["result_ref"], scope="diagnostic") == before


async def test_inherited_unknown_predicate_coverage_does_not_claim_zero_unknown_evaluations(runtime):
    agent, _, _, graph = runtime
    graph.begin_scope("inherited")
    result = await agent.infrastructure_service.query("RETURN 1 AS value", scope="inherited")
    retained = deepcopy(graph.result(result["result_ref"], scope="inherited"))
    retained["coverage"].update(predicates="unknown", unknown_filters=0)
    retained["execution_status"] = "partial"
    draft = agent.standard.answer_model.model_validate({"presentation": {"result_refs": [result["result_ref"]]}})
    answer = render_answer(draft, SimpleNamespace(result=lambda *args, **kwargs: retained),
                          scope="inherited", language="ru", settings=agent.settings.e0.presentation,
                          declaration=agent.settings.e0_declaration)
    assert "Полноту проверки условий подтвердить не удалось." in answer
    assert "Полное выполнение запроса не подтверждено." in answer
    assert "Неопределённые проверки условий: 0" not in answer


async def test_completed_query_preserves_issues_and_only_displays_diagnostics_in_details(runtime):
    agent, _, _, graph = runtime
    graph.begin_scope("source-issue")
    result = await agent.infrastructure_service.query("RETURN 1 AS value", scope="source-issue")
    retained = deepcopy(graph.result(result["result_ref"], scope="source-issue"))
    retained["issues"] = [{"source": "ansible_facts", "code": "retained_source_failure", "message": "Source timeout"}]
    draft = agent.standard.answer_model.model_validate({"presentation": {"result_refs": [result["result_ref"]]}})
    answer = render_answer(draft, SimpleNamespace(result=lambda *args, **kwargs: retained),
                          scope="source-issue", language="en", settings=agent.settings.e0.presentation,
                          declaration=agent.settings.e0_declaration)
    assert "ansible_facts: Source timeout" not in answer
    assert "Complete query execution could not be confirmed" not in answer
    draft.presentation.purpose = "details"
    answer = render_answer(draft, SimpleNamespace(result=lambda *args, **kwargs: retained),
                          scope="source-issue", language="en", settings=agent.settings.e0.presentation,
                          declaration=agent.settings.e0_declaration)
    assert "ansible_facts: Source timeout" in answer
