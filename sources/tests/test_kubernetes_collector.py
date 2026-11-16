"""Offline collector contracts, including the installed official client transport."""
from __future__ import annotations

import json
import logging
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from kubernetes import client
from kubernetes.client.rest import RESTResponse
from nerdush.topology2 import kubernetes as collector
from nerdush.topology2.records import (
    KubernetesDomain,
    KubernetesObject,
    Snapshot,
    from_mapping,
    to_mapping,
)
from urllib3.response import HTTPResponse


def standard(*kinds):
    spec = yaml.safe_load((Path(__file__).parents[1] / "YAML/enrichment.yml").read_text())["sources"]["kubernetes"]
    if kinds:
        spec["resources"] = {kind: spec["resources"][kind] for kind in kinds}
    return {"sources": {"kubernetes": spec}}


def settings(namespaces=()):
    cluster = SimpleNamespace(kubeconfig_file="/operator/kubeconfig", context="selected", name=None,
                              namespaces=list(namespaces))
    return SimpleNamespace(kubernetes=SimpleNamespace(clusters={"cluster-a": cluster},
        concurrency=2, request_timeout_seconds=3, page_size=1))


def item(uid="pod-a", kind="Pod", namespace="production", **fields):
    value = {"kind": kind, "apiVersion": "v1", "metadata": {"uid": uid, "name": uid,
        "resourceVersion": "123", "creationTimestamp": "2000-01-01T00:00:00Z"}}
    if kind not in {"Node", "Namespace", "PersistentVolume"}:
        value["metadata"]["namespace"] = namespace
    value.update(fields)
    return value


def page(*items, continuation="", version="123"):
    return {"metadata": {"resourceVersion": version, "continue": continuation}, "items": list(items)}


def transport(monkeypatch, responses, *, api=None):
    """Mock the HTTP boundary under real SDK request/auth/JSON handling."""
    api = api or client.ApiClient(configuration=client.Configuration(host="https://cluster.invalid"))
    api.configuration.api_key.setdefault("authorization", "Bearer fixture-token")
    calls = []
    answers = iter(responses)

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        return RESTResponse(HTTPResponse(body=json.dumps(body).encode(), status=status,
            headers={"content-type": "application/json"}, preload_content=True))

    monkeypatch.setattr(api.rest_client, "request", request)
    return api, calls


def test_actual_sdk_all_pages_auth_timeout_and_selected_projection(monkeypatch):
    api, calls = transport(monkeypatch, [page(item(), continuation="next"), page(item("pod-b"))])
    spec = standard("Pod")["sources"]["kubernetes"]["resources"]["Pod"]
    objects, observed = collector._list(api, "Pod", spec, None, settings().kubernetes, 1)
    assert set(objects) == {"pod-a", "pod-b"}
    assert len(calls) == 2
    assert calls[0][0] == "GET"
    assert calls[0][2]["_request_timeout"] == 3
    assert calls[0][2]["headers"]["authorization"] == "Bearer fixture-token"
    assert parse_qs(urlsplit(calls[1][1]).query) == {"limit": ["1"], "continue": ["next"]}
    assert observed != "2000-01-01T00:00:00Z"
    typed = from_mapping(KubernetesObject, objects["pod-a"])
    assert typed.uid == "pod-a"


def test_projection_excludes_secret_payloads_and_keeps_crash_reason():
    resource = standard("Pod")["sources"]["kubernetes"]["resources"]["Pod"]
    raw = item(spec={"nodeName": "node-a", "containers": [{"name": "app", "image": "public/image:v1",
        "env": [{"name": "PASSWORD", "value": "credential-sentinel"}],
        "args": ["credential-sentinel"], "command": ["credential-sentinel"]}]},
        status={"phase": "Running", "message": "credential-sentinel", "containerStatuses": [
            {"restartCount": 7, "state": {"waiting": {"reason": "CrashLoopBackOff", "message": "credential-sentinel"}}},
            {"restartCount": 3}], "conditions": [{"type": "Ready", "status": "False",
                "reason": "ContainersNotReady", "message": "credential-sentinel"}]})
    raw["metadata"]["annotations"] = {"kubectl.kubernetes.io/last-applied-configuration": "credential-sentinel"}
    projected = collector._project(raw, "Pod", resource, "2026-11-15T00:00:00Z")
    assert "credential-sentinel" not in json.dumps(projected)
    assert projected["phase"] == "Running"
    assert projected["waiting_reasons"] == ["CrashLoopBackOff"]
    assert projected["restart_count"] == 10
    assert projected["images"] == ["public/image:v1"]
    assert projected["conditions"] == [{"type": "Ready", "status": "False", "reason": "ContainersNotReady"}]
    assert to_mapping(from_mapping(KubernetesObject, projected))["node_name"] == "node-a"


