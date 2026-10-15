"""Numeric request coverage through real source, Cypher, contract and rendering boundaries."""
import json
import re
from datetime import UTC, datetime

import pytest

from nerdush.agent.answer_contract import validate_answer
from nerdush.infrastructure_query.adapters import LiveAdapter
from nerdush.presentation.answer import render_answer
from test_agent_service import runtime as runtime  # noqa: PLC0414


class MetricSource:
    """Return native monitoring rows; private source selection owns filtering."""
    def __init__(self):
        now = datetime.now(UTC).timestamp()
        self.rows = [{"host_name": host, "description": "CPU load", "last_check": now - index,
                      "perf_data": f"load15={fifteen};;;; load1={one};;;0;64 load5=1.07;;;;",
                      "plugin_output": f"15 min load: {fifteen}"}
                     for index, (host, one, fifteen) in enumerate([
                         ("alpha", 0.91, 1.25), ("beta", 0.02, 0.03), ("gamma", 12.22, 10.45)])]
        self.calls = []

    async def query(self, query):
        """Only schema lookup and one real selection are permitted by this adapter."""
        self.calls.append(query)
        if query.startswith("GET columns"):
            return {"rows": [{"name": key, "type": "time" if key == "last_check" else "string"}
                             for key in self.rows[0]], "query_complete": True}
        rows = self.rows
        for line in query.splitlines():
            if line.startswith("Filter: host_name = "):
                value = line.removeprefix("Filter: host_name = ")
                if value.startswith('"'):
                    value = json.loads(value)
                rows = [row for row in rows if row["host_name"] == value]
            elif line.startswith("Filter: host_name ~ "):
                pattern = line.removeprefix("Filter: host_name ~ ")
                rows = [row for row in rows if re.search(pattern, row["host_name"])]
        return {"rows": rows, "source": "livestatus", "query_complete": True}


@pytest.fixture
def metric_runtime(runtime):
    """Use production source planning/selection, with one deterministic wire source."""
    agent, model, sessions, graph = runtime
    source = MetricSource()
    service = agent.infrastructure_service
    service.register(LiveAdapter(source, service.protocol))
    service.priority = ("checkmk",)
    service.enabled = lambda name: True
    graph.observation_policy = agent.settings.observations
    graph.begin_scope("metrics")
    return agent, service, graph, source


def draft_for(agent, ref, columns=()):
    """A declared display cannot supply, infer or relabel measurement values."""
    return agent.standard.normalize_answer({"presentation": {"kind": "table", "purpose": "comparison",
        "result_refs": [ref], "columns": [{"key": key, "label": key} for key in columns]}})


@pytest.mark.parametrize("projection", ["row", "row.host AS host,row.load1 AS load1,row.last_check AS last_check",
    "row.host AS host,row.load1 AS value WITH host,value RETURN host,value"])
async def test_declared_metrics_cover_each_host_with_numeric_value_and_check_time(metric_runtime, projection):
    agent, service, graph, source = metric_runtime
    # The last variant verifies metadata survives WITH aliases as well.
    tail = " RETURN " + projection
    if " WITH " in projection:
        tail = " WITH " + projection.replace(" WITH host,value RETURN host,value", " RETURN host,value")
    result = await service.query("CALL infrastructure.metrics(['load1'],{hosts:['alpha','beta','gamma'],freshness:'live'}) YIELD row" + tail, scope="metrics")
    assert not result["issues"]
    full = graph.result(result["result_ref"], scope="metrics")
    assert full["facts"]["selected_rows"] == 3 and full["facts"]["matched_rows"] == 3
    draft = draft_for(agent, result["result_ref"])
    assert not validate_answer(draft, graph, scope="metrics")
    assert full["freshness"]["status"] == "fresh"
    assert len([call for call in source.calls if not call.startswith("GET columns")]) == 3
    answer = render_answer(draft, graph, scope="metrics", settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration)
    assert all(host in answer for host in ["alpha", "beta", "gamma"])
    assert "0.91" in answer and "12.22" in answer


