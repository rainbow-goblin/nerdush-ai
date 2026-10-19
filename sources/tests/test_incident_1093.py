"""Replay the 1.0.92 incidents through query, shared contract and Telegram delivery."""

from copy import deepcopy
import json
from unittest.mock import AsyncMock

import pytest

from nerdush.agent.answer_contract import selection_catalog, validate_answer
from nerdush.presentation.answer import fact_value, render_answer
from nerdush.presentation.overview import overview_projection, validate_record_overviews
from nerdush.telegram.handlers import _deliver_reply
from nerdush.telegram.paging import PendingReply
from nerdush.topology2.cypher_graph import GraphSchema, GraphView
from nerdush.topology2.merge import reindex
from nerdush.topology2.query_common import QueryError, WorkBudget
from nerdush.topology2.records import LldpNeighbor, Memory, MonitoringTarget, Os, Port

from test_agent_service import runtime as runtime  # noqa: PLC0414
from test_answer_contract import fleet
from test_cypher import evaluate
from test_telegram_paging import environment as telegram_environment
from test_topology2_query import environment as environment  # noqa: PLC0414


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("query,expected", [
    ("MATCH (m:MonitoringTarget) RETURN count(*) AS count", [{"count": 2}]),
    ("MATCH (m:MonitoringTarget) RETURN count(m) AS count", [{"count": 2}]),
    ("MATCH (m:MonitoringTarget) RETURN m.name AS name ORDER BY name", [{"name": "alpha"}, {"name": "ping"}]),
    ("MATCH (h:Host) RETURN 'assets' AS population,count(*) AS count UNION ALL MATCH (m:MonitoringTarget) RETURN 'targets' AS population,count(*) AS count",
     [{"population": "assets", "count": 3}, {"population": "targets", "count": 2}]),
    ("MATCH (m:MonitoringTarget) MATCH (s:Snapshot) UNWIND s.monitoring_targets AS n WITH m,n WHERE m=n RETURN count(*) AS count", [{"count": 2}]),
])
def test_monitoring_population_queries_and_identity_work_with_real_indexes(environment, indexed, query, expected):
    snapshot = environment[2]
    # Equal names across populations must neither collide nor require Host.asset.
    snapshot.monitoring_targets["alpha"] = MonitoringTarget(name="alpha", criticality="normal")
    if indexed:
        reindex(snapshot)
    result = evaluate(environment, query)
    assert result["rows"] == expected
    assert result["coverage"]["objects"] == "complete"


@pytest.mark.parametrize("indexed", [False, True])
def test_monitoring_empty_population_is_zero_and_asset_remains_undeclared(environment, indexed):
    snapshot = environment[2]
    snapshot.monitoring_targets.clear()
    if indexed:
        reindex(snapshot)
    assert evaluate(environment, "MATCH (m:MonitoringTarget) RETURN count(*) AS count")["rows"] == [{"count": 0}]
    with pytest.raises(QueryError, match="unknown_field: MonitoringTarget.asset"):
        evaluate(environment, "MATCH (m:MonitoringTarget) RETURN m.asset")


def test_internal_owner_identity_does_not_read_record_fields(environment):
    graph, _, snapshot, *_ = environment
    view = GraphView(snapshot, GraphSchema(graph.schema), WorkBudget(graph.limits))
    class OpaqueOwner:
        def __getattribute__(self, name):
            raise AssertionError("Internal identity must not read " + name)
    a, b = OpaqueOwner(), OpaqueOwner()
    first = view.node("Port", object(), (), path="hardware.ports.eth0", host=a)
    assert view.node("Port", object(), (), path=first.path, host=a) is first
    assert view.node("Port", object(), (), path=first.path, host=b) is not first


@pytest.mark.parametrize("indexed", [False, True])
def test_monitoring_child_identity_matches_index_scans_and_declared_relationships(environment, indexed):
    snapshot = environment[2]
    snapshot.monitoring_targets["ping"].hardware.ports["eth0"] = Port(name="shared-name")
    next(iter(snapshot.hosts.values())).hardware.ports["eth0"] = Port(name="shared-name")
    if indexed:
        reindex(snapshot)
    result = evaluate(environment, "MATCH (p:Port) MATCH (m:MonitoringTarget)-[:HAS_HARDWARE]->(:Hardware)-[:HAS_PORTS]->(q:Port) WHERE p=q RETURN count(*) AS count")
    assert result["rows"] == [{"count": 1}]


