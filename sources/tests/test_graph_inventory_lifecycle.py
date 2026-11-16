"""Verify generation isolation between resident graphs and connection inventory."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from nerdush.config import GraphEnrichmentSettings, TopologySettings
from nerdush.infrastructure_query.collectors import FixedCollectorAdapter
from nerdush.topology2 import connection_inventory as connections
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.enrichment import GraphEnricher
from nerdush.topology2.model import Snapshot
from nerdush.topology2.records import Host
from nerdush.topology2.repository import Topology2Repository
from nerdush.topology2.sources import RawData


@pytest.fixture
def settings(tmp_path):
    """Use an operator YAML baseline, so resolver failures cannot silently fall back."""
    baseline = tmp_path / "hosts.yml"
    baseline.write_text("all:\n  hosts:\n    srv:\n      ansible_host: 192.0.2.1\n")
    return TopologySettings(ansible_inventory_baseline=str(baseline),
        runtime_inventory_path=str(tmp_path / "ansible-hosts"),
        inventory_lock_path=str(tmp_path / ".ansible-hosts.lock"), service_probes_enabled=False,
        enrichment=GraphEnrichmentSettings(enabled=True,
            standard_file=str(Path(__file__).parents[1] / "YAML/enrichment.yml"),
            source_priority=["checkmk", "ansible_facts", "netconf", "snmp"],
            sources={"ansible_facts": True, "netconf": True, "snmp": True},
            include_inventory_hosts=True, concurrency=2, host_timeout_seconds=30, inventory_timeout_seconds=5))


@pytest.fixture
def validator(monkeypatch):
    """Validate private files without an installed Ansible executable."""
    monkeypatch.setattr(connections.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="{}"))


def snapshot(address):
    """Include a known unmonitored asset which a resolver error must retain."""
    hosts = {name: Host(asset=f"asset:{name}", name=name, identity_anchor="serial", platform="linux",
        machine_type="physical", criticality="production" if name == "srv" else "unmonitored")
        for name in ("srv", "extra")}
    result = Snapshot(hosts={host.asset: host for host in hosts.values()})
    result.connection_targets[hosts["srv"].asset] = {
        "inventory_host": "srv", "address": address, "monitored": True}
    result.connection_targets[hosts["extra"].asset] = {
        "inventory_host": "extra", "address": "192.0.2.3", "monitored": False}
    return result


class Reader:
    """Supply the real catalogue without issuing socket queries."""
    catalogue = default_catalogue()

    def forget(self):
        """Match the reader's per-pass cache cleanup."""


class StagedEnricher:
    """Expose acquisition and commit boundaries while using actual inventory I/O."""

    def __init__(self, settings):
        """Start with one connection and allow the test to change the next generation."""
        self.settings, self.address = settings, "192.0.2.1"
        self.entered, self.proceed = None, None

    async def collect_domains(self, snapshot, previous=None, *, sources=None):
        """This connection-inventory fixture has no native domain sources."""

    async def acquire(self, raw, previous=None, *, generation=None):
        """Prepare a private file and pause before publication when requested."""
        plan = connections.ConnectionInventory([], generation)
        content = f"# topology_generation={generation}\n[managed]\nsrv ansible_host={self.address}\n"
        plan.inventory_path = await asyncio.to_thread(connections.stage_validated, content, self.settings)
        result = SimpleNamespace(plan=plan, failures={}, snapshot=snapshot(self.address))
        if self.entered is not None:
            self.entered.set()
            await self.proceed.wait()
        return result

    async def publish_inventory(self, enrichment, generation):
        """The file is already validated; the repository owns its final promotion."""

    async def rollback_inventory(self, enrichment):
        """A failed build discards its unpublished private inventory only."""
        if enrichment is not None:
            connections.discard_staged(enrichment.plan.inventory_path)


