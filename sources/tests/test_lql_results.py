"""Full retained selections, scoped joins, metrics, completeness and immutable evidence."""
import json

import pytest

from nerdush.agent.topology2_tool import graph_scope, register_topology2_tools
from nerdush.config import ToolLoggingSettings
from nerdush.tool_runtime import tool_request_scope
from test_topology2_query import environment as environment, query  # noqa: F401


def retained(service, rows, *, source="livestatus", complete=True, columns=None):
    """Materialize a complete source selection using the production shared retention service."""
    return service.retain_report({"rows": rows, "source": source, "query_complete": complete,
        "columns": columns or list(rows[0]) if rows else columns or [],
        "observed_at": "2026-10-01T00:00:00Z", "issues": []}, scope="turn")["result_ref"]


async def test_mixed_exact_and_float_metrics_aggregate_without_precision_loss(environment):
    service = environment[0]
    reference = retained(service, [{"n": {"decimal": "0.1"}}, {"n": 0.2}])
    result = await service.query({"operation": "result", "result_ref": reference,
        "query": "GET result\nStats: sum n AS total"}, scope="turn")
    assert result["rows"] == [{"total": {"decimal": "0.3"}}]


async def test_typed_numeric_list_membership(environment):
    service = environment[0]
    reference = retained(service, [{"name": "alpha", "values": [1, 2]}, {"name": "beta", "values": [3]}])
    result = await service.query({"operation": "result", "result_ref": reference,
        "query": "GET result\nColumns: name\nFilter: values >= 2"}, scope="turn")
    assert result["rows"] == [{"name": "alpha"}]


async def test_nullable_record_children_keep_unknown_collection_coverage(environment):
    service = environment[0]
    reference = retained(service, [{"children": [{"size": 2}, None]}])
    result = await service.query({"operation": "result", "result_ref": reference,
        "query": 'GET result\nColumns: count_where(children, "size > 1") AS n'}, scope="turn")
    assert result["rows"] == [{"n": None}]


async def test_result_query_uses_full_selection_beyond_preview_without_graph(environment):
    service, repository, *_ = environment
    reference = retained(service, [{"host": str(i), "n": i} for i in range(8)])
    repository._resident = None
    result = await service.query({"operation": "result", "result_ref": reference,
        "query": "GET result\nStats: sum n AS n\nStats: count_distinct host AS hosts"}, scope="turn")
    assert result["rows"] == [{"n": 28, "hosts": 8}]
    assert result["input_provenance"][0]["observed_at"] == "2026-10-01T00:00:00Z"
    assert not environment[3]


async def test_result_filters_alias_fields_and_preserves_identifiers(environment):
    service = environment[0]
    reference = retained(service, [{"host": "1.10", "key": "192.0.2.1", "n": 4},
                                    {"host": "alpha", "key": "192.0.2.2", "n": 2}])
    original = json.dumps(service.result(reference, scope="turn"), sort_keys=True)
    result = await service.query({"operation": "result", "result_ref": reference,
        "query": "GET result\nColumns: host, key, n\nFilter: host = 1.10"}, scope="turn")
    assert result["rows"] == [{"host": "1.10", "key": "192.0.2.1", "n": 4}]
    assert json.dumps(service.result(reference, scope="turn"), sort_keys=True) == original


@pytest.mark.parametrize("how,expected", [
    ("inner", [{"host": "alpha", "problem": "CPU"}, {"host": "alpha", "problem": "Disk"}]),
    ("left", [{"host": "alpha", "problem": "CPU"}, {"host": "alpha", "problem": "Disk"},
              {"host": "beta", "problem": None}]),
])
async def test_one_to_many_joins_and_outer_missing_rows(environment, how, expected):
    service = environment[0]
    left = retained(service, [{"host": "alpha"}, {"host": "beta"}], source="topology")
    right = retained(service, [{"host_name": "alpha", "description": "CPU"},
                              {"host_name": "alpha", "description": "Disk"}])
    result = await service.query({"operation": "result", "result_ref": left,
        "combine": {"result_ref": right, "how": how, "on": [{"left": "host", "right": "host_name"}]},
        "query": "GET result\nColumns: left.host AS host, right.description AS problem\nOrderBy: host, problem"},
        scope="turn")
    assert service.result(result["result_ref"], scope="turn")["rows"] == expected
    assert result["source_dependencies"] == ["livestatus", "topology"]
    assert not environment[3]


