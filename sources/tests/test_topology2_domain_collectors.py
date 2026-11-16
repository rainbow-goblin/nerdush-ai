"""Native domains publish through the existing resident generation boundary."""
from copy import deepcopy
from pathlib import Path
import asyncio

import pytest

from nerdush.config import Topology2QuerySettings, TopologyCollectorSettings, load_settings
from nerdush.infrastructure_query.engine import InfrastructureQueryService
from nerdush.topology2 import enrichment as enrichment_module
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.collector_adapters import KubernetesAdapter
from nerdush.topology2.enrichment import GraphEnricher
from nerdush.topology2.query import GraphQueryService
from nerdush.topology2.records import Snapshot, to_mapping
from nerdush.topology2.repository import build_repository


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "domain-collector-test")
    return load_settings(Path(__file__).parents[1] / "config.yml")


def domain(uid="pod-one"):
    return {"clusters": {"lab": {"id": "lab", "objects": {
        uid: {"uid": uid, "api_version": "v1", "kind": "Pod", "name": "worker", "namespace": "lab"},
    }}}, "acquisition": {"state": "ok", "observed_at": "2026-11-15T00:00:00Z"}}


def policy(settings):
    topology = settings.topology.model_copy(deep=True)
    topology.collectors = TopologyCollectorSettings(check_mk=False, kubernetes=True)
    topology.enrichment.source_priority = ["kubernetes"]
    return topology


