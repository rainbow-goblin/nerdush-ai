"""Verify source switches at acquisition boundaries, without infrastructure access."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from nerdush.config import TopologyCollectorSettings, load_settings
from nerdush.topology2 import connection_inventory as connections
from nerdush.topology2 import enrichment as enrichment_module
from nerdush.topology2 import repository as repository_module
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.repository import Topology2Repository, Topology2Unavailable, build_repository
from nerdush.topology2.sources import RawData


@pytest.fixture
def settings(monkeypatch):
    """Load the shipped policy and every referenced YAML catalogue."""
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "collector-policy-test")
    return load_settings(Path(__file__).parents[1] / "config.yml")


def test_checkmk_only_repository_does_not_prepare_remote_inventory(settings, monkeypatch):
    """Static Checkmk operation must not construct any enrichment collector."""
    def forbidden(*args, **kwargs):
        raise AssertionError("remote inventory was prepared")
    monkeypatch.setattr(enrichment_module, "resolve_inventory", forbidden)
    policy = settings.topology.model_copy(deep=True)
    policy.collectors = TopologyCollectorSettings()
    repo = build_repository(settings.checkmk, topology_settings=policy)
    assert repo.check_mk_enabled and repo.enricher is not None
    assert not hasattr(repo, "identity_store")
    assert policy.collectors.enabled("check_mk")
    assert not policy.collectors.remote_enabled


def test_empty_source_policy_is_rejected():
    """An all-disabled graph fails with a recoverable configuration error."""
    with pytest.raises(ValidationError, match="at least one enabled source"):
        TopologyCollectorSettings(check_mk=False)


async def test_disabled_checkmk_never_reads_livestatus(settings, monkeypatch):
    """Even startup must skip required Checkmk queries when its switch is off."""
    def forbidden(*args, **kwargs):
        raise AssertionError("Livestatus was read")
    monkeypatch.setattr(repository_module, "collect", forbidden)
    repo = Topology2Repository(
        repository_module.build_reader("/unused", default_catalogue(), timeout_seconds=1),
        check_mk_enabled=False,
    )
    with pytest.raises(Topology2Unavailable, match="no infrastructure objects"):
        await repo.initialize()
    assert not repo.ready


@pytest.mark.parametrize("source", ["ansible_facts", "netconf", "snmp"])
async def test_remote_source_switch_runs_only_selected_collector(source, settings, monkeypatch, tmp_path):
    """Re-enabling one source cannot silently re-enable its disabled siblings."""
    topology = settings.topology.model_copy(deep=True)
    topology.collectors = TopologyCollectorSettings(check_mk=False, **{source: True})
    targets = [
        connections.ConnectionTarget("linux", "linux", "192.0.2.1", {}, {}, False,
                                     method="linux", platform="linux"),
        connections.ConnectionTarget("switch", "switch", "192.0.2.2", {}, {}, False,
                                     method="junos", platform="junos"),
    ]
    plan = connections.ConnectionInventory(targets, "test-generation")
    monkeypatch.setattr(enrichment_module, "resolve_inventory", lambda *_: {})
    monkeypatch.setattr(connections, "candidates", lambda *_: plan)
    async def no_probes(*_):
        return None
    monkeypatch.setattr(connections, "probe_targets", no_probes)
    monkeypatch.setattr(connections, "render", lambda *_: "[managed]\n")
    staged = tmp_path / "inventory"
    staged.write_text("[managed]\n")
    monkeypatch.setattr(connections, "stage_validated", lambda *_: str(staged))
    calls = []
    def setup(*_):
        calls.append("ansible_facts")
        return {"linux": ({}, "2026-10-08T00:00:00Z", True)}
    def netconf(*_):
        calls.append("netconf")
        return {"_complete": True}
    class Snmp:
        def __init__(self, *_):
            pass
        async def collect(self, target):
            calls.append("snmp")
            return {}, True, []
    monkeypatch.setattr(enrichment_module, "collect_setup", setup)
    monkeypatch.setattr(enrichment_module, "collect_netconf", netconf)
    monkeypatch.setattr(enrichment_module, "BoundedSnmpService", Snmp)
    enricher = enrichment_module.GraphEnricher(topology, default_catalogue().declaration)
    await enricher.acquire(RawData(required_queries=()))
    assert calls == [source]


async def test_disabled_sources_also_suppress_protocol_probes(settings, monkeypatch):
    """Access-method preparation cannot bypass the static collector switches."""
    topology = settings.topology.model_copy(deep=True)
    topology.collectors = TopologyCollectorSettings(check_mk=False, ansible_facts=True)
    def forbidden(*args, **kwargs):
        raise AssertionError("disabled source was probed")
    monkeypatch.setattr(connections.transports, "SnmpEngine", forbidden)
    monkeypatch.setattr(connections.transports, "probe_snmp_host", forbidden)
    monkeypatch.setattr(connections.transports, "_probe_checkmk_agent", forbidden)
    monkeypatch.setattr(connections.transports, "_probe_tcp_port", forbidden)
    standard = enrichment_module.load_standard(topology.enrichment.standard_file, default_catalogue().declaration)
    target = connections.ConnectionTarget("linux", "linux", "192.0.2.1", {}, {}, False,
                                          groups={"linux"})
    await connections.probe_targets(connections.ConnectionInventory([target], "test"), topology, standard)
    assert target.method == "linux" and target.probes == {}
