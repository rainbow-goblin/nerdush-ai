"""Explicit native refresh keeps source isolation and retained query generations."""
from copy import deepcopy

import pytest

from nerdush.infrastructure_query.engine import InfrastructureQueryService
from nerdush.topology2.class_factory import from_mapping
from nerdush.topology2.collector_adapters import KubernetesAdapter
from nerdush.topology2.merge import reindex
from nerdush.topology2.query import GraphQueryService
from nerdush.topology2.records import Snapshot, to_mapping
from nerdush.topology2.repository import ResidentGraph, build_repository

from test_graph_enrichment_provenance import CAPTURED, REFRESHED, origins
from test_kubernetes_query_evidence import resource
from test_topology2_domain_collectors import policy, settings as settings

SCOPE = "refresh-evidence"
ASSET = "asset:sha256:" + "1" * 64


def domain(*, phase="Pending", captured=CAPTURED):
    return {"clusters": {"lab": {"id": "lab", "objects": {
        "pod-one": resource(captured=captured, phase=phase)}}},
        "acquisition": {"state": "ok", "observed_at": captured}}


@pytest.fixture
def runtime(settings, monkeypatch):
    topology = policy(settings)
    repository = build_repository(settings.checkmk, topology_settings=topology)
    snapshot = from_mapping(Snapshot, {
        "organization": {"id": "evogene", "name": "Evogene"},
        "hosts": {ASSET: {
            "asset": ASSET, "name": "static-host", "aliases": ["static-alias"],
            "identity_anchor": "product_uuid", "platform": "linux",
            "machine_type": "physical", "criticality": "test",
            "hardware": {"cpu": {"model": "Measured CPU", "vcpus": 4},
                         "ports": {"eth0": {"name": "eth0", "kind": "physical"}}},
            "resolution": {"branches": {"hardware.cpu": {"origins": {
                "model": {"source": "ansible_facts", "observed_at": CAPTURED,
                          "attempted_at": CAPTURED, "state": "ok"}}}}}}},
        "kubernetes": domain(),
    })
    reindex(snapshot, repository.reader.catalogue.declaration, generation="before-native-refresh")
    repository._resident = ResidentGraph(snapshot, "before-native-refresh", CAPTURED,
                                         "/retained/ansible-hosts")
    calls = []

    async def acquire(self, staged, options, standard, *, previous=None):
        assert staged is not previous
        assert staged.organization.id == "evogene"
        calls.append(previous)
        return domain(phase="Running", captured=REFRESHED)

    def forbidden(*args, **kwargs):
        raise AssertionError("native refresh recollected a host source")

    monkeypatch.setattr(KubernetesAdapter, "acquire", acquire)
    monkeypatch.setattr(repository.enricher, "collect_static", forbidden)
    monkeypatch.setattr(repository.enricher, "acquire", forbidden)
    monkeypatch.setattr(repository.enricher, "publish_inventory", forbidden)
    graph = GraphQueryService(repository, settings.agent.topology2_query,
                              observations=settings.agent.observations)
    graph.begin_scope(SCOPE)
    service = InfrastructureQueryService(graph, None, repository, priority=("cache",),
        enabled=lambda _: True, standard=settings.agent.interface_standard,
        settings=settings.agent.infrastructure_query, declaration=settings.agent.e0_declaration)
    return repository, service, calls


async def query(service, text, *, freshness="snapshot", parameters=None):
    preview = await service.query(text, freshness=freshness, parameters=parameters, scope=SCOPE)
    assert "result_ref" in preview, preview
    return service.result(preview["result_ref"], scope=SCOPE)


async def test_live_query_repins_native_generation_without_renewing_host_capture(runtime):
    repository, service, calls = runtime
    first = repository.capture()
    before = deepcopy(to_mapping(first.snapshot))
    saved = await query(service, "MATCH (p:KubernetesObject) RETURN p.phase AS phase")
    result = await query(service,
        "MATCH (h:Host {name:'static-alias'}), (p:KubernetesObject) "
        "RETURN h.name AS host,h.hardware.cpu.model AS cpu,p.phase AS phase", freshness="live")
    assert result["rows"] == [{"host": "static-host", "cpu": "Measured CPU", "phase": "Running"}]
    assert len(calls) == 1
    assert result["generation"] == repository.capture().generation != first.generation
    assert repository.capture().collected_at == CAPTURED
    assert repository.capture().inventory_path == first.inventory_path
    assert to_mapping(first.snapshot) == before
    assert {value.source_observed_at for value in origins(result, 0, "cpu")} == {CAPTURED}
    assert {value.source_observed_at for value in origins(result, 0, "phase")} == {REFRESHED}
    assert service.result(saved["result_ref"], scope=SCOPE)["rows"] == [{"phase": "Pending"}]
    assert "kubernetes" in result["source_attempts"]
    fallback = await service.graph.query({"query": "GET hosts\nColumns: name"}, scope=SCOPE)
    assert fallback["static_cache"]["observed_at"] == CAPTURED


@pytest.mark.parametrize("freshness", ["auto", "snapshot"])
async def test_ordinary_and_snapshot_queries_do_not_acquire_native_sources(runtime, freshness):
    repository, service, calls = runtime
    first = repository.capture()
    result = await query(service, "MATCH (p:KubernetesObject) RETURN p.phase AS phase", freshness=freshness)
    assert result["rows"] == [{"phase": "Pending"}]
    assert repository.capture() is first and calls == []