def test_410_restarts_complete_list_without_mixing_generations(monkeypatch):
    api, calls = transport(monkeypatch, [page(item("discarded"), continuation="expired"),
        (410, {"message": "credential-sentinel"}), page(item("current"), version="456")])
    resource = standard("Pod")["sources"]["kubernetes"]["resources"]["Pod"]
    objects, _ = collector._list(api, "Pod", resource, None, settings().kubernetes, 1)
    assert set(objects) == {"current"}
    assert len(calls) == 3
    assert "continue" not in parse_qs(urlsplit(calls[2][1]).query)


@pytest.mark.parametrize("response,reason", [(401, "unauthorized"), (403, "forbidden"),
    (404, "unsupported"), (429, "rate_limited"), (410, "resource_version_expired")])
def test_api_errors_never_include_response_body(monkeypatch, response, reason):
    api, _ = transport(monkeypatch, [(response, {"message": "credential-sentinel"})])
    resource = standard("Pod")["sources"]["kubernetes"]["resources"]["Pod"]
    with pytest.raises(collector.AcquisitionError, match="^" + reason + "$"):
        collector._list(api, "Pod", resource, None, settings().kubernetes, 0)


@pytest.mark.parametrize("responses,reason", [
    ([page(item(), continuation="same"), page(item("other"), continuation="same")], "invalid_list_continuation"),
    ([page(item(), continuation="next"), page(item("other"), version="different")], "inconsistent_list_resource_version"),
    ([page(item(), item())], "duplicate_object_uid"),
    ([{"items": []}], "invalid_list_metadata")])
def test_invalid_page_sequences_fail_without_partial_publication(monkeypatch, responses, reason):
    api, _ = transport(monkeypatch, responses)
    resource = standard("Pod")["sources"]["kubernetes"]["resources"]["Pod"]
    with pytest.raises(collector.AcquisitionError, match=reason):
        collector._list(api, "Pod", resource, None, settings().kubernetes, 0)


@pytest.mark.asyncio
async def test_previous_snapshot_failed_scope_and_successful_deletion(monkeypatch):
    resource = standard("Pod")["sources"]["kubernetes"]["resources"]["Pod"]
    old = collector._project(item("old"), "Pod", resource, "2000-01-01T00:00:00Z")
    previous = from_mapping(Snapshot, {"organization": {"id": "evo", "name": "Evogene"},
        "kubernetes": {"clusters": {"cluster-a": {"id": "cluster-a", "objects": {"old": old}}}}})
    api, calls = transport(monkeypatch, [page(item("discarded"), continuation="next"),
        (403, {"message": "credential-sentinel"})])
    monkeypatch.setattr(collector, "_client", lambda cluster: api)
    result = await collector.acquire(previous, settings(), standard("Pod"), previous=previous)
    retained = result["clusters"]["cluster-a"]["objects"]
    assert set(retained) == {"old"}
    assert retained["old"]["sources"]["kubernetes"]["metadata"]["observed_at"] == "2000-01-01T00:00:00Z"
    origin = retained["old"]["resolution"]["branches"]["$record"]["origins"]["uid"]
    assert origin["state"] == "partial" and origin["observed_at"] == "2000-01-01T00:00:00Z"
    assert "credential-sentinel" not in json.dumps(result)
    assert len(calls) == 2
    assert from_mapping(KubernetesDomain, result).acquisition.state == "failed"
    api, _ = transport(monkeypatch, [page()])
    monkeypatch.setattr(collector, "_client", lambda cluster: api)
    result = await collector.acquire(previous, settings(), standard("Pod"), previous=previous)
    assert result["clusters"]["cluster-a"]["objects"] == {}
    assert result["acquisition"]["state"] == "ok"


