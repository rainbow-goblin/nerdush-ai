"""Focused regression cases for source fallback and the extended LQL boundary."""

from types import SimpleNamespace

import pytest

from nerdush.infrastructure_query.service import InfrastructureQueryService, parse
from nerdush.infrastructure_query.problems import read_problems
from nerdush.topology2.query_results import execute_result


class Graph:
    def __init__(self, response):
        self.response = response
        self.retained = {}
        self.calls = []
        self.limits = SimpleNamespace(max_query_bytes=65536, page_size=50)
        self.schema = SimpleNamespace(
            roots={"hosts": {}}, kinds={"Host": {"fields": {"name": {}, "hardware": {}}}},
            document=lambda: {"roots": {"hosts": {}}},
        )
        self.observation_policy = None

    async def query(self, request, **options):
        self.calls.append(request)
        return dict(self.response)

    def result(self, reference, *, scope):
        return dict(self.retained.get(reference, self.response))

    def retain_report(self, result, *, scope, replace_refs=()):
        reference = f"retained:{len(self.retained)}"
        self.retained[reference] = {**result, "result_ref": reference}
        return {**result, "result_ref": reference, "total_rows": len(result["rows"])}


class Live:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def query(self, query):
        self.calls.append(query)
        return dict(self.response)


def service(graph, live, priority=("redis", "checkmk"), enabled=lambda _: True):
    return InfrastructureQueryService(graph, live, None, priority=priority, enabled=enabled)


def test_extended_lql_keeps_native_filters_and_removes_freshness():
    request = parse("GET hosts\nColumns: name state\nFilter: name = node2\nFreshness: live", 65536)
    assert request.query == "GET hosts\nColumns: name state\nFilter: name = node2"
    assert request.freshness == "live"


@pytest.mark.asyncio
async def test_empty_resident_selection_falls_back_to_socket(monkeypatch):
    monkeypatch.setattr("nerdush.infrastructure_query.service.normalize_result", lambda x, policy=None: x)
    graph = Graph({"source": "topology", "rows": [], "query_complete": True, "result_ref": "resident:1"})
    live = Live({"source": "livestatus", "rows": [{"name": "node2", "state": 0}],
                 "query_complete": True})
    result = await service(graph, live).query("GET hosts\nFilter: name = node2", scope="turn")
    assert result["availability"] == "present"
    assert result["source_attempts"] == ["cache", "checkmk"]
    assert result["rows"][0]["state"] == 0


@pytest.mark.asyncio
async def test_source_failure_never_becomes_an_absence_claim(monkeypatch):
    monkeypatch.setattr("nerdush.infrastructure_query.service.normalize_result", lambda x, policy=None: x)
    graph = Graph({"error": "resident snapshot unavailable"})
    live = Live({"source": "livestatus", "rows": [], "query_complete": True})
    result = await service(graph, live).query("GET hosts\nFilter: name = missing", scope="turn")
    assert result["availability"] == "unknown"
    assert result["query_complete"] is False
    assert result["issues"][0]["message"] == "resident snapshot unavailable"


@pytest.mark.asyncio
async def test_explicit_live_keeps_direct_lql_and_skips_snapshot(monkeypatch):
    monkeypatch.setattr("nerdush.infrastructure_query.service.normalize_result", lambda x, policy=None: x)
    graph = Graph({"rows": [{"name": "node2"}], "query_complete": True})
    live = Live({"source": "livestatus", "rows": [{"name": "node2", "state": 2}],
                 "query_complete": True})
    result = await service(graph, live).query(
        "GET hosts\nColumns: name state\nFilter: name = node2\nFreshness: live", scope="turn")
    assert not graph.calls
    assert live.calls == ["GET hosts\nColumns: name state\nFilter: name = node2"]
    assert result["rows"][0]["state"] == 2


@pytest.mark.asyncio
async def test_missing_field_is_filled_from_next_source_without_losing_the_row(monkeypatch):
    monkeypatch.setattr("nerdush.infrastructure_query.service.normalize_result", lambda x, policy=None: x)
    monkeypatch.setattr("nerdush.infrastructure_query.service.compose_observations",
                        lambda result, inputs, lineage: {**result, "observations": {
                            "row_overrides": {str(i): {} for i in range(len(result["rows"]))},
                        }})
    graph = Graph({"source": "topology", "rows": [{"name": "node2", "state": None}],
                   "query_complete": True})
    live = Live({"source": "livestatus", "rows": [{"name": "node2", "state": 2}],
                 "query_complete": True})
    result = await service(graph, live).query("GET hosts\nColumns: name state", scope="turn")
    assert result["rows"] == [{"name": "node2", "state": 2}]
    assert result["source_attempts"] == ["cache", "checkmk"]
    assert result["availability"] == "present"