@pytest.mark.parametrize("text", [
    "MATCH (h:Host) RETURN h.name AS host",
    "MATCH path=(h:Host)-[:HAS_PORT]->(p:Port) RETURN nodes(path) AS nodes",
    "MATCH (s:Snapshot) UNWIND s.hosts AS h RETURN h.name AS host",
])
async def test_live_host_only_paths_do_not_refresh_unrelated_native_domains(runtime, text):
    repository, service, calls = runtime
    first = repository.capture()
    result = await query(service, text, freshness="live")
    assert result["rows"]
    assert calls == [] and repository.capture() is first


async def test_typed_retained_native_rows_and_host_match_keep_original_selection(runtime):
    repository, service, calls = runtime
    first = repository.capture()
    saved = await query(service, "MATCH (p:KubernetesObject) RETURN p AS pod")
    result = await query(service,
        "CALL topology.result($ref) YIELD row MATCH (h:Host) "
        "WITH row.pod AS pod,h RETURN pod.phase AS phase,h.name AS host",
        freshness="live", parameters={"ref": saved["result_ref"]})
    assert result["rows"] == [{"phase": "Pending", "host": "static-host"}]
    assert calls == [] and repository.capture() is first
    assert {value.source_observed_at for value in origins(result, 0, "phase")} == {CAPTURED}


async def test_pure_retained_query_does_not_acquire_even_when_live_requested(runtime):
    repository, service, calls = runtime
    first = repository.capture()
    saved = await query(service, "MATCH (p:KubernetesObject) RETURN p AS pod")
    result = await query(service,
        "CALL topology.result($ref) YIELD row RETURN row.pod.phase AS phase",
        freshness="live", parameters={"ref": saved["result_ref"]})
    assert result["rows"] == [{"phase": "Pending"}]
    assert calls == [] and repository.capture() is first


async def test_resident_only_service_never_acquires_native_sources(runtime):
    repository, service, calls = runtime
    first = repository.capture()
    service.resident_only = True
    result = await query(service, "MATCH (p:KubernetesObject) RETURN p.phase AS phase", freshness="live")
    assert result["rows"] == [{"phase": "Pending"}]
    assert calls == [] and repository.capture() is first


async def test_prepared_retained_rows_survive_native_generation_rebinding(runtime):
    _, service, calls = runtime
    saved = await query(service, "MATCH (h:Host) RETURN h.name AS host")
    result = await query(service,
        "CALL topology.result($ref) YIELD row MATCH (p:KubernetesObject) "
        "RETURN row.host AS host,p.phase AS phase", freshness="live",
        parameters={"ref": saved["result_ref"]})
    assert result["rows"] == [{"host": "static-host", "phase": "Running"}]
    assert len(calls) == 1


@pytest.mark.parametrize("text", [
    "MATCH (p:KubernetesObject) RETURN p.no_such_field AS value",
    "MATCH (p:KubernetesObject) RETURN unsupported_function(p) AS value",
    "CALL unknown.procedure() YIELD row MATCH (p:KubernetesObject) RETURN p.phase AS phase",
])
async def test_invalid_queries_never_start_native_acquisition(runtime, text):
    repository, service, calls = runtime
    first = repository.capture()
    result = await service.query(text, freshness="live", scope=SCOPE)
    assert "result_ref" not in result
    assert calls == [] and repository.capture() is first


async def test_invalid_prepared_row_projection_does_not_start_native_acquisition(runtime):
    repository, service, calls = runtime
    first = repository.capture()
    saved = await query(service, "MATCH (p:KubernetesObject) RETURN p AS pod")
    result = await service.query(
        "CALL topology.result($ref) YIELD row MATCH (p:KubernetesObject) "
        "RETURN row.no_such_field AS value", freshness="live",
        parameters={"ref": saved["result_ref"]}, scope=SCOPE)
    assert "result_ref" not in result
    assert calls == [] and repository.capture() is first


@pytest.mark.parametrize("text", [
    "MATCH (s:Snapshot) UNWIND s.kubernetes.clusters AS c UNWIND c.objects AS p RETURN p.phase AS phase",
    "MATCH (c:KubernetesCluster)-[:HAS_OBJECTS]->(p) RETURN p.phase AS phase",
])
async def test_validated_native_root_and_inferred_child_types_refresh_their_source(runtime, text):
    _, service, calls = runtime
    result = await query(service, text, freshness="live")
    assert result["rows"] == [{"phase": "Running"}] and len(calls) == 1


async def test_native_dependency_used_only_in_new_sort_alias_is_refreshed(runtime):
    _, service, calls = runtime
    result = await query(service,
        "MATCH (s:Snapshot) WITH s AS x ORDER BY size(x.kubernetes.clusters) RETURN 1 AS count",
        freshness="live")
    assert result["rows"] == [{"count": 1}] and len(calls) == 1


async def test_failed_live_acquisition_keeps_original_value_time_and_explains_coverage(runtime, monkeypatch):
    repository, service, calls = runtime
    first = repository.capture()

    async def failed(*args, **kwargs):
        calls.append("failed")
        raise RuntimeError("private-credential-payload")

    monkeypatch.setattr(KubernetesAdapter, "acquire", failed)
    result = await query(service, "MATCH (p:KubernetesObject) RETURN p.phase AS phase", freshness="live")
    assert result["rows"] == [{"phase": "Pending"}]
    assert {value.source_observed_at for value in origins(result, 0, "phase")} == {CAPTURED}
    assert result["query_complete"] is False
    assert any(issue["source"] == "kubernetes" for issue in result["issues"])
    assert "private-credential-payload" not in str(result)
    assert first.snapshot.kubernetes.acquisition.state == "ok"
    assert repository.capture().snapshot.kubernetes.acquisition.state == "failed"
    assert len(calls) == 1