async def initialized_repository(monkeypatch, settings):
    """Keep graph construction separate while exercising actual repository publication."""
    import nerdush.topology2.repository as module

    async def collect(reader):
        """Provide an independently successful Checkmk acquisition."""
        return RawData(hosts={"srv": {"name": "srv", "address": "192.0.2.1"}})
    monkeypatch.setattr(module, "collect", collect)
    monkeypatch.setattr(module, "build", lambda raw, **kwargs: kwargs["enrichment"].snapshot)
    enricher = StagedEnricher(settings)
    enricher.collect_static = collect
    repository = Topology2Repository(Reader(), enricher=enricher)
    await repository.initialize()
    return repository, enricher


def test_stage_is_private_and_does_not_replace_public_inventory(settings, validator):
    """Acquisition must not change the connection file used by the current graph."""
    output = Path(settings.runtime_inventory_path)
    output.write_text("previous inventory")
    staged = connections.stage_validated("next inventory", settings)
    try:
        assert output.read_text() == "previous inventory"
        assert Path(staged).read_text() == "next inventory"
        assert Path(staged).stat().st_mode & 0o777 == 0o600
        assert Path(staged).parent.stat().st_mode & 0o777 == 0o700
        connections.promote_staged(staged, settings)
        assert output.read_text() == "next inventory"
        assert Path(staged).read_text() == "next inventory"
    finally:
        connections.discard_staged(staged)


async def test_refresh_keeps_old_public_file_and_pinned_locator_until_commit(monkeypatch, settings, validator):
    """Queries admitted during collection continue to resolve the previous generation."""
    repository, enricher = await initialized_repository(monkeypatch, settings)
    previous = repository.capture()
    identity = await repository.resolve_host_identity("srv")
    previous_content = Path(settings.runtime_inventory_path).read_text()
    enricher.address = "192.0.2.2"
    enricher.entered, enricher.proceed = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(repository.refresh())
    await asyncio.wait_for(enricher.entered.wait(), timeout=10)
    try:
        assert repository.capture() is previous
        assert Path(settings.runtime_inventory_path).read_text() == previous_content
        enricher.proceed.set()
        current = await task
        assert current.generation != previous.generation
        assert current.inventory_path != previous.inventory_path
        assert Path(identity["locators"]["inventory_path"]).read_text() == previous_content
        assert "192.0.2.2" in Path(settings.runtime_inventory_path).read_text()
        assert f"# topology_generation={current.generation}" in Path(settings.runtime_inventory_path).read_text()
    finally:
        enricher.proceed.set()
        await task
        repository.close()


async def test_failed_build_preserves_resident_and_public_inventory(monkeypatch, settings, validator):
    """An unpublished staged generation cannot remove the preceding inventory."""
    import nerdush.topology2.repository as module
    repository, _ = await initialized_repository(monkeypatch, settings)
    previous = repository.capture()
    content = Path(settings.runtime_inventory_path).read_text()
    staged_directories = set(Path(settings.runtime_inventory_path).parent.glob(".ansible-inventory-*"))

    def fail(raw, **kwargs):
        """Check the public file remains unchanged at the actual graph-build boundary."""
        assert Path(settings.runtime_inventory_path).read_text() == content
        raise RuntimeError("forced graph build failure")
    monkeypatch.setattr(module, "build", fail)
    try:
        with pytest.raises(RuntimeError, match="forced graph build failure"):
            await repository.refresh()
        assert repository.capture() is previous
        assert Path(settings.runtime_inventory_path).read_text() == content
        assert set(Path(settings.runtime_inventory_path).parent.glob(".ansible-inventory-*")) == staged_directories
    finally:
        repository.close()