@pytest.mark.asyncio
async def test_namespace_restriction_and_forbidden_sibling_isolation(monkeypatch):
    api, calls = transport(monkeypatch, [(403, {}), page(item(namespace="allowed")), page(item("other", namespace="second"))])
    monkeypatch.setattr(collector, "_client", lambda cluster: api)
    snapshot = from_mapping(Snapshot, {"organization": {"id": "evo", "name": "Evogene"}})
    result = await collector.acquire(snapshot, settings(["allowed", "second"]), standard("Node", "Pod"))
    assert result["acquisition"]["state"] == "partial"
    assert set(result["clusters"]["cluster-a"]["objects"]) == {"pod-a", "other"}
    assert [urlsplit(call[1]).path for call in calls] == ["/api/v1/nodes",
        "/api/v1/namespaces/allowed/pods", "/api/v1/namespaces/second/pods"]


@pytest.mark.asyncio
async def test_unreachable_or_unauthorized_api_stops_repeated_calls(monkeypatch):
    api, calls = transport(monkeypatch, [OSError("credential-sentinel")])
    monkeypatch.setattr(collector, "_client", lambda cluster: api)
    snapshot = from_mapping(Snapshot, {})
    result = await collector.acquire(snapshot, settings(), standard("Node", "Namespace", "Pod"))
    assert len(calls) == 1
    assert len(result["clusters"]["cluster-a"]["sources"]["kubernetes"]["coverage"]) == 3
    assert "credential-sentinel" not in json.dumps(result)


def test_exact_owner_and_node_links_are_cluster_scoped():
    resources = standard("Node", "Pod")["sources"]["kubernetes"]["resources"]
    node = collector._project(item("node-a", "Node"), "Node", resources["Node"], "old-time")
    pod = collector._project(item(spec={"nodeName": "node-a"}), "Pod", resources["Pod"], "new-time")
    pod["owner_uids"] = ["node-a", "uncollected-owner"]
    objects = {"node-a": node, "pod-a": pod}
    collector._links(objects, "evo", "cluster-a")
    reference = collector.EntityReference.parse(pod["node_reference"])
    assert dict(reference.scope) == {"organization_id": "evo", "cluster_id": "cluster-a"}
    assert dict(reference.key) == {"uid": "node-a"}
    assert len(pod["owner_references"]) == 1
    assert pod["owner_uids"] == ["node-a", "uncollected-owner"]
    other = deepcopy(node)
    other["uid"] = "node-b"
    objects["node-b"] = other
    collector._links(objects, "evo", "cluster-a")
    assert "node_reference" not in pod
    assert "node_reference" not in pod["resolution"]["branches"]["$record"]["origins"]
    collector._links({"pod-a": pod}, "evo", "cluster-a")
    assert "owner_references" not in pod
    assert "owner_references" not in pod["resolution"]["branches"]["$record"]["origins"]


def test_actual_kubeconfig_selected_context_tokenfile_and_read_only(monkeypatch, tmp_path):
    token = tmp_path / "token"
    token.write_text("kubeconfig-token")
    config = tmp_path / "config"
    original = yaml.safe_dump({"apiVersion": "v1", "kind": "Config", "current-context": "wrong",
        "contexts": [{"name": "selected", "context": {"cluster": "selected", "user": "selected"}},
                     {"name": "wrong", "context": {"cluster": "wrong", "user": "wrong"}}],
        "clusters": [{"name": "selected", "cluster": {"server": "https://selected.invalid"}},
                     {"name": "wrong", "cluster": {"server": "https://wrong.invalid"}}],
        "users": [{"name": "selected", "user": {"tokenFile": "token"}},
                  {"name": "wrong", "user": {"token": "wrong-token"}}]})
    config.write_text(original)
    cluster = SimpleNamespace(kubeconfig_file=str(config), context="selected")
    api = collector._client(cluster)
    try:
        assert api.configuration.auth_settings()["BearerToken"]["value"] == "Bearer kubeconfig-token"
        api, calls = transport(monkeypatch, [page()], api=api)
        # The helper preserves the actual kubeconfig-loaded credential.
        resource = standard("Pod")["sources"]["kubernetes"]["resources"]["Pod"]
        collector._list(api, "Pod", resource, None, settings().kubernetes, 0)
        assert calls[0][1].startswith("https://selected.invalid/")
        assert calls[0][2]["headers"]["authorization"] == "Bearer kubeconfig-token"
        assert config.read_text() == original
    finally:
        api.close()


