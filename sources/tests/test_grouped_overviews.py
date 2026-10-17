"""Grouped entity overviews through real Cypher, contracts and Telegram delivery."""
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import AsyncMock
import json

import pytest
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from nerdush.agent.answer_contract import validate_answer
from nerdush.presentation.answer import render_answer
from nerdush.telegram.handlers import _continue_reply, _deliver_reply
from nerdush.telegram.paging import PendingReply
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.enrichment_collectors import load_standard
from nerdush.topology2.enrichment_projection import project
from nerdush.topology2.query_common import QueryError
from test_agent_service import runtime as runtime  # noqa: PLC0414
from test_agent_service import ScriptedModel
from test_telegram_paging import environment as telegram_environment


def source_rows():
    """Reproduce the screenshot's three owners and seven recorded devices."""
    return [{"host": host, "pci": "00000000:" + address + ":00.0", "model": None, "vendor": None}
            for host, address in [("agplenus-desktop", "01"), ("agplenus-desktop", "02"),
                ("agplenus-fepmonster", "45"), ("agplenus-fepmonster", "86"),
                ("agplenus-fepmonster", "85"), ("agplenus-fepmonster", "46"), ("gpu-dm", "02")]]


def saved_source(runtime, rows=None):
    """Save complete original data with a much smaller model preview."""
    agent, _, _, graph = runtime
    graph.begin_scope("grouping")
    graph.limits.page_size = 2
    rows = source_rows() if rows is None else rows
    observed = datetime.now(UTC).isoformat()
    reference = graph.retain_report({"rows": rows, "columns": list(rows[0]) if rows else ["host", "pci", "model", "vendor"],
        "source": "fixture", "source_backed": True, "query_complete": True, "source_attempts": ["fixture"],
        "source_observed_at": observed, "collected_at": observed}, scope="grouping")["result_ref"]
    return agent, graph, reference


def grouped_draft(agent, reference, *, keys=None, aggregates=None):
    """Declare owner rows independently of field captions or a question classifier."""
    specification = {"keys": keys or [{"key": "host", "label": "Хост"}], "aggregates": aggregates if aggregates is not None else [
        {"key": "gpus", "label": "Количество GPU", "field": "pci", "operation": "count_distinct"},
        {"key": "models", "label": "Модели GPU", "field": "model", "operation": "collect_distinct"}]}
    return agent.standard.answer_model.model_validate({"content": {"facts": [{"key": "facts.distinct.host",
        "label": "Хостов", "result_ref": reference}]}, "presentation": {"result_refs": [reference],
        "result_groupings": {reference: specification}}})


@pytest.mark.parametrize("duplicate", [False, True])
async def test_owner_counts_use_complete_inputs_and_distinct_local_device_identifiers(runtime, duplicate):
    rows = source_rows()
    if duplicate:
        rows.append(dict(rows[0]))
    agent, graph, reference = saved_source(runtime, rows)
    for adapter in agent.infrastructure_service.adapters.values():
        adapter.read = AsyncMock(side_effect=AssertionError("grouping must not reacquire any source"))
    draft = await agent.infrastructure_service.finalize_answer(grouped_draft(agent, reference), scope="grouping")
    result = graph.result(draft.presentation.result_refs[0], scope="grouping")
    assert result["rows"] == [{"host": "agplenus-desktop", "gpus": 2, "models": []},
                               {"host": "agplenus-fepmonster", "gpus": 4, "models": []},
                               {"host": "gpu-dm", "gpus": 1, "models": []}]
    assert result["facts"]["selected_rows"] == 3 and result["facts"]["input_rows"] == len(rows)
    assert result["facts"]["distinct"]["host"] == 3
    assert result["group_details"]["source"]["rows"] == rows
    assert not draft.presentation.result_groupings
    assert not validate_answer(draft, graph, scope="grouping")
    again = await agent.infrastructure_service.finalize_answer(draft, scope="grouping")
    assert again.presentation.result_refs == draft.presentation.result_refs
    assert result["observations"]["groups"]
    times = {value.get("source_observed_at") for value in result["observations"]["groups"].values() if value.get("source_observed_at")}
    original = result["group_details"]["source"]["observations"]
    assert times == {original["groups"][original["default_evidence_ids"][0]]["source_observed_at"]}
    for adapter in agent.infrastructure_service.adapters.values():
        adapter.read.assert_not_awaited()
    graph.release("grouping")


