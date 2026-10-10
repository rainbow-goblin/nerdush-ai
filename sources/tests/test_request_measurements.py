"""Numeric request coverage through real source, Cypher, contract and rendering boundaries."""
import json
import re
from datetime import UTC, datetime

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from nerdush.agent.answer_contract import validate_answer
from nerdush.infrastructure_query.adapters import LiveAdapter
from nerdush.infrastructure_query.requirements import infer_requirements
from nerdush.presentation.answer import render_answer
from test_agent_service import ScriptedModel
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
    graph.request_requirements["metrics"] = {"targets": ["alpha", "beta", "gamma"], "metrics": ["host.cpu.load_1m"]}
    draft = draft_for(agent, result["result_ref"])
    assert not validate_answer(draft, graph, scope="metrics", user_text="One-minute load for all three", formats=agent.settings.e0.presentation.message_formats)
    assert full["freshness"]["status"] == "fresh"
    assert len([call for call in source.calls if not call.startswith("GET columns")]) == 3
    answer = render_answer(draft, graph, scope="metrics", settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration)
    assert all(host in answer for host in ["alpha", "beta", "gamma"])
    assert "0.91" in answer and "12.22" in answer


@pytest.mark.parametrize("wrong", ["text", "other_window", "single_host", "fabricated"])
async def test_structurally_valid_wrong_measurement_is_rejected(metric_runtime, wrong):
    agent, service, graph, _ = metric_runtime
    keys = "load15" if wrong == "other_window" else "load1"
    hosts = "['alpha']" if wrong == "single_host" else "['alpha','beta','gamma']"
    query = f"CALL infrastructure.metrics(['{keys}'],{{hosts:{hosts}}}) YIELD row RETURN row.host AS host,row.{keys} AS value"
    if wrong == "text":
        query = "CALL infrastructure.collection('services',{host:'alpha',columns:['host_name','description','plugin_output']}) YIELD row RETURN row.host_name AS host,row.plugin_output AS value"
    if wrong == "fabricated":
        query = "UNWIND ['alpha','beta','gamma'] AS host RETURN host,infra.perf('load1=42','load1') AS value"
    result = await service.query(query, scope="metrics")
    graph.request_requirements["metrics"] = {"targets": ["alpha", "beta", "gamma"], "metrics": ["host.cpu.load_1m"]}
    draft = draft_for(agent, result["result_ref"], ["host", "value"])
    errors = validate_answer(draft, graph, scope="metrics", user_text="One-minute load", formats=agent.settings.e0.presentation.message_formats)
    assert any(error.startswith("missing_requested_measurement:") for error in errors)
    if wrong in {"single_host", "text"}:
        assert "missing_requested_target:beta" in errors and "missing_requested_target:gamma" in errors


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


@pytest.mark.parametrize("unit,valid", [("", True), ("B", False)])
async def test_direct_performance_projection_requires_source_and_declared_unit(metric_runtime, unit, valid):
    agent, service, graph, source = metric_runtime
    for row in source.rows:
        row["perf_data"] = "load1=1" + unit
    result = await service.query("CALL infrastructure.collection('services',{columns:['host_name','perf_data']}) YIELD row RETURN row.host_name AS host,infra.perf(row.perf_data,'load1') AS value", scope="metrics")
    graph.request_requirements["metrics"] = {"targets": ["alpha", "beta", "gamma"], "metrics": ["host.cpu.load_1m"]}
    errors = validate_answer(draft_for(agent, result["result_ref"]), graph, scope="metrics", user_text="Load", formats=agent.settings.e0.presentation.message_formats)
    assert bool(errors) is not valid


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
    graph.request_requirements["metrics"] = {"targets": ["alpha", "beta", "gamma"], "metrics": ["host.cpu.load_1m"]}
    assert any(error.startswith("missing_requested_measurement:") for error in validate_answer(
        draft_for(agent, result["result_ref"]), graph, scope="metrics", user_text="Load", formats=agent.settings.e0.presentation.message_formats))


async def test_missing_metric_is_an_explicit_unknown_and_other_values_survive(metric_runtime):
    agent, service, graph, source = metric_runtime
    source.rows[1]["perf_data"] = "load15=0.03;;;;"
    result = await service.query("CALL infrastructure.metrics(['load1'],{hosts:['alpha','beta','gamma']}) YIELD row RETURN row.host AS host,row.load1 AS load1", scope="metrics")
    full = graph.result(result["result_ref"], scope="metrics")
    assert [row["load1"] for row in full["rows"]] == [0.91, None, 12.22]
    assert full["metric_coverage"]["beta"]["load1"]["status"] == "unknown"
    graph.request_requirements["metrics"] = {"targets": ["alpha", "beta", "gamma"], "metrics": ["host.cpu.load_1m"]}
    assert not validate_answer(draft_for(agent, result["result_ref"]), graph, scope="metrics", user_text="Load", formats=agent.settings.e0.presentation.message_formats)


def test_request_scope_and_window_followups_use_the_shared_catalogue(metric_runtime):
    agent, _, _, _ = metric_runtime
    first = infer_requirements("Show load average for alpha, beta and gamma", agent.topology2)
    assert first["targets"] == ["alpha", "beta", "gamma"] and len(first["metrics"]) == 3
    followup = infer_requirements("The same but for 1 minute", agent.topology2, first)
    assert followup["targets"] == first["targets"] and followup["metrics"] == ["host.cpu.load_1m"]
    assert not infer_requirements("Check monitoring problems", agent.topology2, first)["metrics"]
    assert not infer_requirements("Watch connectivity for 1 minute", agent.topology2, first)["metrics"]


class RepairModel(ScriptedModel):
    """A valid wrong answer must enter the actual bounded repair loop."""
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        repaired = any(isinstance(message, HumanMessage) and "final answer contract failed" in str(message.content) for message in messages)
        tools = [message for message in messages if isinstance(message, ToolMessage) and message.name == "query_infrastructure"]
        if repaired and len(tools) == 1:
            self._seen.append(list(messages))
            message = AIMessage(content="", tool_calls=[{"name": "query_infrastructure", "id": "metrics",
                "args": {"query": "CALL infrastructure.metrics(['load1'],{hosts:['alpha','beta','gamma']}) YIELD row RETURN row.host AS host,row.load1 AS load1 ORDER BY host"}}])
            return ChatResult(generations=[ChatGeneration(message=message)])
        return super()._generate(messages, stop, run_manager, **kwargs)


async def test_real_agent_repairs_missing_targets_and_wrong_numeric_projection(metric_runtime):
    agent, _, graph, _ = metric_runtime
    model = RepairModel(query=True, query_plan={"query": "CALL infrastructure.collection('services',{host:'alpha',columns:['host_name','description','plugin_output']}) YIELD row RETURN row.host_name AS host,row.plugin_output AS output"})
    agent.models.instance = model
    agent._agents.clear()
    answer = await agent.respond("measurement-repair", "Show one-minute load average for alpha, beta and gamma", request_id="measurement-repair")
    assert all(host in answer for host in ["alpha", "beta", "gamma"])
    assert "0.91" in answer and "12.22" in answer and "15 min load" not in answer
    assert len(model._seen) == 4
    assert not graph.request_requirements