@pytest.mark.parametrize("rows,key,expected", [
    ([{"count": 78}], "count", 78),
    ([{"count": None}], "count", None),
    ([{"ram.bytes": {"decimal": "1024.5"}}], "ram.bytes", {"decimal": "1024.5"}),
    ([{"count": 78}], "rows.0.count", 78),
    ([{"facts.selected_rows": 99}], "facts.selected_rows", 1),
])
def test_singleton_fact_aliases_preserve_exact_values_and_metadata_precedence(rows, key, expected):
    assert fact_value({"rows": rows, "facts": {"selected_rows": 1}}, key) == expected


@pytest.mark.parametrize("rows", [[{"count": 1}, {"count": 2}], [], [{"count": {"nested": 1}}]])
def test_fact_aliases_reject_ambiguous_and_complex_values(rows):
    with pytest.raises((KeyError, QueryError)):
        fact_value({"rows": rows}, "count")


async def selections(runtime):
    agent, _, _, graph = runtime
    graph.begin_scope("incident")
    service = agent.infrastructure_service
    first = await service.query("MATCH (h:Host) RETURN h.name AS hostname,h.hardware.memory.installed_bytes AS installed_ram_bytes ORDER BY hostname", scope="incident")
    second = await service.query("MATCH (h:Host) RETURN h.name AS hostname,h.machine_type AS machine_type,h.device_type AS device_type ORDER BY hostname", scope="incident")
    return agent, graph, [first["result_ref"], second["result_ref"]]


async def test_shared_columns_deliver_heterogeneous_results_without_fabricating_cells(runtime):
    agent, graph, refs = await selections(runtime)
    draft = agent.standard.answer_model.model_validate({"presentation": {"kind": "table", "result_refs": refs,
        "columns": [{"key": "hostname", "label": "Host"}, {"key": "installed_ram_bytes", "label": "Installed RAM", "unit": "bytes"}]}})
    assert validate_answer(draft, graph, scope="incident") == []
    answer = render_answer(draft, graph, scope="incident", settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration)
    assert sum(table.rows for table in answer.tables) == 6
    assert answer.tables[0].headers == ("Host", "Installed RAM")
    assert answer.tables[1].headers == ("Host", "Physical / virtual", "Device type")
    assert "Some requested columns were not returned" not in answer
    draft.presentation.columns.append(agent.standard.models["Column"](key="invented"))
    assert validate_answer(draft, graph, scope="incident") == ["unknown_column:invented"]


async def test_exact_per_result_views_are_strict_and_roundtrip_the_model_transport(runtime):
    agent, graph, refs = await selections(runtime)
    value = {"presentation": {"kind": "table", "result_refs": refs,
        "result_columns": {refs[0]: [{"key": "hostname", "label": "Server"}], refs[1]: [{"key": "machine_type", "label": "Classification"}]},
        "result_titles": {refs[0]: "Servers", refs[1]: "Uncertain classification"}}}
    transport = agent.standard.encode_answer_transport(value)
    assert isinstance(transport["presentation"]["result_columns"], list)
    draft = agent.standard.decode_answer_transport(transport)
    assert validate_answer(draft, graph, scope="incident") == []
    answer = render_answer(draft, graph, scope="incident", settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration)
    assert answer.tables[0].headers == ("Server",) and answer.tables[1].headers == ("Classification",)
    assert "Servers" in answer and "Uncertain classification" in answer
    draft.presentation.result_columns[refs[1]][0].key = "installed_ram_bytes"
    assert validate_answer(draft, graph, scope="incident") == ["unknown_column:installed_ram_bytes"]
    draft.presentation.result_columns[refs[1]][0].key = "machine_type"
    draft.presentation.result_titles["unknown-ref"] = "Unselected"
    assert validate_answer(draft, graph, scope="incident") == ["unselected_result_view:unknown-ref"]


async def test_repair_catalog_only_offers_unambiguous_scalar_aliases(runtime):
    agent, _, _, graph = runtime
    graph.begin_scope("scalar")
    payload = await agent.infrastructure_service.query("MATCH (h:Host) RETURN count(*) AS count", scope="scalar")
    draft = agent.standard.answer_model.model_validate({"content": {"facts": [{"result_ref": payload["result_ref"], "key": "count", "label": "Assets"}]}})
    assert validate_answer(draft, graph, scope="scalar") == []
    assert selection_catalog(graph, "scalar")[0]["scalar_keys"] == ["count"]
    await agent.infrastructure_service.query("MATCH (h:Host) RETURN h.name AS name", scope="scalar")
    assert selection_catalog(graph, "scalar")[1]["scalar_keys"] == []