async def test_owner_overview_switches_to_same_grouped_fields_after_scope_release(runtime):
    agent, graph, reference = saved_source(runtime)
    draft = await agent.infrastructure_service.finalize_answer(grouped_draft(agent, reference), scope="grouping")
    answer = render_answer(draft, graph, scope="grouping", settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration, language="ru")
    graph.release("grouping")
    message, update, context, container, delivery_runtime = telegram_environment()
    await _deliver_reply(update, context=context, container=container, text=answer)
    sent = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "Хостов</b>: 3" in sent
    assert "<pre><code>" in sent and "<blockquote>" not in sent
    grid = sent.partition("<pre><code>")[2].partition("</code></pre>")[0]
    assert all(len(line) <= 64 for line in grid.splitlines())
    assert all(grid.count(host) == 1 for host in {row["host"] for row in source_rows()})
    assert "00000000:" not in sent and "pci" not in grid and "Модели GPU" in grid
    pending = delivery_runtime.pending_reply("telegram:123:0:456")
    assert (pending.total, pending.shown, pending.remaining) == (3, 3, 0) and pending.has_details
    message.reply_text.reset_mock()
    await _continue_reply(update, context, "blocks", token=pending.token)
    details = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "pci:" not in details and "Количество GPU: 4" in details
    assert delivery_runtime.pending_reply("telegram:123:0:456") .complete
    container.agent.respond.assert_not_awaited()


async def test_grouping_works_for_arbitrary_entity_names_and_multiple_dimensions(runtime):
    rows = [{"owner key": "Rack-B", "part`id": "same", "category": "x", "capacity": 0},
            {"owner key": "Rack-A", "part`id": "same", "category": "x", "capacity": 20},
            {"owner key": "Rack-A", "part`id": "next", "category": "y", "capacity": 30}]
    agent, graph, reference = saved_source(runtime, rows)
    draft = grouped_draft(agent, reference, keys=[{"key": "owner key", "label": "Rack"}, {"key": "category", "label": "Category"}],
        aggregates=[{"key": "parts", "field": "part`id", "label": "Parts", "operation": "count_distinct"},
                    {"key": "capacity", "field": "capacity", "label": "Capacity", "operation": "sum"}])
    draft = await agent.infrastructure_service.finalize_answer(draft, scope="grouping")
    result = graph.result(draft.presentation.result_refs[0], scope="grouping")
    assert result["rows"] == [{"owner key": "Rack-A", "category": "x", "parts": 1, "capacity": 20},
        {"owner key": "Rack-A", "category": "y", "parts": 1, "capacity": 30},
        {"owner key": "Rack-B", "category": "x", "parts": 1, "capacity": 0}]
    graph.release("grouping")


@pytest.mark.parametrize("problem", ["unknown_key", "unknown_operand", "duplicate_alias", "empty_keys"])
async def test_invalid_grouping_is_rejected_before_computation(runtime, problem):
    agent, graph, reference = saved_source(runtime)
    draft = grouped_draft(agent, reference)
    specification = draft.presentation.result_groupings[reference]
    if problem == "unknown_key":
        specification.keys[0].key = "invented"
    elif problem == "unknown_operand":
        specification.aggregates[0].field = "invented"
    elif problem == "duplicate_alias":
        specification.aggregates[0].key = "host"
    else:
        specification.keys = []
    before = len(graph.results)
    with pytest.raises(QueryError):
        await agent.infrastructure_service.finalize_answer(draft, scope="grouping")
    assert len(graph.results) == before
    graph.release("grouping")