@pytest.mark.asyncio
async def test_failed_namespace_list_drops_previous_namespaces_outside_new_scope(monkeypatch):
    old_objects = {uid: {"uid": uid, "name": uid, "kind": "Namespace", "api_version": "v1",
        "sources": {"kubernetes": {"metadata": {"observed_at": "2000-01-01T00:00:00Z"}}}}
        for uid in ("allowed", "excluded")}
    previous = from_mapping(Snapshot, {"organization": {"id": "evo", "name": "Evogene"},
        "kubernetes": {"clusters": {"cluster-a": {"id": "cluster-a", "objects": old_objects}}}})
    api, _ = transport(monkeypatch, [(403, {})])
    monkeypatch.setattr(collector, "_client", lambda cluster: api)
    result = await collector.acquire(previous, settings(["allowed"]), standard("Namespace"), previous=previous)
    objects = result["clusters"]["cluster-a"]["objects"]
    assert set(objects) == {"allowed"}
    # Older native baselines may have source metadata before field provenance
    # existed. Retention recovers that origin without stamping old data fresh.
    origin = objects["allowed"]["resolution"]["branches"]["$record"]["origins"]["uid"]
    assert origin["observed_at"] == "2000-01-01T00:00:00Z"
    assert origin["state"] == "partial"


def test_authentication_diagnostics_are_suppressed_initially_and_on_refresh(monkeypatch, caplog):
    from kubernetes import config

    def failed(**kwargs):
        logging.error("credential-sentinel")  # noqa: LOG015 - reproduce SDK auth diagnostics
        logging.getLogger("kubernetes.config").error("credential-sentinel")
        raise RuntimeError("credential-sentinel")

    monkeypatch.setattr(config, "load_kube_config", failed)
    with caplog.at_level(logging.ERROR), pytest.raises(collector.AcquisitionError, match="kubeconfig_authentication_failed"):
        collector._client(settings().kubernetes.clusters["cluster-a"])
    assert "credential-sentinel" not in caplog.text
    api, _ = transport(monkeypatch, [page()])

    def refresh(configuration):
        logging.error("credential-sentinel")  # noqa: LOG015 - reproduce SDK refresh diagnostics
        raise RuntimeError("credential-sentinel")

    api.configuration.refresh_api_key_hook = refresh
    with caplog.at_level(logging.ERROR), pytest.raises(collector.AcquisitionError, match="transport_failed"):
        collector._list(api, "Pod", standard("Pod")["sources"]["kubernetes"]["resources"]["Pod"], None, settings().kubernetes, 0)
    assert "credential-sentinel" not in caplog.text


@pytest.mark.parametrize("mutation", ["secrets", "unsafe_path", "unknown_destination"])
def test_resource_allowlist_rejects_credential_reads(mutation):
    spec = standard("Pod")["sources"]["kubernetes"]
    resource = spec["resources"]["Pod"]
    if mutation == "secrets":
        resource["resource"] = "secrets"
    elif mutation == "unsafe_path":
        resource["fields"]["phase"]["path"] = "spec.containers.env.value"
    else:
        resource["fields"]["unknown_field"] = {"path": "status.phase", "mode": "scalar"}
    with pytest.raises(ValueError):
        collector.validate(spec)


