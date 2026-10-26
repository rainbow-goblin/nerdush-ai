"""Equal attribute values must never hide different hosts/components."""
from copy import deepcopy
import json

import pytest

from nerdush.topology2.records import Cpu, Port
from nerdush.telegram.paging import PendingReply
from test_presentation_feedback import custom
from test_presentation_profiles import render, runtime as runtime  # noqa: PLC0414


async def queried_draft(agent, graph, query, primary, details=()):
    response = await agent.infrastructure_service.query(query, scope="profiles")
    assert response.get("execution_status") != "failed", response
    ref = response["result_ref"]
    saved = graph.result(ref, scope="profiles")
    draft = agent.standard.answer_model.model_validate({"presentation": {
        "result_refs": [ref], "result_profiles": {ref: {
            "profile": "custom", "reason": "Explicit side-by-side property comparison",
            "columns": [{"key": key, "label": key} for key in primary],
            "details": [{"key": key, "label": key} for key in details]}}}})
    return draft, ref, saved


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse_owners", [False, True])
async def test_equal_vcpu_counts_from_two_hosts_keep_both_columns_and_facts(runtime, reverse_owners):
    agent, _, _, graph = runtime
    for host in graph.repository._resident.snapshot.hosts.values():
        host.hardware.cpu = Cpu(vcpus=64)
    predicate = ("a.name IN ['alpha','beta'] AND b.name IN ['alpha','beta'] AND a.name<>b.name" if reverse_owners
                 else "a.name='alpha' AND b.name='beta'")
    draft, ref, saved = await queried_draft(agent, graph,
        "MATCH (a:Host),(b:Host) WHERE " + predicate + " "
        "RETURN a.name AS first,b.name AS second,a.hardware.cpu.vcpus AS first_cpu,b.hardware.cpu.vcpus AS second_cpu",
        ["first", "second", "first_cpu", "second_cpu"])
    original = deepcopy(saved)
    scopes = saved["column_semantics"]
    assert scopes["first_cpu"]["object_scope"] != scopes["second_cpu"]["object_scope"]
    answer = render(agent, graph, draft)
    assert answer.tables[0].headers == ("first", "second", "first_cpu", "second_cpu")
    assert answer.count("64") == 2 * len(saved["rows"])
    pending = PendingReply.parse(answer, chunk_size=3900, page_rows=10, width_chars=64,
        formats=agent.settings.e0.presentation.message_formats)
    pending.rich_available = True
    pending.view_mode = "table"
    pages = pending.pages(None)
    native = [block for page in pages for block in (page.rich_message or {}).get("blocks", [])
              if block["type"] == "table"]
    assert native
    if reverse_owners:
        # YAML may factor constant columns outside a multirow grid. Both
        # labelled quantities must still survive in the delivered payload.
        delivered = json.dumps([page.rich_message for page in pages]) + "\n".join(page.text for page in pages)
        assert "first_cpu" in delivered and "second_cpu" in delivered
    else:
        assert all("second_cpu" in {cell["text"] for cell in table["cells"][0]} for table in native)
    draft.content = agent.standard.models["AnswerContent"](facts=[
        {"label": "alpha", "result_ref": ref, "key": "rows.0.first_cpu"},
        {"label": "beta", "result_ref": ref, "key": "rows.0.second_cpu"}])
    draft.presentation.include_rows = False
    assert render(agent, graph, draft).count("64") == 2
    assert graph.result(ref, scope="profiles") == original


@pytest.mark.asyncio
async def test_aliases_of_the_same_graph_property_drop_only_the_repeated_display(runtime):
    agent, _, _, graph = runtime
    draft, ref, saved = await queried_draft(agent, graph,
        "MATCH (h:Host) RETURN h.name AS host,h.hardware.memory.usable_bytes AS ram,"
        "h.hardware.memory.usable_bytes AS again ORDER BY host", ["host", "ram"], ["again"])
    scopes = saved["column_semantics"]
    assert scopes["ram"]["object_scope"] == scopes["again"]["object_scope"]
    original = deepcopy(saved)
    answer = render(agent, graph, draft)
    assert answer.tables[0].headers == ("host", "ram") and not answer.tables[0].detail_headers
    assert answer.tables[0].rows == 3
    assert graph.result(ref, scope="profiles") == original


@pytest.mark.asyncio
async def test_same_owner_different_ports_with_equal_mtu_keep_both_columns(runtime):
    agent, _, _, graph = runtime
    host = next(host for host in graph.repository._resident.snapshot.hosts.values() if host.name == "alpha")
    host.hardware.ports = {name: Port(name=name, kind="physical", mtu=9000) for name in ("eno1", "eno2")}
    draft, _, saved = await queried_draft(agent, graph,
        "MATCH (h:Host)-[:HAS_PORT]->(a:Port),(h)-[:HAS_PORT]->(b:Port) "
        "WHERE h.name='alpha' AND a.key='eno1' AND b.key='eno2' "
        "RETURN a.name AS first,b.name AS second,a.mtu AS first_mtu,b.mtu AS second_mtu",
        ["first", "second", "first_mtu", "second_mtu"])
    assert saved["column_semantics"]["first_mtu"]["object_scope"] != saved["column_semantics"]["second_mtu"]["object_scope"]
    assert render(agent, graph, draft).tables[0].headers == ("first", "second", "first_mtu", "second_mtu")


def test_missing_object_provenance_preserves_equal_fields_and_facts(runtime):
    agent, _, _, graph = runtime
    rows = [{"a": 64, "b": 64}]
    metadata = {key: {"kind": "Cpu", "field": "vcpus"} for key in ("a", "b")}
    draft, ref = custom(agent, graph, rows, ["a"], ["b"], metadata=metadata)
    assert render(agent, graph, draft).tables[0].detail_headers == ("b",)
    draft.content = agent.standard.models["AnswerContent"](facts=[
        {"label": key, "result_ref": ref, "key": "rows.0." + key} for key in ("a", "b")])
    draft.presentation.include_rows = False
    assert render(agent, graph, draft).count("64") == 2


@pytest.mark.asyncio
async def test_count_metadata_is_not_the_identity_of_its_source_objects(runtime):
    agent, _, _, graph = runtime
    response = await agent.infrastructure_service.query(
        "MATCH (h:Host) RETURN count(h.name) AS names,count(h.hardware.memory.usable_bytes) AS memories", scope="profiles")
    saved = graph.result(response["result_ref"], scope="profiles")
    assert saved["rows"] == [{"names": 3, "memories": 3}]
    assert all("object_scope" not in spec for spec in saved["column_semantics"].values())


@pytest.mark.asyncio
async def test_repeated_queries_do_not_store_projection_scope_in_the_shared_graph_schema(runtime):
    agent, _, _, graph = runtime
    before = deepcopy(graph.schema.kinds)
    for name in ("alpha", "beta"):
        await agent.infrastructure_service.query(
            f"MATCH (h:Host) WHERE h.name='{name}' RETURN h.hardware.memory.usable_bytes AS ram", scope="profiles")
    assert graph.schema.kinds == before