async def test_full_typed_record_view_groups_and_exposes_archived_details_without_reacquisition(runtime):
    rows = [{"row": {"label": "ProcedureRow0", "key": index, "properties": row}}
            for index, row in enumerate(source_rows())]
    agent, graph, reference = saved_source(runtime, rows)
    draft = await agent.infrastructure_service.finalize_answer(grouped_draft(agent, reference), scope="grouping")
    grouped_ref = draft.presentation.result_refs[0]
    archived = deepcopy(graph.result(grouped_ref, scope="grouping"))
    graph.release("grouping")
    graph.begin_scope("restored")
    graph.inherited_results["restored"] = {grouped_ref: archived}
    result = await agent.infrastructure_service.query("CALL topology.result($reference,{details:true,record_view:true}) YIELD row RETURN row.host AS host,row.pci AS pci ORDER BY host,pci",
        scope="restored", parameters={"reference": grouped_ref})
    assert result["execution_status"] != "failed"
    retained = graph.result(result["result_ref"], scope="restored")
    assert len(retained["rows"]) == 7 and retained["rows"][0]["pci"] == "00000000:01:00.0"
    assert {origin["source_observed_at"] for origin in retained["observations"]["groups"].values()
            if origin.get("source_observed_at")} == {
                origin["source_observed_at"] for origin in archived["group_details"]["source"]["observations"]["groups"].values()
                if origin.get("source_observed_at")}
    graph.release("restored")


@pytest.mark.parametrize("rows", [[], [{"host": None}, {"host": "A"}, {"host": "A"}]])
async def test_distinct_owner_views_keep_null_groups_and_handle_empty_inputs(runtime, rows):
    agent, graph, reference = saved_source(runtime, rows)
    draft = await agent.infrastructure_service.finalize_answer(grouped_draft(agent, reference, aggregates=[]), scope="grouping")
    result = graph.result(draft.presentation.result_refs[0], scope="grouping")
    assert result["rows"] == ([{"host": "A"}, {"host": None}] if rows else [])
    assert sum(map(len, result["group_details"]["members"])) == len(rows)
    graph.release("grouping")


async def test_numeric_group_aggregates_count_rows_and_preserve_null_operands(runtime):
    agent, graph, reference = saved_source(runtime, [{"host": "A", "quantity": 0}, {"host": "A", "quantity": 10},
                                                   {"host": "A", "quantity": None}])
    aggregates = [{"key": operation, "field": "quantity", "operation": operation} for operation in ["sum", "min", "max", "avg"]]
    aggregates.append({"key": "records", "operation": "count_rows"})
    draft = await agent.infrastructure_service.finalize_answer(grouped_draft(agent, reference, aggregates=aggregates), scope="grouping")
    result = graph.result(draft.presentation.result_refs[0], scope="grouping")
    assert result["rows"] == [{"host": "A", "sum": 10, "min": 0, "max": 10, "avg": 5, "records": 3}]
    assert result["coverage"]["fields"] == "partial"
    assert len(result["group_details"]["source"]["rows"]) == 3
    graph.release("grouping")