async def test_failed_baseline_resolution_keeps_unmonitored_hosts(monkeypatch, settings, validator):
    """A failed YAML resolver is a failed refresh, not an authoritative empty host list."""
    import nerdush.topology2.enrichment as module
    repository, _ = await initialized_repository(monkeypatch, settings)
    previous = repository.capture()
    content = Path(settings.runtime_inventory_path).read_text()
    repository.enricher = GraphEnricher(settings, default_catalogue().declaration)

    def fail(settings):
        """Simulate a resolver timeout before any replacement target plan exists."""
        raise TimeoutError("inventory resolver timeout")
    monkeypatch.setattr(module, "resolve_inventory", fail)
    try:
        with pytest.raises((RuntimeError, TimeoutError)):
            await repository.refresh()
        assert repository.capture() is previous
        assert {host.name for host in repository.snapshot.hosts.values()} == {"srv", "extra"}
        assert Path(settings.runtime_inventory_path).read_text() == content
    finally:
        repository.close()


async def test_failed_validation_keeps_old_generation_and_cleans_stage(monkeypatch, settings, validator):
    """Inventory validation errors must leave both the graph and its connection file intact."""
    repository, _ = await initialized_repository(monkeypatch, settings)
    previous = repository.capture()
    content = Path(settings.runtime_inventory_path).read_text()
    directories = set(Path(settings.runtime_inventory_path).parent.glob(".ansible-inventory-*"))
    monkeypatch.setattr(connections.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""))
    try:
        with pytest.raises(RuntimeError, match="validation failed"):
            await repository.refresh()
        assert repository.capture() is previous
        assert Path(settings.runtime_inventory_path).read_text() == content
        assert set(Path(settings.runtime_inventory_path).parent.glob(".ansible-inventory-*")) == directories
    finally:
        repository.close()


async def test_failed_public_inventory_promotion_retains_previous_generation(monkeypatch, settings, validator):
    """A disk error at the final commit cannot publish a graph with another inventory."""
    repository, _ = await initialized_repository(monkeypatch, settings)
    previous = repository.capture()
    content = Path(settings.runtime_inventory_path).read_text()
    directories = set(Path(settings.runtime_inventory_path).parent.glob(".ansible-inventory-*"))

    def fail(path, settings):
        """Fail before the public file is atomically replaced."""
        raise OSError("inventory commit failed")
    monkeypatch.setattr(connections, "promote_staged", fail)
    try:
        with pytest.raises(OSError, match="inventory commit failed"):
            await repository.refresh()
        assert repository.capture() is previous
        assert Path(settings.runtime_inventory_path).read_text() == content
        assert set(Path(settings.runtime_inventory_path).parent.glob(".ansible-inventory-*")) == directories
    finally:
        repository.close()


@pytest.mark.parametrize("backend", ["linux", "netconf"])
async def test_collectors_use_pinned_inventory_without_mutating_shared_service(settings, backend):
    """A prior query must not resolve a newly reused host name through the public file."""
    pinned = Path(settings.runtime_inventory_path).parent / "pinned-ansible-hosts"
    pinned.write_text("previous generation")
    Path(settings.runtime_inventory_path).write_text("new generation")

    class Service:
        """Observe which file a retained collector resolves during query execution."""
        def __init__(self):
            """Share cache/concurrency state while keeping a separate settings object."""
            self.settings, self.calls = settings, []

        async def query(self, host, operation, **kwargs):
            """Read the inventory at dispatch, as the retained services actually do."""
            value = Path(self.settings.runtime_inventory_path).read_text()
            self.calls.append(value)
            return {"inventory": value}
    service = Service()
    adapter = FixedCollectorAdapter(backend,
        {"collections": {}, "operations": {"read": {"backend": backend, "operation": "system"}}},
        {backend: service}, topology_settings=settings, query_settings=SimpleNamespace(), observations=None)
    result = await adapter._collect("read", {
        "canonical_name": "srv", "locators": {"inventory_host": "srv", "inventory_path": str(pinned)},
        "identity": {}}, None, None, None)
    assert result["inventory"] == "previous generation"
    assert service.calls == ["previous generation"]
    assert service.settings is settings
    assert service.settings.runtime_inventory_path != str(pinned)