@pytest.mark.parametrize("how,expected", [("anti", [{"host": "beta"}]), ("intersection", [{"host": "alpha"}])])
async def test_set_operations_use_host_keys_without_model_side_intersections(environment, how, expected):
    service = environment[0]
    left = retained(service, [{"host": "alpha"}, {"host": "beta"}, {"host": "alpha"}])
    right = retained(service, [{"name": "alpha"}])
    result = await service.query({"operation": "result", "result_ref": left,
        "combine": {"result_ref": right, "how": how, "on": [{"left": "host", "right": "name"}]},
        "query": "GET result\nColumns: host"}, scope="turn")
    assert result["rows"] == expected


async def test_union_removes_exact_duplicates_and_preserves_all_rows(environment):
    service = environment[0]
    left = retained(service, [{"name": "alpha"}])
    right = retained(service, [{"name": "alpha"}, {"name": "beta"}])
    result = await service.query({"operation": "result", "result_ref": left,
        "combine": {"result_ref": right, "how": "union"},
        "query": "GET result\nColumns: name\nOrderBy: name"}, scope="turn")
    assert result["rows"] == [{"name": "alpha"}, {"name": "beta"}]


async def test_empty_right_side_of_left_join_keeps_declared_columns(environment):
    service = environment[0]
    left = retained(service, [{"name": "alpha"}])
    right = retained(service, [], columns=["host_name", "state"])
    result = await service.query({"operation": "result", "result_ref": left,
        "combine": {"result_ref": right, "how": "left", "on": [{"left": "name", "right": "host_name"}]},
        "query": "GET result\nColumns: left.name AS host, right.state AS state"}, scope="turn")
    assert result["rows"] == [{"host": "alpha", "state": None}]


async def test_partial_evidence_and_missing_join_keys_do_not_become_complete(environment):
    service = environment[0]
    left = retained(service, [{"name": None}, {"name": "alpha"}], complete=False)
    right = retained(service, [{"name": None}, {"name": "alpha"}])
    result = await service.query({"operation": "result", "result_ref": left,
        "combine": {"result_ref": right, "how": "inner", "on": [{"left": "name", "right": "name"}]},
        "query": "GET result\nStats: count AS n"}, scope="turn")
    assert result["rows"] == [{"n": 1}] and not result["query_complete"]
    assert result["coverage"]["join"] == {"unknown_left_keys": 1, "unknown_right_keys": 1}


async def test_composite_keys_prevent_matching_an_unrelated_service(environment):
    service = environment[0]
    left = retained(service, [{"host": "alpha", "service": "Memory"}])
    right = retained(service, [{"host": "alpha", "service": "CPU", "state": 2},
                              {"host": "alpha", "service": "Memory", "state": 1}])
    result = await service.query({"operation": "result", "result_ref": left,
        "combine": {"result_ref": right, "how": "inner", "on": [{"left": "host", "right": "host"},
            {"left": "service", "right": "service"}]},
        "query": "GET result\nColumns: right.state AS state"}, scope="turn")
    assert result["rows"] == [{"state": 1}]


async def test_metrics_accept_quoted_labels_and_preserve_exact_decimals(environment):
    service = environment[0]
    reference = retained(service, [{"host": "a", "perf_data": "'load one'=0.1234567890123456789;80;90"},
                                  {"host": "b", "perf_data": "'load one'=2.5"}])
    result = await service.query({"operation": "result", "result_ref": reference,
        "query": 'GET result\nColumns: host, perf(perf_data, "load one") AS load\nOrderBy: load desc'}, scope="turn")
    assert result["rows"] == [{"host": "b", "load": {"decimal": "2.5"}},
                              {"host": "a", "load": {"decimal": "0.1234567890123456789"}}]


