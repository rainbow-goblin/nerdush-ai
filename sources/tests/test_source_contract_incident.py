"""Focused source-boundary checks from the 27 October operational run.

These verify executable discovery/acquisition, not the live model's interpretation.
"""
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_infrastructure_discovery_and_sources import install
from test_request_measurements import metric_runtime as metric_runtime  # noqa: PLC0414
from test_request_measurements import runtime as runtime  # noqa: PLC0414

from nerdush.infrastructure_query.adapters import LiveAdapter
from nerdush.infrastructure_query.capabilities import compact_index
from nerdush.topology2.cypher_graph import GraphSchema


async def test_catalogues_publish_the_actual_configured_inventory_scope(metric_runtime, monkeypatch):
    _, service, graph, wire = metric_runtime
    policy = deepcopy(graph.schema.declaration.inventory_extensions)
    policy["excluded_source_roots"]["example_source"] = ["example_branch"]
    monkeypatch.setattr(graph.schema.declaration, "inventory_extensions", policy)
    expected = {"excluded_source_roots": policy["excluded_source_roots"]}
    for discovery in ("infrastructure.capabilities()", "topology.catalog()", "topology.schema('ExtensionObject')"):
        result = await service.query(f"CALL {discovery} YIELD row RETURN row.catalog.inventory_scope AS scope", scope="metrics")
        assert result["query_complete"], result
        full = graph.result(result["result_ref"], scope="metrics")
        assert full["rows"] == [{"scope": expected}]
    assert '"example_source":["example_branch"]' in compact_index(service, GraphSchema(graph.schema))
    published = graph.schema.document()["inventory_scope"]
    published["excluded_source_roots"].clear()
    assert graph.schema.declaration.inventory_extensions == policy
    assert not wire.calls


async def test_empty_native_schema_is_a_discovery_gap_not_invalid_columns(metric_runtime):
    _, service, _, _ = metric_runtime
    wire = SimpleNamespace(query=AsyncMock(return_value={"rows": [], "query_complete": True}))
    service.adapters["checkmk"] = LiveAdapter(wire, service.protocol)
    service.live = wire
    for query in ("CALL infrastructure.schema('log') YIELD row RETURN row.catalog AS catalog",
                  "CALL infrastructure.collection('log',{freshness:'live',time_range:'6h'}) YIELD row RETURN row"):
        result = await service.query(query, scope="metrics")
        assert result["execution_status"] in {"failed", "partial"} and not result["query_complete"], result
        assert [issue["code"] for issue in result["issues"]] == ["collection_fields_unavailable"]
        assert "log" in result["issues"][0]["message"]
        assert result["source_attempts"] == ["checkmk"]
    # Discovery is cached; no event acquisition or unrelated source is attempted.
    assert wire.query.await_count == 1
    assert wire.query.await_args.args[0].startswith("GET columns")


@pytest.mark.parametrize("bad_window", [{"hours": 6}, 3600])
async def test_window_type_error_explains_the_public_argument_before_source_io(metric_runtime, bad_window):
    _, service, _, wire = metric_runtime
    result = await service.query("CALL infrastructure.collection('log',{time_range:$window}) YIELD row RETURN row",
                                 parameters={"window": bad_window}, scope="metrics")
    assert result["execution_status"] == "failed"
    assert "time_range_requires_string" in result["issues"][0]["message"]
    assert "'6h'" in result["issues"][0]["message"]
    assert not wire.calls


async def test_native_alert_and_recovery_recipes_keep_event_type_and_six_hour_window(metric_runtime):
    _, service, graph, _ = metric_runtime
    now = int(datetime.now(UTC).timestamp())
    wire = install(service, [
        {"time": now - 60, "host_name": "alpha", "service_description": "Disk", "type": "SERVICE ALERT",
         "class": 1, "state": 2, "state_type": "HARD", "message": "disk critical"},
        {"time": now - 120, "host_name": "alpha", "service_description": "CPU", "type": "SERVICE ALERT",
         "class": 1, "state": 0, "state_type": "SOFT", "message": "cpu recovery"},
        {"time": now - 30, "host_name": "alpha", "service_description": "Disk", "type": "SERVICE NOTIFICATION",
         "class": 3, "state": 2, "state_type": "HARD", "message": "notification, not a transition"},
        {"time": now - 7 * 3600, "host_name": "alpha", "service_description": "Old", "type": "SERVICE ALERT",
         "class": 1, "state": 3, "state_type": "HARD", "message": "outside window"},
    ])
    for predicate, expected in (("row.state IN [2,3]", "disk critical"), ("row.state=0", "cpu recovery")):
        query = ("CALL infrastructure.collection('log',{freshness:'live',time_range:'6h',"
                 "columns:['time','host_name','service_description','type','class','state','state_type','message']}) "
                 "YIELD row WHERE row.type='SERVICE ALERT' AND " + predicate +
                 " RETURN row.time AS event_time,row.host_name AS host,row.service_description AS check,"
                 "row.state AS state,row.state_type AS state_type,row.message AS message ORDER BY event_time")
        result = await service.query(query, scope="metrics")
        full = graph.result(result["result_ref"], scope="metrics")
        assert full["query_complete"] and len(full["rows"]) == 1, {key: full.get(key) for key in ("rows", "issues", "coverage", "source_attempts")}
        assert full["rows"][0]["message"] == expected
        assert full["source_windows"][0]["unit"] == "unix_second"
    assert sum(call.startswith("GET log") and "Filter: time >= " in call and "Filter: time <= " in call
               for call in wire.calls) == 2