async def test_native_domain_needs_no_host_inventory_and_replaces_only_new_generation(settings, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("native API inventory tried to resolve Ansible hosts")

    monkeypatch.setattr(enrichment_module, "resolve_inventory", forbidden)
    captures = [domain(), domain("pod-two")]

    async def acquire(self, snapshot, topology, standard, *, previous=None):
        assert snapshot.organization.id == "evogene"
        return captures.pop(0)

    monkeypatch.setattr(KubernetesAdapter, "acquire", acquire)
    repository = build_repository(settings.checkmk, topology_settings=policy(settings))
    repository.organization = ("evogene", settings.organizations["evogene"])
    first = await repository.initialize()
    identity = await repository.resolve_entity_identity("worker", kind="KubernetesObject", scope={"cluster_id": "lab"})
    assert identity["status"] == "verified"
    assert identity["identity"]["scope"] == {"organization_id": "evogene", "cluster_id": "lab"}
    assert not first.snapshot.hosts and not first.snapshot.monitoring_targets
    assert to_mapping(first.snapshot.kubernetes)["acquisition"]["state"] == "ok"
    infra = InfrastructureQueryService(GraphQueryService(repository, Topology2QuerySettings()), None, repository,
        priority=["cache"], enabled=lambda _: True, standard=settings.agent.interface_standard,
        settings=settings.agent.infrastructure_query)
    answer = await infra.query("MATCH (p:KubernetesObject {kind:'Pod'}) RETURN p.name AS pod,p.namespace AS namespace", scope="turn")
    assert answer["rows"] == [{"pod": "worker", "namespace": "lab"}]
    assert answer["query_complete"]
    retained = infra.result(answer["result_ref"], scope="turn")
    assert identity["reference"] in retained["entity_references"]
    monkeypatch.setattr(repository.enricher, "collect_static", forbidden)
    monkeypatch.setattr(repository.enricher, "acquire", forbidden)
    second = await repository.refresh_domains(sources=("kubernetes",))
    assert first.generation != second.generation
    assert second.collected_at == first.collected_at
    assert second.inventory_path == first.inventory_path
    assert set(first.snapshot.kubernetes.clusters["lab"].objects) == {"pod-one"}
    assert set(second.snapshot.kubernetes.clusters["lab"].objects) == {"pod-two"}
    assert not second.snapshot.indexes.entities.lookup(identity["reference"])


async def test_failed_domain_refresh_retains_original_observation_and_pinned_state(settings, monkeypatch):
    async def acquire(self, snapshot, topology, standard, *, previous=None):
        return domain()

    monkeypatch.setattr(KubernetesAdapter, "acquire", acquire)
    repository = build_repository(settings.checkmk, topology_settings=policy(settings))
    repository.organization = ("evogene", settings.organizations["evogene"])
    first = await repository.initialize()
    first_values = deepcopy(to_mapping(first.snapshot.kubernetes))

    async def failed(*args, **kwargs):
        raise RuntimeError("credential-payload-must-never-be-returned")

    monkeypatch.setattr(KubernetesAdapter, "acquire", failed)
    second = await repository.refresh_domains(sources=("kubernetes",))
    assert to_mapping(first.snapshot.kubernetes) == first_values
    assert to_mapping(second.snapshot.kubernetes.clusters["lab"]) == first_values["clusters"]["lab"]
    assert second.snapshot.kubernetes.acquisition.observed_at == "2026-11-15T00:00:00Z"
    assert second.snapshot.kubernetes.acquisition.attempted_at
    assert second.snapshot.kubernetes.acquisition.state == "failed"
    assert second.snapshot.source_failures["kubernetes"] == "RuntimeError"
    assert "credential-payload" not in str(to_mapping(second.snapshot.kubernetes))
    monkeypatch.setattr(KubernetesAdapter, "acquire", acquire)
    recovered = await repository.refresh_domains(sources=("kubernetes",))
    assert recovered.snapshot.kubernetes.acquisition.state == "ok"
    assert "kubernetes" not in recovered.snapshot.source_failures
    assert second.snapshot.source_failures["kubernetes"] == "RuntimeError"


async def test_disabled_domain_source_is_not_acquired_or_carried_forward(settings, monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("disabled source was acquired")

    monkeypatch.setattr(KubernetesAdapter, "acquire", forbidden)
    topology = settings.topology.model_copy(deep=True)
    topology.collectors = TopologyCollectorSettings()
    enricher = GraphEnricher(topology, default_catalogue().declaration)
    snapshot = Snapshot()
    await enricher.collect_domains(snapshot)
    assert not snapshot.kubernetes.clusters
    assert snapshot.kubernetes.acquisition.state == "not_configured"


async def test_domain_cancellation_propagates_without_publishing_or_mutating_previous(settings, monkeypatch):
    from nerdush.topology2.records import KubernetesDomain, from_mapping

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(KubernetesAdapter, "acquire", cancelled)
    enricher = GraphEnricher(policy(settings), default_catalogue().declaration)
    previous = Snapshot(kubernetes=from_mapping(KubernetesDomain, domain()))
    before = deepcopy(to_mapping(previous.kubernetes))
    staged = Snapshot()
    with pytest.raises(asyncio.CancelledError):
        await enricher.collect_domains(staged, previous)
    assert to_mapping(previous.kubernetes) == before
    assert not staged.kubernetes.clusters


async def test_disabled_domain_refresh_is_a_noop_and_selection_cannot_start_host_sources(settings, monkeypatch):
    async def acquire(self, snapshot, topology, standard, *, previous=None):
        return domain()

    monkeypatch.setattr(KubernetesAdapter, "acquire", acquire)
    repository = build_repository(settings.checkmk, topology_settings=policy(settings))
    repository.organization = ("evogene", settings.organizations["evogene"])
    previous = await repository.initialize()
    repository.enricher.settings.collectors.kubernetes = False
    assert await repository.refresh_domains(sources=("kubernetes",)) is previous
    with pytest.raises(ValueError, match="crosses collection phases"):
        await repository.refresh_domains(sources=("check_mk",))
    with pytest.raises(ValueError, match="unknown topology collector"):
        await repository.refresh_domains(sources=("not_registered",))
    assert repository.capture() is previous


@pytest.mark.parametrize("failure", ["cancelled", "reindex"])
async def test_source_refresh_never_publishes_a_cancelled_or_invalid_generation(failure, settings, monkeypatch):
    from nerdush.topology2 import repository as repository_module

    async def acquire(self, snapshot, topology, standard, *, previous=None):
        return domain()

    monkeypatch.setattr(KubernetesAdapter, "acquire", acquire)
    repository = build_repository(settings.checkmk, topology_settings=policy(settings))
    repository.organization = ("evogene", settings.organizations["evogene"])
    previous = await repository.initialize()
    before = deepcopy(to_mapping(previous.snapshot.kubernetes))

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError

    def broken_index(snapshot, *args, **kwargs):
        snapshot.kubernetes.clusters.clear()
        raise ValueError("index construction failed")

    if failure == "cancelled":
        monkeypatch.setattr(KubernetesAdapter, "acquire", cancelled)
    else:
        monkeypatch.setattr(repository_module, "reindex", broken_index)
    with pytest.raises(asyncio.CancelledError if failure == "cancelled" else ValueError):
        await repository.refresh_domains(sources=("kubernetes",))
    assert repository.capture() is previous
    assert to_mapping(previous.snapshot.kubernetes) == before


async def test_first_domain_failure_is_visible_without_asserting_empty_success(settings, monkeypatch):
    async def failed(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(KubernetesAdapter, "acquire", failed)
    repository = build_repository(settings.checkmk, topology_settings=policy(settings))
    repository.organization = ("evogene", settings.organizations["evogene"])
    resident = await repository.initialize()
    assert repository.ready and not resident.snapshot.hosts
    assert resident.snapshot.kubernetes.acquisition.state == "failed"
    infra = InfrastructureQueryService(GraphQueryService(repository, Topology2QuerySettings()), None, repository,
        priority=["cache"], enabled=lambda _: True, standard=settings.agent.interface_standard,
        settings=settings.agent.infrastructure_query)
    answer = await infra.query("MATCH (p:KubernetesObject) RETURN count(p) AS pods", scope="turn")
    assert not answer["query_complete"]
    assert any(issue.get("source") == "kubernetes" for issue in answer["issues"])
