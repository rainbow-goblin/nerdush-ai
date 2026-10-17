"""Exercise source ownership, YAML extension, isolated failures and transport parsing."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from nerdush.config import GraphEnrichmentSettings, TopologyCollectorSettings, TopologySettings, Topology2QuerySettings
from nerdush.topology2.build import build
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.collector_registry import CollectorRegistry
from nerdush.topology2.enrichment import EnrichmentPass, GraphEnricher
from nerdush.topology2.enrichment_collectors import load_standard
from nerdush.topology2.dump import as_tree
from nerdush.topology2.records import to_mapping
from nerdush.topology2.query_language import execute
from nerdush.topology2.query_schema import QuerySchema

UUID = "11111111-2222-3333-4444-555555555555"
CAPTURED = "2026-10-09T01:00:00+00:00"


@pytest.fixture
def standard():
    """Use shipped YAML, including every production adapter declaration."""
    return load_standard(str(Path(__file__).parents[1] / "YAML/enrichment.yml"), default_catalogue().declaration)


def raw():
    """Provide a real-shaped Checkmk source with stable hardware evidence."""
    from nerdush.topology2.sources import RawData
    return RawData(hosts={"srv": {"name": "srv", "labels": {"cmk/os_family": "linux"}}},
        services={"srv": [{"description": "Memory", "check_command": "check_mk-mem_linux"}]},
        inventory={"srv": {"Nodes": {"hardware": {"Nodes": {"system": {
            "Attributes": {"Pairs": {"uuid": UUID, "manufacturer": "Vendor", "product": "Server"}}}}}}}})


def acquired(standard, sources, previous=None):
    """Create the existing reconciliation pass with explicit enabled priority."""
    return EnrichmentPass(standard, SimpleNamespace(source_priority=sources), previous=previous)


def test_checkmk_only_has_source_patch_coverage_and_resolution_without_second_storage(standard):
    snapshot = build(raw())
    host = next(iter(snapshot.hosts.values()))
    evidence = host.sources["check_mk"]
    assert evidence.patch.hardware.server.product_uuid == UUID
    assert evidence.patch.services["Memory"].checkmk_description == "Memory"
    assert evidence.coverage["hardware.server"].observed_at is None
    assert evidence.metadata.attempted_at
    assert host.resolution.branches["hardware.server"].origins["product_uuid"].source == "check_mk"
    assert snapshot._inventory_observations is None and snapshot._inventory_origins is None
    assert host._extensions is None
    assert host.extensions["checkmk"] is evidence.raw
    dumped = as_tree(snapshot)["root"]["hosts"][host.asset]
    assert "sources" in dumped and "resolution" in dumped and "extensions" not in dumped
    assert not default_catalogue().declaration.check_record("Host", dumped)
    assert "hosts.sources" in snapshot.indexes.report()["source_scopes"]
    assert "hosts.services" in snapshot.indexes.report()["canonical_scopes"]
    result = execute(snapshot, "GET hosts.sources\nColumns: host.name key metadata.state", QuerySchema(default_catalogue()), Topology2QuerySettings())
    assert result["rows"][0]["key"] == "check_mk"


def test_disabled_source_cannot_reappear_from_previous_generation(standard):
    first = acquired(standard, ["check_mk", "ansible_facts"])
    first.add("srv", "ansible_facts", {"ansible_product_uuid": UUID, "ansible_system": "Linux",
        "ansible_memtotal_mb": 1024}, default_catalogue().declaration, CAPTURED)
    previous = build(raw(), enrichment=first)
    assert next(iter(previous.hosts.values())).hardware.memory.usable_bytes == 1073741824
    second = build(raw(), enrichment=acquired(standard, ["check_mk"], previous))
    host = next(iter(second.hosts.values()))
    assert set(host.sources) == {"check_mk"}
    assert host.hardware.memory is None or host.hardware.memory.usable_bytes is None


def test_raw_and_conflicts_keep_both_original_source_values(standard):
    enrichment = acquired(standard, ["check_mk", "ansible_facts"])
    enrichment.add("srv", "ansible_facts", {"ansible_product_uuid": UUID,
        "ansible_system_vendor": "Alternative", "ansible_system": "Linux"},
        default_catalogue().declaration, CAPTURED)
    snapshot = build(raw(), enrichment=enrichment)
    host = next(iter(snapshot.hosts.values()))
    assert host.hardware.server.vendor == "Vendor"
    assert host.sources["ansible_facts"].patch.hardware.server.vendor == "Alternative"
    assert host.resolution.conflicts
    assert any(row["preferred"] == "Vendor" and row["other"] == "Alternative"
               for row in snapshot.inventory_report["conflicts"])
    assert not default_catalogue().declaration.check_record("Host", to_mapping(host))


def test_registry_rejects_unknown_switch_and_alias_collision(standard):
    registry = CollectorRegistry(standard)
    policy = GraphEnrichmentSettings(standard_file="unused", source_priority=["checkmk"],
        include_inventory_hosts=False, concurrency=1, host_timeout_seconds=10, inventory_timeout_seconds=5)
    settings = TopologySettings(collectors={"check_mk": True, "unexpected": False}, enrichment=policy)
    with pytest.raises(ValueError, match="unknown topology collector"):
        registry.configure(settings)
    policy.source_priority = ["checkmk", "check_mk"]
    settings.collectors = TopologyCollectorSettings(check_mk=True)
    with pytest.raises(ValueError, match="duplicate aliases"):
        registry.configure(settings)


@pytest.mark.parametrize("failed_neighbor", [False, True])
async def test_additional_source_executes_from_yaml_without_changing_dispatch(standard, monkeypatch, tmp_path, failed_neighbor):
    from nerdush.topology2 import enrichment as module, connection_inventory as connections
    document = deepcopy(standard)
    document["sources"]["lab_inventory"] = deepcopy(document["sources"]["ansible_facts"])
    switches, priority = {"check_mk": False, "lab_inventory": True}, ["lab_inventory"]
    if failed_neighbor:
        document["sources"]["broken_inventory"] = deepcopy(document["sources"]["ansible_facts"])
        switches["broken_inventory"] = True
        priority.append("broken_inventory")
    path = tmp_path / "enrichment.yml"
    path.write_text(yaml.safe_dump(document))
    settings = TopologySettings(collectors=switches,
        enrichment=GraphEnrichmentSettings(standard_file=str(path), source_priority=priority,
            include_inventory_hosts=True, concurrency=1, host_timeout_seconds=10, inventory_timeout_seconds=5))
    target = connections.ConnectionTarget("srv", "srv", "192.0.2.1", {}, {}, False, method="linux", platform="linux")
    plan = connections.ConnectionInventory([target], "test")
    monkeypatch.setattr(module, "resolve_inventory", lambda *_: {})
    monkeypatch.setattr(connections, "candidates", lambda *_: plan)
    async def no_probes(*_):
        """Avoid external connections while checking actual adapter dispatch."""
        return None
    monkeypatch.setattr(connections, "probe_targets", no_probes)
    monkeypatch.setattr(connections, "render", lambda *_: "[managed]\n")
    monkeypatch.setattr(connections, "stage_validated", lambda *_: str(tmp_path / "inventory"))
    calls = []
    def setup(targets, config, document, source):
        """Return hardware through the pre-existing transport adapter."""
        calls.append(source)
        if source == "broken_inventory":
            raise RuntimeError("transport unavailable")
        return {"srv": ({"ansible_product_uuid": UUID, "ansible_system": "Linux",
                         "ansible_memtotal_mb": 2048}, CAPTURED, True)}
    monkeypatch.setattr(module, "collect_setup", setup)
    enricher = GraphEnricher(settings, default_catalogue().declaration)
    result = await enricher.acquire(raw())
    snapshot = build(raw(), enrichment=result)
    assert set(calls) == set(priority)
    assert next(iter(snapshot.hosts.values())).sources["lab_inventory"].patch.hardware.memory.usable_bytes == 2147483648
    if failed_neighbor:
        failed = next(iter(snapshot.hosts.values())).sources["broken_inventory"]
        assert failed.metadata.state == "failed"
        assert failed.patch.hardware is None and not failed.patch.services
        assert failed.coverage["hardware.cpu"].state == "failed"


def test_checkmk_switch_alias_is_normalized_before_defaults():
    assert TopologyCollectorSettings(checkmk=True).model_dump() == {"check_mk": True}
    assert TopologyCollectorSettings(checkmk=False, ssh=True).model_dump() == {"check_mk": False, "ssh": True}
    with pytest.raises(ValueError, match="only once"):
        TopologyCollectorSettings(checkmk=True, check_mk=True)


def test_projection_skips_inapplicable_forms_before_normalization(standard, monkeypatch):
    from nerdush.topology2 import enrichment_projection as projection
    original = projection.normalize
    def checked(row, kind, *args, **kwargs):
        """Protect the exclusion boundary, rather than just its serialized label."""
        assert kind not in {"Server", "Board", "Bios"}
        return original(row, kind, *args, **kwargs)
    monkeypatch.setattr(projection, "normalize", checked)
    projected = projection.project("ansible_facts", {"ansible_product_uuid": UUID},
        standard, default_catalogue().declaration, platform="junos", observed_at=CAPTURED)
    server = next(row for row in projected if row.path == "hardware.server")
    assert server.state == "not_applicable" and not server.value and not server.issues


@pytest.mark.parametrize("retained", [False, True])
def test_registration_rechecks_source_platform_without_reviving_inapplicable_values(standard, retained):
    from nerdush.topology2.enrichment_projection import BranchObservation
    data = raw()
    data.hosts["srv"]["labels"] = {"cmk/os_family": "junos"}
    system = data.inventory["srv"]["Nodes"]["hardware"]["Nodes"]["system"]["Attributes"]["Pairs"]
    system.update(model_name="Switch", serial="SWITCH-SERIAL")
    previous = build(data) if retained else None
    if previous:
        previous._inventory_observations = {("srv", "ansible_facts", "hardware.server"):
            BranchObservation("ansible_facts", "hardware.server", {"product_uuid": UUID},
                              CAPTURED, CAPTURED, True)}
    enrichment = acquired(standard, ["check_mk", "ansible_facts"], previous)
    if not retained:
        # No source platform was known when this remote payload was normalized.
        enrichment.add("srv", "ansible_facts", {"ansible_product_uuid": UUID,
                       "ansible_system_vendor": "Acquired", "ansible_product_name": "Server"},
                       default_catalogue().declaration, CAPTURED)
    snapshot = build(data, enrichment=enrichment)
    host = next(iter(snapshot.hosts.values()))
    excluded = host.sources["ansible_facts"].coverage["hardware.server"]
    assert excluded.state == "not_applicable" and not excluded.issues and not excluded.origins
    assert host.sources["ansible_facts"].patch.hardware is None
    assert host.hardware.server is None and host.hardware.chassis.serial == "SWITCH-SERIAL"
    assert host.identity_anchor == "product_uuid"  # Actual Checkmk UUID remains usable.


def test_ssh_inventory_batches_declared_reads_and_marks_physical_interfaces(standard, monkeypatch):
    from nerdush.topology2 import collector_adapters as adapters
    from nerdush.discovery import linux_openssh
    spec = deepcopy(standard["sources"]["ssh"])
    spec["operations"]["linux"] = [
        {"key": "ansible_product_uuid", "command": "read UUID", "parser": "text"},
        {"key": "physical_interfaces", "command": "read physical NICs", "parser": "interface_names"},
        {"key": "interfaces", "command": "read interfaces", "parser": "json_interfaces"}]
    output = ("\n__NERDUSH_BEGIN_0__\n" + UUID + "\n__NERDUSH_END_0__:0\n"
              "__NERDUSH_BEGIN_1__\neno1\n__NERDUSH_END_1__:0\n"
              '__NERDUSH_BEGIN_2__\n[{"ifname":"eno1","ifindex":2,"address":"aa:bb:cc:dd:ee:ff","mtu":1500,"addr_info":[]},'
              '{"ifname":"eno1.70","ifindex":3,"link_index":2,"master":"vbr72","mtu":1500,"addr_info":[],"linkinfo":{"info_kind":"vlan","info_data":{"id":70}}},'
              '{"ifname":"vbr72","ifindex":4,"mtu":1500,"addr_info":[{"local":"192.0.2.1","prefixlen":24}],"linkinfo":{"info_kind":"bridge"}}]\n__NERDUSH_END_2__:0\n')
    monkeypatch.setattr(adapters, "ssh_target", lambda *_: object())
    calls = []
    def execute(target, command, **kwargs):
        """Capture the single transport call and provide framed source output."""
        calls.append(command)
        return linux_openssh.SSHCommandResult(0, output, "")
    monkeypatch.setattr(linux_openssh, "execute_ssh_command", execute)
    settings = TopologySettings(enrichment=GraphEnrichmentSettings(standard_file="unused",
        source_priority=["ssh"], include_inventory_hosts=True, concurrency=1,
        host_timeout_seconds=10, inventory_timeout_seconds=5))
    payload, complete, issues = adapters.SshInventoryAdapter("ssh", spec)._collect(SimpleNamespace(platform="linux"), settings)
    assert len(calls) == 1 and complete and not issues
    assert payload["ansible_eno1"]["physical_evidence"]
    assert payload["ansible_eno1.70"]["parent"] == "eno1"
    assert payload["ansible_eno1.70"]["master"] == "vbr72"
    assert payload["ansible_eno1.70"]["vlan_id"] == 70
    assert payload["ansible_vbr72"]["interfaces"] == ["eno1.70"]
    assert payload["ansible_product_uuid"] == UUID


async def test_pfsense_scp_parse_does_not_retain_xml_credentials(standard, monkeypatch):
    from nerdush.topology2 import collector_adapters as adapters
    from nerdush.discovery import pfsense_config
    xml = b'<pfsense><system><hostname>pf-test</hostname><password>SECRET_TO_EXCLUDE</password></system><interfaces><lan><if>ix0</if><ipaddr>192.0.2.1</ipaddr><subnet>24</subnet></lan></interfaces></pfsense>'
    monkeypatch.setattr(adapters, "ssh_target", lambda *_: object())
    monkeypatch.setattr(pfsense_config, "_read_config_via_scp", lambda *a, **k: xml)
    settings = TopologySettings(enrichment=GraphEnrichmentSettings(standard_file="unused",
        source_priority=["pfsense_config"], include_inventory_hosts=True, concurrency=1,
        host_timeout_seconds=10, inventory_timeout_seconds=5))
    adapter = adapters.PfSenseConfigAdapter("pfsense_config", standard["sources"]["pfsense_config"])
    payload, complete, issues = await adapter.acquire(SimpleNamespace(name="pf-test"), settings, standard)
    assert complete and not issues and "SECRET_TO_EXCLUDE" not in repr(payload)
    assert payload["projected_interfaces"][0]["addresses"] == [{"address": "192.0.2.1", "prefix": 24}]
    assert payload["source"]["config_sha256"]
    from nerdush.topology2.enrichment_projection import project
    projected = project("pfsense_config", payload, standard, default_catalogue().declaration,
                        platform="pfsense", observed_at=CAPTURED)
    assert any(item.path == "network" and item.value["interfaces"]["ix0"]["addresses"] for item in projected)
