"""Collected native associations survive the shared typed graph and query path."""
from nerdush.topology2 import kubernetes as collector

from test_kubernetes_collector import item, standard
from test_kubernetes_query_evidence import graph, result_for
from test_graph_enrichment_provenance import CAPTURED, REFRESHED, origins, settings as settings


def collected_graph():
    resources = standard()["sources"]["kubernetes"]["resources"]
    objects = {}
    raw = [item("pod-a", spec={"containers": [{"name": "worker", "resources": {
        "requests": {"cpu": "1500m", "memory": "3Gi"}, "limits": {"memory": "6Gi"}},
        "volumeMounts": [{"name": "data", "mountPath": "/data", "readOnly": False}]}],
        "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "pvc-a"}}]}),
        item("pvc-a", kind="PersistentVolumeClaim", spec={"resources": {"requests": {"storage": "8Gi"}}}),
        item("pvc-other", kind="PersistentVolumeClaim", namespace="other"),
        item("event-a", kind="Event", reason="FailedScheduling", type="Warning", count=2,
             involvedObject={"uid": "pod-a"})]
    raw[2]["metadata"]["name"] = "pvc-a"
    for value in raw:
        kind = value["kind"]
        observed = REFRESHED if kind == "PersistentVolumeClaim" else CAPTURED
        projected = collector._project(value, kind, resources[kind], observed)
        objects[projected["uid"]] = projected
    collector._links(objects, "evogene", "prod.east")
    return graph(objects)


async def test_collected_pod_volume_resolves_only_its_namespaced_claim(settings):
    result = await result_for(settings, collected_graph(),
        "MATCH (p:KubernetesObject)-[:HAS_VOLUMES]->(v:KubernetesVolume)"
        "-[:USES_PVC]->(c:KubernetesObject) "
        "RETURN p.name AS pod,v.name AS volume,c.uid AS claim")
    assert result["rows"] == [{"pod": "pod-a", "volume": "data", "claim": "pvc-a"}]


async def test_collected_container_resources_preserve_quantities_and_associations(settings):
    result = await result_for(settings, collected_graph(),
        "MATCH (p:KubernetesObject)-[:HAS_CONTAINER_RESOURCES]->(c:KubernetesContainerResources) "
        "RETURN c.container_name AS name,c.requests AS requests,c.limits AS limits")
    assert result["rows"] == [{"name": "worker", "requests": {"cpu": "1500m", "memory": "3Gi"},
                               "limits": {"memory": "6Gi"}}]
    assert {value.source_observed_at for value in origins(result, 0, "requests")} == {CAPTURED}


async def test_collected_event_keeps_native_involved_object_association(settings):
    result = await result_for(settings, collected_graph(),
        "MATCH (e:KubernetesObject)-[:INVOLVES]->(p:KubernetesObject) "
        "RETURN e.reason AS reason,e.event_count AS occurrences,p.uid AS involved")
    assert result["rows"] == [{"reason": "FailedScheduling", "occurrences": 2, "involved": "pod-a"}]


async def test_nested_claim_reference_retains_locator_and_target_capture_times(settings):
    result = await result_for(settings, collected_graph(),
        "MATCH (p:KubernetesObject)-[:HAS_VOLUMES]->(v:KubernetesVolume) "
        "RETURN v.pvc_reference AS claim")
    assert {value.source_observed_at for value in origins(result, 0, "claim")} == {CAPTURED, REFRESHED}


async def test_collected_service_port_keeps_owner_association_and_original_capture(settings):
    resource = standard()["sources"]["kubernetes"]["resources"]["Service"]
    objects = {uid: collector._project(item(uid, kind="Service", spec={"selector": {"app": ""},
        "ports": [{"name": "", "port": 80, "targetPort": "http"}]}), "Service", resource, captured)
        for uid, captured in (("service-a", CAPTURED), ("service-b", REFRESHED))}
    result = await result_for(settings, graph(objects),
        "MATCH (s:KubernetesObject)-[:HAS_SERVICE_PORTS]->(p:KubernetesServicePort) "
        "WHERE s.uid='service-a' RETURN s.name AS service,p.name AS name,p.port AS port,p.target_port_name AS target")
    assert result["rows"] == [{"service": "service-a", "name": "", "port": 80, "target": "http"}]
    assert {value.source_observed_at for value in origins(result, 0, "port")} == {CAPTURED}


async def test_collected_ingress_nested_backend_keeps_route_and_source_time(settings):
    resource = standard()["sources"]["kubernetes"]["resources"]["Ingress"]
    value = collector._project(item("ingress-a", kind="Ingress", spec={"rules": [{"host": "app.example",
        "http": {"paths": [{"path": "/", "pathType": "Prefix", "backend": {
            "service": {"name": "front", "port": {"number": 8080}}}}]}}]}), "Ingress", resource, CAPTURED)
    result = await result_for(settings, graph({"ingress-a": value}),
        "MATCH (i:KubernetesObject)-[:HAS_INGRESS_ROUTES]->(r:KubernetesIngressRoute)"
        "-[:HAS_BACKEND]->(b:KubernetesIngressBackend) "
        "RETURN r.host AS host,r.path AS path,b.service_name AS service,b.service_port_number AS port")
    assert result["rows"] == [{"host": "app.example", "path": "/", "service": "front", "port": 8080}]
    assert {value.source_observed_at for value in origins(result, 0, "port")} == {CAPTURED}