async def test_disk_model_overview_retains_device_roles_without_counting_the_raid_array(runtime):
    declaration = default_catalogue().declaration
    from pathlib import Path
    standard = load_standard(str(Path(__file__).parents[1] / "YAML/enrichment.yml"), declaration)
    payload = {"ansible_devices": {
        "sda": {"model": "SAMSUNG", "sectors": "1000", "sectorsize": "512",
            "host": "SATA controller: Intel AHCI", "serial": "A",
            "partitions": {"sda1": {"links": {"masters": ["md0"]}}}},
        "sdb": {"model": "SAMSUNG", "sectors": "1000", "sectorsize": "512",
            "host": "SATA controller: Intel AHCI", "serial": "B",
            "partitions": {"sdb1": {"links": {"masters": ["md0"]}}}},
        "sdc": {"model": "Seagate", "sectors": "2000", "sectorsize": "512",
            "host": "Serial Attached SCSI controller: Broadcom SAS38xx", "serial": "C"},
        "nvme0n1": {"model": "Samsung PM9A1", "sectors": "2000", "sectorsize": "512",
            "host": "Non-Volatile memory controller: Samsung NVMe"},
        "md0": {"sectors": "990", "sectorsize": "512", "partitions": {"md0p1": {}}}},
        "ansible_mounts": [{"device": "/dev/md0p1", "mount": "/"}]}
    for index in range(1, 60):
        payload["ansible_devices"][f"sd{index}"] = {
            "model": "Seagate", "sectors": "2000", "sectorsize": "512",
            "host": "Serial Attached SCSI controller: Broadcom SAS38xx", "serial": f"C{index}"}
    branches = project("ansible_facts", payload, standard, declaration, platform="linux",
                       observed_at="2026-10-17T17:40:00+00:00")
    devices = next(branch for branch in branches if branch.path == "hardware.disks")
    assert devices.complete and not devices.issues
    assert devices.value["sda"]["storage_roles"] == ["mdraid:md0"]
    assert devices.value["md0"]["mount_points"] == ["/"]
    assert devices.value["sdc"]["bus"] == "sas" and devices.value["nvme0n1"]["bus"] == "nvme"
    assert not devices.value["sdc"]["storage_roles"]  # ZFS pool presence cannot assign a member.
    rows = [{"disk": name, "model": disk.get("model"), "capacity_bytes": disk["size_bytes"],
             "transport": disk.get("bus", "unknown"), "storage_roles": disk.get("storage_roles", []),
             "mount_points": disk.get("mount_points", []), "serial": disk.get("serial")}
            for name, disk in devices.value.items() if disk["kind"] in {"physical", "unknown"}]
    agent, graph, reference = saved_source(runtime, rows)
    draft = agent.standard.answer_model.model_validate({"content": {}, "presentation": {
        "result_refs": [reference], "result_groupings": {reference: {
            "keys": [{"key": "model"}, {"key": "capacity_bytes", "unit": "bytes", "display_unit": "TB"},
                     {"key": "transport"}],
            "aggregates": [{"key": "number", "operation": "count_rows"}]}}}})
    draft = await agent.infrastructure_service.finalize_answer(draft, scope="grouping")
    result = graph.result(draft.presentation.result_refs[0], scope="grouping")
    assert len(rows) == 63 and len(result["rows"]) == 3
    assert next(row for row in result["rows"] if row["model"] == "SAMSUNG")["number"] == 2
    assert next(row for row in result["rows"] if row["model"] == "Seagate")["number"] == 60
    assert sum(row["number"] for row in result["rows"]) == 63
    assert len(result["group_details"]["source"]["rows"]) == 63
    assert not validate_answer(draft, graph, scope="grouping")
    answer = render_answer(draft, graph, scope="grouping", settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration)
    assert any("sda" in str(table.detail_rows) and "mdraid:md0" in str(table.detail_rows)
               for table in answer.tables)
    pending = PendingReply.parse(answer, chunk_size=3900, page_rows=10, width_chars=64)
    assert pending.total == 3 and pending.has_details
    graph.release("grouping")


async def test_group_pages_and_view_switch_keep_owner_cursor_and_grouped_fields(runtime):
    rows = [{"host": f"host-{index:02d}", "pci": f"component-{index:02d}-{part}", "model": None}
            for index in range(23) for part in range(2)]
    agent, graph, reference = saved_source(runtime, rows)
    draft = await agent.infrastructure_service.finalize_answer(grouped_draft(agent, reference), scope="grouping")
    answer = render_answer(draft, graph, scope="grouping", settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration)
    graph.release("grouping")
    message, update, context, container, delivery_runtime = telegram_environment()
    await _deliver_reply(update, context=context, container=container, text=answer)
    pending = delivery_runtime.pending_reply("telegram:123:0:456")
    assert (pending.total, pending.shown, pending.remaining) == (23, 10, 13)
    message.reply_text.reset_mock()
    await _continue_reply(update, context, "blocks", token=pending.token)
    first_details = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "host-09" in first_details and "host-10" not in first_details
    assert "component-" not in first_details
    assert pending.shown == 10
    message.reply_text.reset_mock()
    await _continue_reply(update, context, "next")
    next_details = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "host-19" in next_details and "host-20" not in next_details
    assert "component-" not in next_details
    assert pending.shown == 20
    await _continue_reply(update, context, "all")
    assert delivery_runtime.pending_reply("telegram:123:0:456") .complete
    container.agent.respond.assert_not_awaited()


class GroupingModel(ScriptedModel):
    """Exercise the actual terminal contract, optionally repairing an invalid operand."""
    invalid_first: bool = False

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        evidence = next((message for message in reversed(messages)
                         if isinstance(message, ToolMessage) and message.name == "query_infrastructure"), None)
        if evidence is None:
            return super()._generate(messages, stop, run_manager, **kwargs)
        self._seen.append(list(messages))
        repaired = any(isinstance(message, HumanMessage) and "final answer contract failed" in str(message.content)
                       for message in messages)
        reference = json.loads(evidence.content)["result_ref"]
        draft = {"content": {}, "presentation": {"result_refs": [reference], "result_groupings": {reference: {
            "keys": [{"key": "host", "label": "Host"}], "aggregates": [{"key": "devices", "label": "Devices",
                "operation": "count_distinct", "field": "invented" if self.invalid_first and not repaired else "pci"}]}}}}
        return ChatResult(generations=[ChatGeneration(message=self._final_message(draft))])


