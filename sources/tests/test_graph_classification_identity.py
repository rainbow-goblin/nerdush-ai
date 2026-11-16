"""Verify common classification, restart identity and reconciled diagnostics."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from nerdush.config import load_settings
from nerdush.topology2 import connection_inventory as connections
from nerdush.topology2.build import build
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.classification import reconcile_host
from nerdush.topology2.enrichment import EnrichmentPass, supplement
from nerdush.topology2.enrichment_collectors import load_standard
from nerdush.topology2.model import Fragment, Snapshot
from nerdush.topology2.normalization import normalize
from nerdush.topology2.records import (
    Disk,
    Hardware,
    Host,
    Interface,
    LldpNeighbor,
    NetworkSection,
    Port,
)
from nerdush.topology2.repository import Topology2Repository
from nerdush.topology2.sources import RawData

MAC = "b0:83:fe:da:78:f1"
UUID = "e14dc6c4-bdc1-11f1-a018-b083feda78f1"
OTHER_UUID = "b632bd36-550c-4e88-9b63-9d5720dd3c53"
CAPTURED = "2026-10-08T00:00:00Z"
DECLARATION = default_catalogue().declaration


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "classification-test-token")
    result = load_settings(Path(__file__).parents[1] / "config.yml").topology
    return result.model_copy(update={"runtime_inventory_path": str(tmp_path / "ansible-hosts"),
                                    "inventory_lock_path": str(tmp_path / "inventory.lock")})


def facts(uuid=None):
    result = {"ansible_system": "Linux", "ansible_distribution": "Debian", "ansible_distribution_version": "13",
              "ansible_interfaces": ["eno1"], "ansible_eno1": {"pciid": "0000:00:00.0", "macaddress": MAC},
              "ansible_memtotal_mb": 1024, "ansible_product_name": "Server"}
    if uuid:
        result["ansible_product_uuid"] = uuid
    return result


def make_pass(settings, previous=None, value=None):
    result = EnrichmentPass(load_standard(settings.enrichment.standard_file, DECLARATION),
                            settings.enrichment, previous=previous)
    result.add("srv", "ansible_facts", value or facts(UUID), DECLARATION, CAPTURED)
    return result


def raw_data():
    return RawData(hosts={"srv": {"name": "srv", "address": "192.0.2.1"}})


@pytest.mark.parametrize("profile", ["checkmk.interface", "ansible.interface", "netconf.interface", "snmp.interface"])
@pytest.mark.parametrize("name,kind", [("cilium_host", "virtual"), ("lxc123", "virtual"), ("vbr1", "bridge"),
    ("sbr10", "bridge"), ("eno1.22", "unknown"), ("bond0", "aggregate"), ("pfh-0/0/0", "virtual"),
    ("pip0", "virtual"), ("vtep1", "virtual"), ("fxp0", "physical")])
def test_sources_share_legacy_classification(profile, name, kind):
    result = normalize({"name": name, "physical_evidence": True, "interface_type": 6},
                       "Interface", DECLARATION, source=profile, platform="junos")
    assert result.value["kind"] == kind


def test_weak_evidence_preserves_previous_type(settings):
    initial = build(raw_data(), enrichment=make_pass(settings))
    current = facts(UUID)
    current["ansible_eno1"].pop("pciid")
    refreshed = build(raw_data(), enrichment=make_pass(settings, initial, current))
    host = next(iter(refreshed.hosts.values()))
    assert host.network.interfaces["eno1"].kind == "physical"
    assert host.hardware.ports["eno1"].kind == "physical"
    assert host.hardware.ports["eno1"].pci_address is None  # Previous measurements are not fabricated.


def test_known_kind_supplies_missing_kind_and_origin():
    origins, conflicts = {"kind": {"source": "ansible_facts"}}, []
    value = supplement({"kind": "unknown"}, {"kind": "physical"}, conflicts,
                       current_origins=origins, other_origins={"kind": {"source": "snmp"}})
    assert value["kind"] == "physical" and origins["kind"]["source"] == "snmp"
    assert not conflicts


def test_logical_views_and_disks_keep_data():
    neighbor = LldpNeighbor(system="sw", port="xe-0/0/1")
    host = Host(asset="asset", name="srv", identity_anchor="serial", platform="linux", machine_type="physical",
        criticality="production", hardware=Hardware(ports={"lxc123": Port(kind="physical", lldp_neighbors=(neighbor,))},
        disks={name: Disk(size_bytes=100) for name in ("sda", "loop0", "dm-0", "md0", "zd16", "vda", "sr0")}),
        network=NetworkSection(interfaces={"lxc123": Interface(kind="virtual", addresses={})}))
    snapshot = Snapshot(hosts={host.asset: host})
    reconcile_host(snapshot, host.asset, DECLARATION)
    assert not host.hardware.ports and host.network.interfaces["lxc123"].lldp_neighbors == (neighbor,)
    assert {key: disk.kind for key, disk in host.hardware.disks.items()} == {
        "sda": "unknown", "loop0": "loop", "dm-0": "mapper", "md0": "raid", "zd16": "volume",
        "vda": "virtual", "sr0": "optical"}
    assert sum(disk.size_bytes for disk in host.hardware.disks.values()) == 700


def test_final_coverage_recomputed(settings):
    original = Fragment(asset="", path="os", function="os", state="partial", observed_at=CAPTURED,
                        value={"description": "Debian"}, reason="Os: fields absent: product, version",
                        missing_fields=("product", "version"))
    composed = make_pass(settings).compose("srv", original)
    assert composed.value["product"] == "Debian" and composed.missing_fields == ()
    assert composed.state == "ok" and not composed.reason


def test_equivalence_does_not_hide_real_conflicts():
    conflicts = []
    supplement({"reported_mac": MAC.upper()}, {"reported_mac": MAC}, conflicts)
    assert conflicts == []
    supplement({"usable_bytes": 1024 * 1048576 + 512}, {"usable_bytes": 1024 * 1048576}, conflicts,
               current_origins={"usable_bytes": {"source": "checkmk"}},
               other_origins={"usable_bytes": {"source": "ansible_facts"}})
    assert conflicts == []
    supplement({"usable_bytes": 1025 * 1048576}, {"usable_bytes": 1024 * 1048576}, conflicts,
               other_origins={"usable_bytes": {"source": "ansible_facts"}})
    assert len(conflicts) == 1




class Enricher:
    def __init__(self, settings):
        self.settings, self.value = settings, facts()

    async def collect_domains(self, snapshot, previous=None, *, sources=None):
        """This hardware-classification fixture has no native domain sources."""

    async def acquire(self, raw, previous, *, generation):
        result = make_pass(self.settings, previous, self.value)
        result.plan = SimpleNamespace(inventory_path=None)
        return result

    async def publish_inventory(self, result, generation):
        result.plan.inventory_path = connections.stage_validated("[managed]\nsrv ansible_host=192.0.2.1\n", self.settings)

    async def rollback_inventory(self, result):
        if result and result.plan.inventory_path:
            connections.discard_staged(result.plan.inventory_path)


class Reader:
    catalogue = default_catalogue()

    def forget(self):
        pass


async def repository(settings, monkeypatch, enricher):
    import nerdush.topology2.repository as module

    async def collect(reader):
        return raw_data()
    monkeypatch.setattr(module, "collect", collect)
    enricher.collect_static = collect
    monkeypatch.setattr(connections.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="{}"))
    result = Topology2Repository(Reader(), enricher=enricher)
    await result.initialize()
    return result


async def test_refresh_retains_memory_anchor_but_restart_recomputes(settings, monkeypatch):
    """Refresh can use process memory; a fresh repository has no persisted ledger."""
    enricher = Enricher(settings)
    first = await repository(settings, monkeypatch, enricher)
    original = next(iter(first.snapshot.hosts.values()))
    assert original.identity_anchor == "base_mac"
    enricher.value = facts(UUID)
    await first.refresh()
    assert next(iter(first.snapshot.hosts.values())).asset == original.asset
    first.close()
    second = await repository(settings, monkeypatch, enricher)
    current = next(iter(second.snapshot.hosts.values()))
    assert current.identity_anchor == "product_uuid" and current.asset != original.asset
    second.close()


async def test_failed_promotion_keeps_graph_and_inventory(settings, monkeypatch):
    """Removing the Redis ledger must preserve publication rollback semantics."""
    enricher = Enricher(settings)
    repo = await repository(settings, monkeypatch, enricher)
    before = repo.capture(), Path(settings.runtime_inventory_path).read_bytes()
    enricher.value = facts(UUID)
    def reject(*args):
        raise OSError("inventory promotion failed")
    monkeypatch.setattr(connections, "promote_staged", reject)
    with pytest.raises(OSError):
        await repo.refresh()
    assert repo.capture() is before[0]
    assert Path(settings.runtime_inventory_path).read_bytes() == before[1]
    repo.close()


def test_rename_matches_hardware_evidence_not_address(settings):
    first = build(raw_data(), enrichment=make_pass(settings, value=facts()))
    enrichment = EnrichmentPass(load_standard(settings.enrichment.standard_file, DECLARATION),
                                settings.enrichment, previous=first)
    enrichment.add("renamed", "ansible_facts", facts(UUID), DECLARATION, CAPTURED)
    current = build(RawData(hosts={"renamed": {"name": "renamed", "address": "192.0.2.9"}}), enrichment=enrichment)
    host = next(iter(current.hosts.values()))
    assert host.asset == next(iter(first.hosts)) and host.name == "renamed" and "srv" in host.aliases


def test_inventory_cpu_keeps_monitoring_descriptors(settings):
    current = facts(UUID)
    current.update(ansible_processor=["0", "Measured CPU"], ansible_processor_count=2)
    raw = raw_data()
    raw.services["srv"] = [{"description": "CPU utilization", "check_command": "check_mk-kernel_util"},
                           {"description": "CPU load", "check_command": "check_mk-cpu_loads"}]
    snapshot = build(raw, enrichment=make_pass(settings, value=current))
    cpu = next(iter(snapshot.hosts.values())).hardware.cpu
    assert cpu.model == "Measured CPU" and cpu.sockets == 2
    assert set(cpu.checkmk_descriptions) == {"CPU utilization", "CPU load"}


def test_unknown_secondary_is_not_a_conflicting_kind():
    conflicts = []
    result = supplement({"kind": "physical"}, {"kind": "unknown"}, conflicts)
    assert result["kind"] == "physical" and not conflicts


@pytest.mark.parametrize("profile", ["checkmk.interface", "ansible.interface", "netconf.interface", "snmp.interface"])
def test_freebsd_nic_is_physical_without_pci_field(profile):
    for name in ["bge0", "ix1"]:
        row = normalize({"name": name}, "Interface", DECLARATION, source=profile, platform="freebsd")
        assert row.value["kind"] == "physical"