async def test_group_request_retains_twelve_groups_and_pages_through_telegram(runtime):
    agent, model, _ = fleet(runtime)
    for index, host in enumerate(agent.topology2.snapshot.hosts.values()):
        host.platform = ["linux", "windows", "freebsd"][index % 3]
        host.machine_type = "physical"
        host.device_type = ["server", "switch", "storage", "workstation"][(index // 3) % 4]
    model.query_plan = {"query": "MATCH (h:Host) RETURN h.platform AS platform,h.machine_type AS machine_type,h.device_type AS device_type,count(*) AS count ORDER BY platform,machine_type,device_type"}
    answer = await agent.respond("groups", "Group assets by platform, machine type and device type, and show the count for each combination.", request_id="groups-12")
    assert answer.delivery == "page" and sum(table.rows for table in answer.tables) == 12
    message, update, context, container, telegram = telegram_environment()
    assert not await _deliver_reply(update, context=context, container=container, text=answer)
    pending = telegram.pending_reply("telegram:123:0:456")
    assert pending.shown == 10 and pending.remaining == 2
    delivered = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "11–12" not in delivered
    assert message.reply_text.await_args.kwargs["reply_markup"]
    assert len(model._seen) == 2


async def test_declared_nested_inventory_overview_keeps_all_records(runtime):
    agent, model, graph = fleet(runtime)
    for host in agent.topology2.snapshot.hosts.values():
        host.os = Os(product="Test OS", version="1.2", kernel="test-kernel")
        host.hardware.memory = Memory(installed_bytes=128 * 1024**3, usable_bytes=120 * 1024**3)
        host.hardware.ports["eth0"] = Port(name="eth0", lldp_neighbors=[LldpNeighbor(system="raw-tail-" + "x" * 1000, port="eth0") for _ in range(10)])
    model.query_plan = {"query": "MATCH (h:Host) RETURN h.name AS hostname,h.hardware AS hardware,h.os AS operating_system,h.network AS network ORDER BY toLower(hostname),hostname"}
    model.answer_presentation = {"purpose": "overview"}
    original = agent.infrastructure_service.query
    retained = []
    async def capture(*args, **kwargs):
        payload = await original(*args, **kwargs)
        retained.append(deepcopy(graph.result(payload["result_ref"], scope=kwargs["scope"])))
        return payload
    agent.infrastructure_service.query = AsyncMock(side_effect=capture)
    answer = await agent.respond("overview", "Show the hardware, operating system and network inventory for monitoring.", request_id="overview-78")
    assert sum(table.rows for table in answer.tables) == 78 and answer.delivery == "page"
    assert all(f"host-{index:02d}" in answer for index in range(78))
    assert "128 GiB" in answer and "Test OS" in answer and "test-kernel" in answer
    assert "raw-tail-" not in answer and "properties:" not in answer and "label: Hardware" not in answer
    assert len(answer) < 30000
    reply = PendingReply.parse(answer, chunk_size=3900, page_rows=10, width_chars=80, formats=agent.settings.e0.presentation.message_formats)
    pages = reply.pages(None)
    reply.position = pages[-1].end  # Commit only after delivery, as the handler does.
    assert reply.shown == reply.total == 78
    assert all("Full text" not in page.text and len(page.text) <= 3900 for page in pages)
    assert len(pages) < 70
    assert "raw-tail-" in str(retained[0]["rows"])
    assert agent.infrastructure_service.query.await_count == 1 and len(model._seen) == 2
    message, update, context, container, telegram = telegram_environment()
    assert not await _deliver_reply(update, context=context, container=container, text=answer)
    pending = telegram.pending_reply("telegram:123:0:456")
    assert (pending.total, pending.shown, pending.remaining) == (78, 10, 68)
    delivered = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "host-09" in delivered and "host-10" not in delivered
    assert message.reply_text.await_args.kwargs["reply_markup"]
    assert agent.infrastructure_service.query.await_count == 1 and len(model._seen) == 2


async def test_explicit_details_preserve_all_selected_fields_without_changing_saved_rows(runtime):
    agent, model, _, graph = runtime
    first = next(iter(agent.topology2.snapshot.hosts.values()))
    first.hardware.ports["eth0"] = Port(name="eth0", lldp_neighbors=[LldpNeighbor(system="unique-full-detail-tail", port="eth0")])
    original = deepcopy(first.hardware)
    model.query = True
    model.query_plan = {"query": "MATCH (h:Host {name:'alpha'}) RETURN h.name AS host,h.hardware AS hardware"}
    model.answer_presentation = {"purpose": "details"}
    answer = await agent.respond("details", "Show all fields of the hardware inventory for alpha", request_id="all-fields")
    pending = PendingReply.parse(answer, chunk_size=4096, page_rows=10, width_chars=64,
                                 formats=agent.settings.e0.presentation.message_formats)
    pending.rich_available = True
    delivered = json.dumps([page.rich_message for page in pending.view_pages(None)])
    # Explicit tables keep their parent row; complete nested details travel in
    # native child tables, rather than being copied into the primary text.
    assert answer.tables[0].rows == pending.total == 1
    assert "unique-full-detail-tail" in delivered and "Overview fields" not in answer
    assert first.hardware == original
    assert len(model._seen) == 2


@pytest.mark.parametrize("path,operation,unit", [("invented", "value", None), ("cpu", "value", None), ("cpu.model", "count", None), ("cpu.model", "value", "bytes")])
def test_invalid_overview_configuration_is_rejected_against_schema(runtime, path, operation, unit):
    agent, _, _, graph = runtime
    settings = agent.settings.e0.presentation.model_copy(deep=True)
    cls = type(settings.record_overviews["Hardware"][0])
    settings.record_overviews = {"Hardware": [cls(path=path, labels={"en": "Field"}, operation=operation, unit=unit)]}
    with pytest.raises((ValueError, QueryError)):
        validate_record_overviews(settings, graph.schema)


async def test_configured_overview_does_not_mutate_or_shadow_literal_projected_keys(runtime):
    agent, _, _, graph = runtime
    graph.begin_scope("display")
    result = await agent.infrastructure_service.query("MATCH (h:Host) RETURN h.name AS host,h.hardware AS hardware", scope="display")
    raw = graph.result(result["result_ref"], scope="display")
    before = deepcopy(raw)
    draft = agent.standard.answer_model.model_validate({"presentation": {"result_refs": [result["result_ref"]]}})
    render_answer(draft, graph, scope="display", settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration)
    assert raw == before
    rows = deepcopy(raw["rows"])
    for row in rows:
        row["hardware.server.vendor"] = "literal-projection"
    columns = [agent.standard.models["Column"](key=key) for key in rows[0]]
    projected, columns, expanded = overview_projection(rows, columns, agent.settings.e0.presentation, "en",
                                                       agent.standard.models["Column"], raw["column_semantics"])
    assert expanded
    assert all(row["hardware.server.vendor"] == "literal-projection" for row in projected)
    assert any(column.key == "$overview.hardware.server.vendor" for column in columns)


async def test_overview_policy_extends_to_any_declared_record_kind(runtime):
    agent, _, _, graph = runtime
    settings = agent.settings.e0.presentation.model_copy(deep=True)
    field_type = type(settings.record_overviews["Hardware"][0])
    settings.record_overviews["Memory"] = [field_type(path="usable_bytes", labels={"en": "Custom memory"}, unit="bytes", display_unit="kB")]
    validate_record_overviews(settings, graph.schema)
    graph.begin_scope("custom")
    result = await agent.infrastructure_service.query("MATCH (h:Host) RETURN h.name AS host,h.hardware.memory AS arbitrary_alias", scope="custom")
    draft = agent.standard.answer_model.model_validate({"presentation": {"result_refs": [result["result_ref"]]}})
    answer = render_answer(draft, graph, scope="custom", settings=settings, declaration=agent.settings.e0_declaration)
    assert answer.tables[0].headers == ("Host", "Custom memory")
    assert "0.51 kB" in answer and "properties:" not in answer


async def test_untyped_source_map_that_resembles_a_node_is_not_reinterpreted(runtime):
    agent, _, _, graph = runtime
    graph.begin_scope("map")
    result = await agent.infrastructure_service.query("RETURN {label:'Hardware',properties:{custom:'keep-this-original-map'}} AS data", scope="map")
    raw = graph.result(result["result_ref"], scope="map")
    assert "record_kind" not in raw.get("column_semantics", {}).get("data", {})
    draft = agent.standard.answer_model.model_validate({"presentation": {"result_refs": [result["result_ref"]]}})
    answer = render_answer(draft, graph, scope="map", settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration)
    assert "keep-this-original-map" in answer and "Overview fields" not in answer


async def test_saved_record_projection_preserves_overview_type_through_aliases(runtime):
    agent, _, _, graph = runtime
    graph.begin_scope("saved")
    first = await agent.infrastructure_service.query("MATCH (h:Host) RETURN h.name AS host,h.hardware AS hardware", scope="saved")
    second = await agent.infrastructure_service.query("CALL topology.result($ref) YIELD row RETURN row.host AS host,row.hardware AS renamed_record", parameters={"ref": first["result_ref"]}, scope="saved")
    raw = graph.result(second["result_ref"], scope="saved")
    assert raw["column_semantics"]["renamed_record"]["record_kind"] == "Hardware"
    draft = agent.standard.answer_model.model_validate({"presentation": {"result_refs": [second["result_ref"]]}})
    answer = render_answer(draft, graph, scope="saved", settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration)
    assert answer.tables[0].rows == 3 and "Usable RAM" in answer and "properties:" not in answer