@pytest.mark.parametrize("wrong", ["text", "other_window", "single_host", "fabricated"])
async def test_metric_selection_is_not_judged_by_a_second_interpreter(metric_runtime, wrong):
    agent, service, graph, _ = metric_runtime
    keys = "load15" if wrong == "other_window" else "load1"
    hosts = "['alpha']" if wrong == "single_host" else "['alpha','beta','gamma']"
    query = f"CALL infrastructure.metrics(['{keys}'],{{hosts:{hosts}}}) YIELD row RETURN row.host AS host,row.{keys} AS value"
    if wrong == "text":
        query = "CALL infrastructure.collection('services',{host:'alpha',columns:['host_name','description','plugin_output']}) YIELD row RETURN row.host_name AS host,row.plugin_output AS value"
    if wrong == "fabricated":
        query = "UNWIND ['alpha','beta','gamma'] AS host RETURN host,infra.perf('load1=42','load1') AS value"
    result = await service.query(query, scope="metrics")
    draft = draft_for(agent, result["result_ref"], ["host", "value"])
    errors = validate_answer(draft, graph, scope="metrics")
    assert errors == []
    # Retained measurement/source metadata remains available to the model.
    full = graph.result(result["result_ref"], scope="metrics")
    assert full["rows"]


async def test_retained_performance_inputs_are_filtered_without_reacquisition(metric_runtime):
    agent, service, graph, source = metric_runtime
    first = await service.query("CALL infrastructure.collection('services',{columns:['host_name','description','last_check','perf_data','plugin_output']}) YIELD row RETURN row.host_name AS host,row.description AS service,row.last_check AS last_check,row.perf_data AS perf_data,row.plugin_output AS output", scope="metrics")
    source.calls.clear()
    result = await service.query("CALL infrastructure.metrics(['load1'],{hosts:$hosts,result_refs:$refs}) YIELD row RETURN row.host AS host,row.load1 AS load1,row.last_check AS last_check ORDER BY host",
                                 parameters={"hosts": ["alpha", "beta", "gamma"], "refs": [first["result_ref"]]}, scope="metrics")
    full = graph.result(result["result_ref"], scope="metrics")
    assert not source.calls and full["selection_reuse"]
    assert [row["load1"] for row in full["rows"]] == [0.91, 0.02, 12.22]
    assert [row["last_check"] for row in full["rows"]] == [row["last_check"] for row in source.rows]




async def test_unexpected_source_unit_produces_a_gap_not_a_mislabelled_number(metric_runtime):
    _, service, graph, source = metric_runtime
    source.rows[1]["perf_data"] = "load1=10B"
    result = await service.query("CALL infrastructure.metrics(['load1'],{hosts:['alpha','beta','gamma']}) YIELD row RETURN row.host AS host,row.load1 AS value", scope="metrics")
    full = graph.result(result["result_ref"], scope="metrics")
    assert [row["value"] for row in full["rows"]] == [0.91, None, 12.22]
    assert full["metric_coverage"]["beta"]["load1"]["reason"] == "undeclared_source_unit"


async def test_retaining_a_literal_does_not_turn_it_into_a_source_measurement(metric_runtime):
    agent, service, graph, _ = metric_runtime
    first = await service.query("MATCH (h:Host) RETURN h.name AS host,'CPU load' AS service,'load1=42' AS perf_data", scope="metrics")
    result = await service.query("CALL infrastructure.metrics(['load1'],{result_refs:$refs,hosts:['alpha','beta','gamma']}) YIELD row RETURN row.host AS host,row.load1 AS value",
        parameters={"refs": [first["result_ref"]]}, scope="metrics")
    full = graph.result(result["result_ref"], scope="metrics")
    assert full["column_semantics"]["value"]["measurement"]["source_backed"] is False
    assert not validate_answer(draft_for(agent, result["result_ref"]), graph, scope="metrics")


async def test_missing_metric_is_an_explicit_unknown_and_other_values_survive(metric_runtime):
    agent, service, graph, source = metric_runtime
    source.rows[1]["perf_data"] = "load15=0.03;;;;"
    result = await service.query("CALL infrastructure.metrics(['load1'],{hosts:['alpha','beta','gamma']}) YIELD row RETURN row.host AS host,row.load1 AS load1", scope="metrics")
    full = graph.result(result["result_ref"], scope="metrics")
    assert [row["load1"] for row in full["rows"]] == [0.91, None, 12.22]
    assert full["metric_coverage"]["beta"]["load1"]["status"] == "unknown"
    assert not validate_answer(draft_for(agent, result["result_ref"]), graph, scope="metrics")
