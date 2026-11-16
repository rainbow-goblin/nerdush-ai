"""Native resource queries retain source age through nested and computed rows."""
from copy import deepcopy

from nerdush.topology2.class_factory import from_mapping
from nerdush.topology2.merge import reindex
from nerdush.topology2.records import Snapshot

from test_graph_enrichment_provenance import (
    CAPTURED, REFRESHED, engine, origins, settings as settings,
)


def resource(*, uid="pod-one", captured=CAPTURED, phase="Running"):
    """Different collection keys and capture times expose accidental sibling joins."""
    origin = {"source": "kubernetes", "state": "ok", "observed_at": captured,
              "attempted_at": captured}
    value = {"uid": uid, "kind": "Pod", "api_version": "v1", "name": "worker",
             "namespace": "science", "phase": phase, "restart_count": 3,
             "conditions": [{"type": "Ready", "status": "True"}],
             "sources": {"kubernetes": {"metadata": {
                 "state": "ok", "observed_at": captured, "attempted_at": captured}}}}
    value["resolution"] = {"branches": {"$record": {"origins": {
        field: deepcopy(origin) for field in value if field != "sources"}}}}
    return value


def graph(objects):
    # Dots in both native map keys must remain literal address components.
    snapshot = from_mapping(Snapshot, {"organization": {"id": "evogene", "name": "Evogene"},
        "kubernetes": {"clusters": {"prod.east": {"id": "prod.east", "objects": objects}}}})
    reindex(snapshot)
    return snapshot


async def result_for(settings, snapshot, query):
    service = engine(settings, snapshot)
    preview = await service.query(query, scope="provenance")
    assert "result_ref" in preview, preview
    return service.result(preview["result_ref"], scope="provenance")


async def test_native_scalar_query_preserves_observation_instead_of_publication_time(settings):
    result = await result_for(settings, graph({"pod.one": resource()}),
        "MATCH (o:KubernetesObject) RETURN o.phase AS phase")
    assert result["rows"] == [{"phase": "Running"}]
    measured = origins(result, 0, "phase")
    assert {item.source for item in measured} == {"kubernetes"}
    assert {item.source_observed_at for item in measured} == {CAPTURED}


async def test_nested_native_field_uses_exact_ancestor_and_keeps_sibling_times_separate(settings):
    snapshot = graph({"pod.one": resource(),
                      "pod.two": resource(uid="pod-two", captured=REFRESHED)})
    result = await result_for(settings, snapshot,
        "MATCH (o:KubernetesObject)-[:HAS_CONDITIONS]->(c:KubernetesCondition) "
        "WHERE o.uid='pod-one' RETURN c.status AS ready")
    assert result["rows"] == [{"ready": "True"}]
    assert {item.source for item in origins(result, 0, "ready")} == {"kubernetes"}
    assert {item.source_observed_at for item in origins(result, 0, "ready")} == {CAPTURED}


async def test_native_filter_and_aggregate_retain_their_operands(settings):
    snapshot = graph({"pod.one": resource(),
                      "pod.two": resource(uid="pod-two", captured=REFRESHED, phase="Pending")})
    result = await result_for(settings, snapshot,
        "MATCH (o:KubernetesObject) WHERE o.phase='Running' "
        "RETURN sum(o.restart_count) AS restarts")
    assert result["rows"] == [{"restarts": 3}]
    assert {item.source_observed_at for item in origins(result, 0, "restarts")} == {CAPTURED}
    aggregate = await result_for(settings, snapshot,
        "MATCH (o:KubernetesObject) RETURN sum(o.restart_count) AS restarts")
    assert aggregate["rows"] == [{"restarts": 6}]
    assert {item.source_observed_at for item in origins(aggregate, 0, "restarts")} == {CAPTURED, REFRESHED}


async def test_native_collection_key_remains_a_valid_virtual_query_field(settings):
    result = await result_for(settings, graph({"pod.one": resource()}),
        "MATCH (o:KubernetesObject) RETURN o.key AS key")
    assert result["rows"] == [{"key": "pod.one"}]


async def test_unknown_nested_field_does_not_borrow_known_sibling_field_origin(settings):
    result = await result_for(settings, graph({"pod.one": resource()}),
        "MATCH (o:KubernetesObject)-[:HAS_CONDITIONS]->(c:KubernetesCondition) "
        "RETURN c.reason AS reason")
    assert result["rows"] == [{"reason": None}]
    assert not any(item.source == "kubernetes" for item in origins(result, 0, "reason"))


async def test_retained_failed_scope_keeps_original_native_observation_age(settings):
    from nerdush.topology2.kubernetes import _retained

    retained = _retained(resource(), REFRESHED, "forbidden")
    result = await result_for(settings, graph({"pod.one": retained}),
        "MATCH (o:KubernetesObject)-[:HAS_CONDITIONS]->(c:KubernetesCondition) "
        "RETURN c.status AS ready")
    measured = origins(result, 0, "ready")
    assert {item.source for item in measured} == {"kubernetes"}
    assert {item.source_observed_at for item in measured} == {CAPTURED}
