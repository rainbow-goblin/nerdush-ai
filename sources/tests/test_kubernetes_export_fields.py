"""Curated native fields remain typed, lossless and safe at domain validation."""
import json

import pytest

from nerdush.topology2 import kubernetes as collector
from nerdush.topology2.class_factory import default_declaration
from nerdush.topology2.records import KubernetesDomain, KubernetesObject, Snapshot, from_mapping

from test_kubernetes_collector import item, page, settings, standard, transport

CAPTURED = "2026-11-16T00:00:00Z"


def project(raw):
    kind = raw["kind"]
    result = collector._project(raw, kind, standard()["sources"]["kubernetes"]["resources"][kind], CAPTURED)
    assert not default_declaration().check_record("KubernetesObject", result)
    return result


async def test_empty_labels_pass_the_real_collection_and_canonical_domain_boundary(monkeypatch):
    node = item("node-a", kind="Node")
    node["metadata"]["labels"] = {"node-role.kubernetes.io/control-plane": ""}
    api, _ = transport(monkeypatch, [page(node)])
    result = await collector.acquire(Snapshot(), settings(), standard("Node"), client_factory=lambda _: api)
    assert result["acquisition"]["state"] == "ok"
    assert not default_declaration().check_record("KubernetesDomain", result)
    typed = from_mapping(KubernetesDomain, result)
    assert typed.clusters["cluster-a"].objects["node-a"].labels == {"node-role.kubernetes.io/control-plane": ""}
    # The fix belongs to the label-value contract; identity strings remain strict.
    assert default_declaration().check_field("Host", "name", "")


async def test_failed_collection_serializes_absent_observations_without_fabricating_times(monkeypatch):
    api, _ = transport(monkeypatch, [(403, {})])
    result = await collector.acquire(Snapshot(), settings(), standard("Node"), client_factory=lambda _: api)
    assert result["acquisition"]["state"] == "failed"
    assert "observed_at" not in result["acquisition"]
    cluster = result["clusters"]["cluster-a"]
    evidence = cluster["sources"]["kubernetes"]
    assert "observed_at" not in evidence["metadata"]
    assert "observed_at" not in evidence["coverage"]["Node"]
    assert not default_declaration().check_record("KubernetesDomain", result)
    assert from_mapping(KubernetesDomain, result).acquisition.observed_at is None


def test_sparse_source_serialization_preserves_empty_zero_false_and_required_null_errors():
    assert collector._without_null_fields({"missing": None, "empty": "", "map": {}, "list": [], "zero": 0,
        "false": False, "nested": {"missing": None, "value": ""}}) == {
            "empty": "", "map": {}, "list": [], "zero": 0, "false": False, "nested": {"value": ""}}
    with pytest.raises(collector.AcquisitionError):
        collector._service_ports([{"port": None}])


def test_cronjob_and_job_fields_keep_native_false_zero_and_unknown_distinct():
    cron = project(item("cron-a", kind="CronJob", spec={"schedule": "*/5 * * * *", "timeZone": "Asia/Jerusalem", "suspend": False},
        status={"lastScheduleTime": CAPTURED, "lastSuccessfulTime": None}))
    assert cron["cron_schedule"] == "*/5 * * * *" and cron["cron_suspended"] is False
    assert cron["cron_time_zone"] == "Asia/Jerusalem"
    assert cron["cron_last_schedule_time"] == CAPTURED
    assert "cron_last_successful_time" not in cron
    assert "cron_time_zone" not in project(item("cron-unknown", kind="CronJob", spec={"schedule": "0 0 * * *"}))
    job = project(item("job-a", kind="Job", spec={"completions": 2, "parallelism": 0},
        status={"active": 0, "succeeded": 0, "failed": None, "startTime": CAPTURED, "completionTime": None}))
    assert {key: job[key] for key in ("job_active", "job_succeeded", "job_completions", "job_parallelism")} == {
        "job_active": 0, "job_succeeded": 0, "job_completions": 2, "job_parallelism": 0}
    assert "job_failed" not in job and "job_completion_time" not in job
    assert job["job_start_time"] == CAPTURED


def test_service_ports_and_selectors_keep_named_numeric_and_empty_values_associated():
    service = project(item("service-a", kind="Service", spec={"selector": {"app": "", "tier": "web"},
        "ports": [{"name": "", "port": 80, "targetPort": "http", "protocol": "TCP", "nodePort": 0},
                  {"name": "tls", "port": 443, "targetPort": 8443, "appProtocol": "https"}]}))
    assert service["service_selector"] == {"app": "", "tier": "web"}
    assert service["service_ports"] == [
        {"name": "", "port": 80, "target_port_name": "http", "protocol": "TCP", "node_port": 0},
        {"name": "tls", "port": 443, "target_port_number": 8443, "app_protocol": "https"}]
    assert from_mapping(KubernetesObject, service).service_ports[0].node_port == 0


def test_ingress_preserves_host_path_backend_association_and_public_tls_hosts_only():
    ingress = project(item("ingress-a", kind="Ingress", spec={"ingressClassName": "nginx",
        "defaultBackend": {"service": {"name": "fallback", "port": {"number": 80}}},
        "rules": [{"host": "app.example", "http": {"paths": [
            {"path": "/", "pathType": "Prefix", "backend": {"service": {"name": "front", "port": {"name": "http"}}}},
            {"path": "/assets", "pathType": "Exact", "backend": {"resource": {
                "apiGroup": "storage.example", "kind": "Bucket", "name": "public-assets"}}}]}},
            {"host": "", "http": {"paths": [{"path": "", "pathType": "ImplementationSpecific",
                "backend": {"resource": {"apiGroup": None, "kind": "Secret", "name": "metadata-reference"}}}]}}],
        "tls": [{"hosts": ["app.example"], "secretName": "credential-sentinel"}]}))
    assert ingress["ingress_default_backend"] == {"service_name": "fallback", "service_port_number": 80}
    assert ingress["ingress_routes"][0] == {"host": "app.example", "path": "/", "path_type": "Prefix",
        "backend": {"service_name": "front", "service_port_name": "http"}}
    assert ingress["ingress_routes"][1]["backend"] == {
        "resource_api_group": "storage.example", "resource_kind": "Bucket", "resource_name": "public-assets"}
    assert ingress["ingress_routes"][2] == {"host": "", "path": "", "path_type": "ImplementationSpecific",
        "backend": {"resource_kind": "Secret", "resource_name": "metadata-reference"}}
    assert ingress["ingress_tls_hosts"] == ["app.example"] and ingress["ingress_class"] == "nginx"
    assert "credential-sentinel" not in json.dumps(ingress)


@pytest.mark.parametrize("backend", [{"service": {"name": "front", "port": {}}},
    {"service": {"name": "front", "port": {"number": 80, "name": "http"}}},
    {"service": {"name": "front", "port": {"number": True}}},
    {"resource": {"kind": "Bucket"}}])
def test_ingress_backend_contract_rejects_incomplete_or_type_confused_native_identity(backend):
    with pytest.raises(collector.AcquisitionError):
        collector._ingress_backend(backend)