def test_pod_quantities_and_mounts_preserve_container_associations():
    resource = standard("Pod")["sources"]["kubernetes"]["resources"]["Pod"]
    raw = item(spec={"containers": [
        {"name": "web", "resources": {"requests": {"cpu": "250m", "memory": "512Mi"},
             "limits": {"cpu": "2", "memory": "1Gi", "nvidia.com/gpu": "1"}},
         "volumeMounts": [{"name": "storage", "mountPath": "/application/data", "readOnly": False,
                           "subPathExpr": "credential-sentinel"}]},
        {"name": "sidecar", "resources": {"requests": {"cpu": "0"}},
         "volumeMounts": [{"name": "storage", "mountPath": "/data", "readOnly": True}]}],
        "initContainers": [{"name": "prepare", "resources": {"limits": {"memory": "2Gi"}},
            "volumeMounts": [{"name": "storage", "mountPath": "/prepare"}]}],
        "ephemeralContainers": [{"name": "debug", "env": [{"value": "credential-sentinel"}]}],
        "volumes": [{"name": "storage", "persistentVolumeClaim": {"claimName": "dataset"}},
                    {"name": "credentials", "secret": {"secretName": "credential-sentinel"}}]})
    value = collector._project(raw, "Pod", resource, "2026-11-16T00:00:00Z")
    assert value["container_resources"] == [
        {"container_name": "web", "container_type": "regular", "requests": {"cpu": "250m", "memory": "512Mi"},
         "limits": {"cpu": "2", "memory": "1Gi", "nvidia.com/gpu": "1"}},
        {"container_name": "sidecar", "container_type": "regular", "requests": {"cpu": "0"}},
        {"container_name": "prepare", "container_type": "init", "limits": {"memory": "2Gi"}},
        {"container_name": "debug", "container_type": "ephemeral"}]
    assert value["volumes"] == [{"name": "storage", "pvc_name": "dataset"}, {"name": "credentials"}]
    mounts = value["volume_mounts"]
    assert [(mount["container_name"], mount["volume_name"], mount["mount_path"])
            for mount in mounts] == [("web", "storage", "/application/data"), ("sidecar", "storage", "/data"),
                                     ("prepare", "storage", "/prepare")]
    assert mounts[0]["read_only"] is False and mounts[1]["read_only"] is True
    assert "read_only" not in mounts[2]
    assert "credential-sentinel" not in json.dumps(value)
    typed = from_mapping(KubernetesObject, value)
    assert typed.container_resources[2].limits == {"memory": "2Gi"}
    assert typed.volume_mounts[2].read_only is None


def test_events_keep_native_count_times_and_exact_involved_uid_without_messages():
    resource = standard("Event")["sources"]["kubernetes"]["resources"]["Event"]
    raw = item("event-a", "Event", reason="FailedScheduling", type="Warning", count=7,
        involvedObject={"uid": "pod-a", "name": "ambiguous-name", "fieldPath": "credential-sentinel"},
        firstTimestamp="2026-11-15T20:00:00Z", lastTimestamp="2026-11-15T21:00:00Z",
        eventTime="2026-11-15T20:00:00.123456Z",
        series={"count": 9, "lastObservedTime": "2026-11-15T22:00:00Z"}, message="credential-sentinel")
    value = collector._project(raw, "Event", resource, "2026-11-16T00:00:00Z")
    assert value["reason"] == "FailedScheduling"
    assert value["event_type"] == "Warning"
    assert value["event_count"] == 7 and value["event_series_count"] == 9
    assert value["event_object_uid"] == "pod-a"
    assert value["event_last_timestamp"] == "2026-11-15T21:00:00Z"
    assert value["event_series_last_timestamp"] == "2026-11-15T22:00:00Z"
    assert value["sources"]["kubernetes"]["metadata"]["observed_at"] == "2026-11-16T00:00:00Z"
    assert "credential-sentinel" not in json.dumps(value)
    assert from_mapping(KubernetesObject, value).event_count == 7


def test_events_and_claim_links_require_exact_scope_and_clear_stale_references():
    resources = standard("Pod", "Event", "PersistentVolumeClaim")["sources"]["kubernetes"]["resources"]
    pod = collector._project(item(spec={"containers": [], "volumes": [
        {"name": "storage", "persistentVolumeClaim": {"claimName": "dataset"}}]}),
        "Pod", resources["Pod"], "2026-11-16T00:00:00Z")
    claim_raw = item("claim-a", "PersistentVolumeClaim")
    claim_raw["metadata"]["name"] = "dataset"
    claim = collector._project(claim_raw, "PersistentVolumeClaim", resources["PersistentVolumeClaim"],
                               "2026-11-15T00:00:00Z")
    event = collector._project(item("event-a", "Event", involvedObject={"uid": "pod-a"}),
                               "Event", resources["Event"], "2026-11-16T00:00:00Z")
    objects = {"pod-a": pod, "claim-a": claim, "event-a": event}
    collector._links(objects, "evo", "cluster-a")
    assert dict(collector.EntityReference.parse(pod["volumes"][0]["pvc_reference"]).key) == {"uid": "claim-a"}
    assert dict(collector.EntityReference.parse(event["event_reference"]).key) == {"uid": "pod-a"}
    contributors = pod["resolution"]["branches"]["$record"]["origins"]["volumes.0.pvc_reference"]["contributors"]
    assert {origin["observed_at"] for origin in contributors} == {"2026-11-16T00:00:00Z", "2026-11-15T00:00:00Z"}
    claim["namespace"] = "different"
    collector._links({"pod-a": pod, "claim-a": claim}, "evo", "cluster-a")
    assert "pvc_reference" not in pod["volumes"][0]
    assert not any(path.endswith(".pvc_reference") for path in pod["resolution"]["branches"]["$record"]["origins"])
    collector._links({"event-a": event}, "evo", "cluster-a")
    assert event["event_object_uid"] == "pod-a" and "event_reference" not in event
    assert "event_reference" not in event["resolution"]["branches"]["$record"]["origins"]