async def test_metric_filters_over_numeric_mapping_need_no_live_recollection(environment):
    service = environment[0]
    reference = retained(service, [{"host": "a", "performance_data": {"util": 85}},
                                  {"host": "b", "performance_data": {"util": 15}}])
    result = await service.query({"operation": "result", "result_ref": reference,
        "query": 'GET result\nColumns: host\nFilter: perf(performance_data, "util") > 80'}, scope="turn")
    assert result["rows"] == [{"host": "a"}] and not environment[3]


async def test_reference_scope_and_result_size_bounds_are_enforced(environment):
    service = environment[0]
    reference = retained(service, [{"name": "alpha"}])
    result = await service.query({"operation": "result", "result_ref": reference,
        "query": "GET result"}, scope="other")
    assert "result_expired_or_unknown" in result["error"]
    service.limits = service.limits.model_copy(update={"max_result_bytes": 1})
    result = await service.query({"operation": "result", "result_ref": reference,
        "query": "GET result"}, scope="turn")
    assert "result_bytes_limit" in result["error"]
    assert len(service.results) == 1


async def test_source_switches_follow_dependencies_across_chained_results(environment):
    service = environment[0]
    reference = retained(service, [{"name": "alpha"}])
    derived = await service.query({"operation": "result", "result_ref": reference,
        "query": "GET result"}, scope="turn")
    blocked = await service.query({"operation": "result", "result_ref": derived["result_ref"],
        "query": "GET result"}, scope="turn", live_enabled=False)
    assert blocked["error"] == "source_disabled: checkmk"


async def test_partial_input_limit_remains_visible_after_aggregation(environment):
    service = environment[0]
    initial = await query(environment, "GET hosts\nColumns: name\nLimit: 1")
    result = await service.query({"operation": "result", "result_ref": initial["result_ref"],
        "query": "GET result\nStats: count AS n"}, scope="turn")
    assert result["rows"] == [{"n": 1}]
    assert result["input_selection_limited"] and not result["query_complete"]


async def test_result_operation_is_model_visible_and_uses_the_shared_tool_budget(environment):
    service = environment[0]
    tool = register_topology2_tools(environment[1], service=service, limits=service.limits,
        tool_logging=ToolLoggingSettings(), tool_result_encoding="json")[0]
    with tool_request_scope("result-tool") as state:
        scope = graph_scope()
        initial = service.retain_report({"source": "livestatus", "rows": [{"name": "alpha"}],
                                        "query_complete": True}, scope=scope)
        result = json.loads(await tool.ainvoke({"request": {"operation": "result",
            "result_ref": initial["result_ref"], "query": "GET result\nStats: count AS n"}}))
        assert result["rows"] == [{"n": 1}]
        assert state.model_tool_calls == 1 and len(state.calls) == 1


async def test_join_fanout_is_bounded_before_any_partial_result_is_retained(environment):
    service = environment[0]
    left = retained(service, [{"name": "a"}] * 3)
    right = retained(service, [{"name": "a"}] * 3)
    service.limits = service.limits.model_copy(update={"max_rows": 4})
    result = await service.query({"operation": "result", "result_ref": left,
        "combine": {"result_ref": right, "how": "inner", "on": [{"left": "name", "right": "name"}]},
        "query": "GET result"}, scope="turn")
    assert result["error"] == "result_row_limit" and len(service.results) == 2


async def test_unknown_antijoin_keys_never_prove_absence(environment):
    service = environment[0]
    left = retained(service, [{"name": None}, {"name": "a"}])
    right = retained(service, [{"name": None}])
    result = await service.query({"operation": "result", "result_ref": left,
        "combine": {"result_ref": right, "how": "anti", "on": [{"left": "name", "right": "name"}]},
        "query": "GET result\nColumns: name"}, scope="turn")
    assert result["rows"] == [{"name": "a"}]
    assert not result["query_complete"]