@pytest.mark.parametrize("repair", [False, True])
async def test_real_agent_materializes_owner_rows_before_validation_and_preserves_details(runtime, repair):
    from nerdush.topology2.records import Gpu
    agent, _, _, graph = runtime
    hosts = sorted(agent.topology2.snapshot.hosts.values(), key=lambda host: host.name)
    hosts[0].hardware.gpus = {key: Gpu(pci_address=key) for key in ["device-A", "device-B"]}
    hosts[1].hardware.gpus = {"device-A": Gpu(pci_address="device-A")}
    model = GroupingModel(query=True, invalid_first=repair, query_plan={"query":
        "MATCH (h:Host)-[:HAS_GPU]->(g:Gpu) RETURN h.name AS host,g.pci_address AS pci ORDER BY host,pci"})
    agent.models.instance = model
    agent._agents.clear()
    answer = await agent.respond("group-agent", "Show an overview of hosts with GPUs", request_id="group-agent")
    assert sum(table.rows for table in answer.tables) == 2
    assert len(model._seen) == (3 if repair else 2)
    assert answer.tables[0].detail_rows and sum(map(len, answer.tables[0].detail_rows)) == 3
    assert "pci" not in answer and "Devices" in answer
    summary = agent.request_timings.thread_summary("group-agent")["last_answer_contract"]
    assert summary["completion_status"] == ("repaired" if repair else "valid")
    assert summary["rendered_rows"] == 2 and summary["answer_repairs"] == int(repair)
    assert not graph.results


def test_header_wrapping_keeps_short_rows_as_a_phone_width_grid_and_is_configurable():
    from nerdush.presentation.delivery import DeliveryPolicy
    text = "| Host | Number of components |\n|---|---|\n| agplenus-fepmonster | 4 |\n| gpu-dm | 1 |"
    reply = PendingReply.parse(text, chunk_size=4000, page_rows=10, width_chars=32)
    output = "\n".join(page.text for page in reply.pages(None))
    grid = output.partition("```text\n")[2].partition("\n```")[0]
    assert "agplenus-fepmonster 4" in grid.splitlines()
    assert all(len(line) <= 32 for line in grid.splitlines())
    assert "Number of components" in output
    disabled = PendingReply.parse(text, chunk_size=4000, page_rows=10, width_chars=32,
                                  delivery_policy=DeliveryPolicy(compact_table_wrap_headers=False))
    assert "agplenus-fepmonster" in "\n".join(page.text for page in disabled.pages(None))



@pytest.mark.parametrize("key", ["facts.distinct.host", "facts.input.distinct.host"])
async def test_grouped_fact_input_prefix_is_idempotent(runtime, key):
    agent, graph, reference = saved_source(runtime)
    draft = grouped_draft(agent, reference)
    draft.content.facts[0].key = key
    result = await agent.infrastructure_service.finalize_answer(draft, scope="grouping")
    assert result.content.facts[0].key == "facts.input.distinct.host"
    assert not validate_answer(result, graph, scope="grouping")
    graph.release("grouping")


async def test_column_tooltip_survives_transport_grouping_and_scope_release(runtime):
    agent, graph, reference = saved_source(runtime)
    draft = grouped_draft(agent, reference)
    draft.presentation.result_groupings[reference].aggregates[0].tooltip = "Distinct reported identifiers within this host."
    transported = agent.standard.decode_answer_transport(agent.standard.encode_answer_transport(draft.model_dump()))
    grouped = await agent.infrastructure_service.finalize_answer(transported, scope="grouping")
    answer = render_answer(grouped, graph, scope="grouping", settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration, language="en")
    graph.release("grouping")
    assert answer.tables[0].column_tooltips[1] == "Distinct reported identifiers within this host."
    retained = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=64)
    unit = next(unit for unit in retained.units if unit.row is not None)
    assert unit.column_tooltips == answer.tables[0].column_tooltips
    assert retained.hint_text(unit.table_id, 1).endswith("Distinct reported identifiers within this host.")
