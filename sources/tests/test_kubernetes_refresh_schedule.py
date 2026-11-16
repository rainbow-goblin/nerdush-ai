"""Exercise the real per-organization JobQueue callback without external services."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nerdush.config import KubernetesSettings, TopologyCollectorSettings, load_settings
from nerdush.organization import organization_id
from nerdush.telegram.app import schedule_kubernetes_refresh


class Queue:
    def __init__(self):
        self.jobs = {}

    def get_jobs_by_name(self, name):
        return [self.jobs[name]] if name in self.jobs else []

    def run_once(self, callback, *, when, name, job_kwargs):
        self.jobs[name] = SimpleNamespace(callback=callback, when=when, job_kwargs=job_kwargs)


def bundle(*, interval=60, enabled=True, configured=True, topology_enabled=True):
    kubernetes = KubernetesSettings(refresh_interval_seconds=interval, clusters={
        "production": {"kubeconfig_file": "/opt/nerdush/credentials/kubeconfig", "context": "explicit"},
    } if configured else {})
    topology = SimpleNamespace(enabled=topology_enabled,
        collectors=TopologyCollectorSettings(kubernetes=enabled), kubernetes=kubernetes)
    return SimpleNamespace(settings=SimpleNamespace(topology=topology,
        agent=SimpleNamespace(topology2_query=SimpleNamespace(refresh_min_delay_seconds=1))),
        topology2=SimpleNamespace(
            refresh_domains=AsyncMock(return_value=SimpleNamespace(generation="new-domain-generation")),
            refresh=AsyncMock(side_effect=AssertionError("host inventory was recollected"))))


def application():
    return SimpleNamespace(job_queue=Queue(), running=True)


@pytest.mark.parametrize("updates", [
    {"interval": 0}, {"enabled": False}, {"configured": False}, {"topology_enabled": False},
])
def test_disabled_or_unconfigured_source_has_no_job_queue_requirement(updates):
    schedule_kubernetes_refresh(SimpleNamespace(job_queue=None), SimpleNamespace(organizations={"one": bundle(**updates)}))


def test_enabled_source_requires_job_queue():
    with pytest.raises(RuntimeError, match="JobQueue is unavailable"):
        schedule_kubernetes_refresh(SimpleNamespace(job_queue=None), SimpleNamespace(organizations={"one": bundle()}))


@pytest.mark.parametrize("enabled", [False, True])
def test_user_configuration_schedules_only_after_explicit_opt_in_without_reading_credentials(monkeypatch, enabled):
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "kubernetes-schedule-test")
    settings = load_settings(Path(__file__).parents[1] / "config.yml")
    assert not settings.topology.collectors.enabled("kubernetes")
    settings.topology.collectors = settings.topology.collectors.model_copy(update={"kubernetes": enabled})
    source = SimpleNamespace(settings=settings.for_organization("evogene"),
                             topology2=SimpleNamespace(refresh_domains=AsyncMock()))
    app = application()
    schedule_kubernetes_refresh(app, SimpleNamespace(organizations={"evogene": source}))
    assert set(app.job_queue.jobs) == ({"topology2-kubernetes-refresh:evogene"} if enabled else set())
    if enabled:
        assert app.job_queue.jobs["topology2-kubernetes-refresh:evogene"].when == 60
    source.topology2.refresh_domains.assert_not_called()


async def test_each_organization_has_one_independent_interval_and_scoped_refresh():
    first, second = bundle(interval=5), bundle(interval=17)
    calls = []

    async def acquired(*, sources):
        calls.append((organization_id(), sources))
        return SimpleNamespace(generation="refreshed")

    first.topology2.refresh_domains.side_effect = acquired
    second.topology2.refresh_domains.side_effect = acquired
    container = SimpleNamespace(organizations={"first": first, "second": second})
    app = application()
    schedule_kubernetes_refresh(app, container)
    schedule_kubernetes_refresh(app, container)
    assert {name: job.when for name, job in app.job_queue.jobs.items()} == {
        "topology2-kubernetes-refresh:first": 5,
        "topology2-kubernetes-refresh:second": 17,
    }
    for name in tuple(app.job_queue.jobs):
        current = app.job_queue.jobs.pop(name)
        assert current.job_kwargs == {"misfire_grace_time": None}
        await current.callback(SimpleNamespace(application=app))
    assert calls == [("first", ("kubernetes",)), ("second", ("kubernetes",))]
    assert organization_id() is None
    assert len(app.job_queue.jobs) == 2
    assert 1 <= app.job_queue.jobs["topology2-kubernetes-refresh:first"].when <= 5
    assert 1 <= app.job_queue.jobs["topology2-kubernetes-refresh:second"].when <= 17
    first.topology2.refresh.assert_not_called()
    second.topology2.refresh.assert_not_called()


async def test_failed_refresh_retries_but_cancellation_retires_the_chain():
    source = bundle()
    app = application()
    schedule_kubernetes_refresh(app, SimpleNamespace(organizations={"one": source}))
    name = "topology2-kubernetes-refresh:one"
    source.topology2.refresh_domains.side_effect = RuntimeError("simulated transport failure")
    await app.job_queue.jobs.pop(name).callback(SimpleNamespace(application=app))
    assert name in app.job_queue.jobs
    source.topology2.refresh_domains.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await app.job_queue.jobs.pop(name).callback(SimpleNamespace(application=app))
    assert not app.job_queue.jobs
    assert organization_id() is None


async def test_disabling_source_during_collection_prevents_another_poll():
    source = bundle()
    app = application()

    async def acquired(*, sources):
        source.settings.topology.collectors = TopologyCollectorSettings(kubernetes=False)
        return SimpleNamespace(generation="finished")

    source.topology2.refresh_domains.side_effect = acquired
    schedule_kubernetes_refresh(app, SimpleNamespace(organizations={"one": source}))
    await app.job_queue.jobs.pop("topology2-kubernetes-refresh:one").callback(SimpleNamespace(application=app))
    assert not app.job_queue.jobs


async def test_shutdown_prevents_pending_collection_and_rescheduling():
    source = bundle()
    app = application()
    schedule_kubernetes_refresh(app, SimpleNamespace(organizations={"one": source}))
    app.running = False
    await app.job_queue.jobs.pop("topology2-kubernetes-refresh:one").callback(SimpleNamespace(application=app))
    source.topology2.refresh_domains.assert_not_called()
    assert not app.job_queue.jobs