def test_each_volume_link_keeps_only_its_own_claim_capture_time():
    resources = standard("Pod", "PersistentVolumeClaim")["sources"]["kubernetes"]["resources"]
    pod = collector._project(item(spec={"containers": [], "volumes": [
        {"name": "first", "persistentVolumeClaim": {"claimName": "dataset-a"}},
        {"name": "second", "persistentVolumeClaim": {"claimName": "dataset-b"}}]}),
        "Pod", resources["Pod"], "2026-11-16T00:00:00Z")
    objects = {"pod-a": pod}
    for uid, name, captured in (("claim-a", "dataset-a", "2026-11-14T00:00:00Z"),
                                ("claim-b", "dataset-b", "2026-11-15T00:00:00Z")):
        raw = item(uid, "PersistentVolumeClaim")
        raw["metadata"]["name"] = name
        objects[uid] = collector._project(raw, "PersistentVolumeClaim", resources["PersistentVolumeClaim"], captured)
    collector._links(objects, "evo", "cluster-a")
    origins = pod["resolution"]["branches"]["$record"]["origins"]
    for ordinal, expected in ((0, "2026-11-14T00:00:00Z"), (1, "2026-11-15T00:00:00Z")):
        selected = origins[f"volumes.{ordinal}.pvc_reference"]["contributors"]
        assert {origin["observed_at"] for origin in selected} == {"2026-11-16T00:00:00Z", expected}
    pod["volumes"] = [pod["volumes"][1]]
    collector._links(objects, "evo", "cluster-a")
    assert "volumes.1.pvc_reference" not in origins
    assert {origin["observed_at"] for origin in origins["volumes.0.pvc_reference"]["contributors"]} == {
        "2026-11-16T00:00:00Z", "2026-11-15T00:00:00Z"}


@pytest.mark.asyncio
async def test_event_forbidden_scope_retains_prior_events_without_losing_fresh_pods(monkeypatch):
    resource = standard("Event")["sources"]["kubernetes"]["resources"]["Event"]
    old_event = collector._project(item("event-a", "Event", reason="FailedMount", count=2),
                                   "Event", resource, "2026-11-15T00:00:00Z")
    previous = from_mapping(Snapshot, {"organization": {"id": "evo", "name": "Evogene"},
        "kubernetes": {"clusters": {"cluster-a": {"id": "cluster-a", "objects": {"event-a": old_event}}}}})
    api, calls = transport(monkeypatch, [page(item()), (403, {"message": "credential-sentinel"})])
    monkeypatch.setattr(collector, "_client", lambda cluster: api)
    result = await collector.acquire(previous, settings(), standard("Pod", "Event"), previous=previous)
    cluster = result["clusters"]["cluster-a"]
    assert set(cluster["objects"]) == {"pod-a", "event-a"}
    assert cluster["sources"]["kubernetes"]["coverage"]["Event"]["state"] == "forbidden"
    assert cluster["objects"]["event-a"]["event_count"] == 2
    assert cluster["objects"]["event-a"]["sources"]["kubernetes"]["metadata"]["observed_at"] == "2026-11-15T00:00:00Z"
    assert [urlsplit(call[1]).path for call in calls] == ["/api/v1/pods", "/api/v1/events"]
    assert from_mapping(KubernetesDomain, result).acquisition.state == "partial"


def test_projection_declaration_rejects_type_mismatch_and_bad_list_version(monkeypatch):
    spec = standard("Pod")["sources"]["kubernetes"]
    spec["resources"]["Pod"]["fields"]["phase"]["mode"] = "containers"
    with pytest.raises(ValueError, match="declared field type"):
        collector.validate(spec)
    api, _ = transport(monkeypatch, [page(version=None)])
    with pytest.raises(collector.AcquisitionError, match="invalid_list_resource_version"):
        collector._list(api, "Pod", standard("Pod")["sources"]["kubernetes"]["resources"]["Pod"],
                        None, settings().kubernetes, 0)