@pytest.mark.asyncio
async def test_merged_cell_keeps_the_fallback_source_evidence():
    graph = Graph({"source": "topology", "rows": [{"name": "node2", "state": None}],
                   "query_complete": True, "result_ref": "resident:1"})
    live = Live({"source": "livestatus", "rows": [{"name": "node2", "state": 2}],
                 "query_complete": True})
    result = await service(graph, live).query("GET hosts\nColumns: name state", scope="turn")
    cell = result["observations"]["row_overrides"]["0"]["cells"]["state"]
    ref = cell["evidence_ids"][0]
    assert result["observations"]["groups"][ref]["source"] == "livestatus"


@pytest.mark.asyncio
async def test_mixed_host_projection_fetches_both_sources_then_calculates_locally():
    class MixedGraph(Graph):
        async def query(self, request, **options):
            self.calls.append(request)
            if request.get("operation") == "result":
                combined = self.retained[request["result_ref"]]
                row = combined["rows"][0]
                return {"rows": [{"name": row["name"], "ram": row["hardware"]["memory"]["usable_bytes"],
                                  "state": row["state"]}],
                        "query_complete": True, "result_ref": "retained:final"}
            return {"source": "topology", "rows": [{"name": "node2", "hardware": {
                "memory": {"usable_bytes": 512}}}], "query_complete": True}

    class MixedLive(Live):
        async def query(self, query):
            self.calls.append(query)
            if query.startswith("GET columns"):
                return {"rows": [{"name": "name"}, {"name": "state"}], "query_complete": True}
            return {"source": "livestatus", "rows": [{"name": "node2", "state": 2}],
                    "query_complete": True}

    graph, live = MixedGraph({}), MixedLive({})
    result = await service(graph, live, priority=("checkmk", "redis")).query(
        "GET hosts\nColumns: name, hardware.memory.usable_bytes AS ram, state\n"
        "Filter: name = node2", scope="turn")
    assert result["rows"] == [{"name": "node2", "ram": 512, "state": 2}]
    assert result["source_attempts"] == ["checkmk", "cache"]
    assert live.calls[-1] == "GET hosts\nColumns: name state\nFilter: name = node2"
    assert graph.calls[-1]["query"].startswith("GET result\nColumns:")


def test_local_projection_preserves_each_merged_cell_origin():
    graph_row = {"source": "topology", "rows": [{"name": "node2",
                  "hardware": {"memory": {"usable_bytes": 512}}}], "query_complete": True}
    live_row = {"source": "livestatus", "rows": [{"name": "node2", "state": 2}],
                "query_complete": True}
    merged = InfrastructureQueryService._combine([graph_row, live_row], issues=[])
    limits = SimpleNamespace(max_expression_nodes=256, max_graph_objects=200000, max_depth=32,
                             max_rows=10000, regex_timeout_seconds=.05, max_query_bytes=65536,
                             timeout_seconds=45)
    result = execute_result(
        {"operation": "result", "result_ref": "x",
         "query": "GET result\nColumns: name, hardware.memory.usable_bytes AS ram, state"},
        [merged], limits,
    )
    contract = result["observations"]
    for field, source in (("ram", "topology"), ("state", "livestatus")):
        ref = contract["row_overrides"]["0"]["cells"][field]["evidence_ids"][0]
        assert contract["groups"][ref]["source"] == source


@pytest.mark.asyncio
async def test_problem_reader_keeps_original_socket_failure_with_partial_rows():
    class Reader:
        async def run(self, name, **kwargs):
            if name.endswith("services"):
                raise RuntimeError("socat: connection reset by peer")
            return [{"name": "node2", "state": 1, "plugin_output": "DOWN"}]

    result = await read_problems(SimpleNamespace(reader=Reader()))
    assert result["query_complete"] is False
    assert result["issues"][0]["error"] == "socat: connection reset by peer"
    assert result["rows"][0]["host"] == "node2"
