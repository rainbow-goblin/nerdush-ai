"""Exercise graph identity, source replacement, inventory and LLDP together."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from nerdush.config import GraphEnrichmentSettings, TopologySettings
from nerdush.observations.records import ObservationSettings
from nerdush.topology2 import connection_inventory as connections
from nerdush.topology2.build import build
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.dump import as_tree
from nerdush.topology2.enrichment import EnrichmentPass, GraphEnricher
from nerdush.topology2.enrichment_collectors import load_standard
from nerdush.topology2.enrichment_projection import project
from nerdush.topology2.sources import RawData

CAPTURED = "2026-10-07T18:00:00+00:00"
MAC = "b0:83:fe:da:78:f1"
UUID = "e14dc6c4-bdc1-11f1-a018-b083feda78f1"


@pytest.fixture
def standard():
    """Load the real shared declarations rather than a parallel test schema."""
    return load_standard(str(Path(__file__).parents[1] / "YAML/enrichment.yml"), default_catalogue().declaration)


@pytest.fixture
def settings(tmp_path):
    """Keep generated inventory and its lock isolated from deployment paths."""
    baseline = tmp_path / "hosts"
    baseline.write_text("[linux]\nsrv ansible_host=192.0.2.1 ansible_user=root\n")
    return TopologySettings(ansible_inventory_baseline=str(baseline),
        collectors={"check_mk": True, "ansible_facts": True, "netconf": True, "snmp": True},
        runtime_inventory_path=str(tmp_path / "ansible-hosts"), inventory_lock_path=str(tmp_path / ".ansible-hosts.lock"),
        service_probes_enabled=False, enrichment=GraphEnrichmentSettings(
            standard_file=str(Path(__file__).parents[1] / "YAML/enrichment.yml"),
            source_priority=["checkmk", "ansible_facts", "netconf", "snmp"],
            include_inventory_hosts=True, concurrency=2, host_timeout_seconds=30, inventory_timeout_seconds=5))


def tree(system=None, interfaces=None, lldp=None):
    """Describe independent source observations in Checkmk's actual tree shape."""
    result = {}
    for path, value, table in [("hardware/system", system, False), ("networking/interfaces", interfaces, True),
                                ("networking/lldp_cache/neighbors", lldp, True)]:
        if value is None:
            continue
        node = result
        for part in path.split("/"):
            node = node.setdefault("Nodes", {}).setdefault(part, {})
        node["Table" if table else "Attributes"] = {"Rows" if table else "Pairs": value}
    return result


def raw(inventory=None):
    """Provide a known monitoring candidate whose hardware may be absent."""
    return RawData(hosts={"srv": {"name": "srv", "address": "192.0.2.1", "labels": {"cmk/os_family": "linux"}}},
                   inventory={} if inventory is None else {"srv": inventory})


def facts(uuid=None):
    """Return plausible setup evidence with physical NIC and exact disk sectors."""
    value = {"ansible_system": "Linux", "ansible_distribution": "Debian", "ansible_distribution_version": "13",
        "ansible_system_vendor": "Vendor", "ansible_product_name": "Server", "ansible_memtotal_mb": 1024,
        "ansible_interfaces": ["eno1", "veth1"],
        "ansible_eno1": {"macaddress": MAC, "pciid": "0000:3e:00.0", "mtu": 1500,
                        "ipv4": {"address": "192.0.2.1", "netmask": "255.255.255.0"}},
        "ansible_veth1": {"macaddress": "02:01:02:03:04:05", "mtu": 1500},
        "ansible_devices": {"sda": {"sectors": "2048", "sectorsize": "512", "model": "Disk"}}}
    if uuid:
        value["ansible_product_uuid"] = uuid
    return value


def pass_for(standard, settings, previous=None):
    """Use the same enrichment coordinator for initial and refreshed graphs."""
    return EnrichmentPass(standard, settings.enrichment, previous=previous)


def test_missing_checkmk_inventory_is_registered_from_facts(standard, settings):
    enrichment = pass_for(standard, settings)
    enrichment.add("srv", "ansible_facts", facts(UUID), default_catalogue().declaration, CAPTURED)
    snapshot = build(raw(), enrichment=enrichment)
    host = next(iter(snapshot.hosts.values()))
    assert host.identity_anchor == "product_uuid"
    assert host.hardware.memory.usable_bytes == 1024 * 1048576
    assert host.hardware.memory.installed_bytes is None
    assert host.hardware.disks["sda"].size_bytes == 1048576
    assert set(host.hardware.ports) == {"eno1"}
    assert set(host.network.interfaces) == {"eno1", "veth1"}
    assert host.asset in snapshot.by_ip["192.0.2.1"]
    assert set(as_tree(snapshot)["root"]) == {
        "hosts", "monitoring_targets", "subnets", "dns_lookups", "dns_resolutions",
        "organization", "gcp", "kubernetes",
    }
    # Source-specific evidence has a bounded typed extension envelope, not raw facts.
    extensions = {source: value["raw"] for source, value in as_tree(snapshot)["root"]["hosts"][host.asset]["sources"].items() if "raw" in value}
    assert extensions["ansible_facts"]["source"] == "ansible_facts"
    assert all("fields" in obj for obj in extensions["ansible_facts"]["objects"].values())


def test_bridge_address_and_vlan_uplink_stay_on_their_reported_interfaces(standard, settings):
    from nerdush.topology2.interface_links import merge_link_inventory

    value = facts(UUID)
    value["ansible_interfaces"] = ["p5p1", "p5p1.70", "vbr72", "vnet2", "virbr0", "virbr0-nic"]
    value["ansible_p5p1"] = {"macaddress": MAC, "pciid": "0000:41:00.0", "speed": 10000}
    value["ansible_p5p1.70"] = {"macaddress": MAC, "speed": 10000}
    value["ansible_vbr72"] = {"type": "bridge", "macaddress": MAC,
                              "interfaces": ["p5p1.70", "vnet2"],
                              "ipv4": {"address": "192.168.75.213", "netmask": "255.255.252.0"}}
    value["ansible_virbr0"] = {"type": "bridge", "interfaces": ["virbr0-nic"]}
    value["ansible_virbr0_nic"] = {"type": "ether"}
    value["ansible_vnet2"] = {"type": "ether"}
    merge_link_inventory(value, [
        {"ifname": "p5p1", "ifindex": 7},
        {"ifname": "p5p1.70", "ifindex": 9, "link_index": 7, "master": "vbr72",
         "linkinfo": {"info_kind": "vlan", "info_data": {"id": 70}}},
        {"ifname": "vbr72", "ifindex": 12, "linkinfo": {"info_kind": "bridge"}},
    ])
    enrichment = pass_for(standard, settings)
    enrichment.add("srv", "ansible_facts", value, default_catalogue().declaration, CAPTURED)
    host = next(iter(build(raw(), enrichment=enrichment).hosts.values()))
    assert set(host.hardware.ports) == {"p5p1"}
    assert not host.network.interfaces["p5p1"].addresses
    assert not host.network.interfaces["p5p1.70"].addresses
    assert host.network.interfaces["vbr72"].addresses["192.168.75.213"].prefix == 22
    assert host.network.interfaces["p5p1.70"].parent == "p5p1"
    assert host.network.interfaces["p5p1.70"].master == "vbr72"
    assert host.network.interfaces["p5p1.70"].vlan_id == 70
    assert "p5p1.70" in host.network.interfaces["vbr72"].members
    assert host.network.interfaces["virbr0"].kind == "bridge"
    assert host.network.interfaces["virbr0-nic"].kind == "virtual"


def test_new_uuid_does_not_change_existing_mac_asset(standard, settings):
    initial = pass_for(standard, settings)
    initial.add("srv", "ansible_facts", facts(), default_catalogue().declaration, CAPTURED)
    previous = build(raw(), enrichment=initial)
    original = next(iter(previous.hosts.values()))
    refreshed = pass_for(standard, settings, previous)
    refreshed.add("srv", "ansible_facts", facts(UUID), default_catalogue().declaration, CAPTURED)
    snapshot = build(raw(), enrichment=refreshed)
    host = next(iter(snapshot.hosts.values()))
    assert host.asset == original.asset
    assert host.identity_anchor == "base_mac"
    assert host.identity_mac == MAC
    assert host.hardware.server.product_uuid == UUID


def test_conflicting_source_is_quarantined(standard, settings):
    inventory = tree(system={"uuid": UUID, "manufacturer": "Trusted", "product": "Real Server"})
    enrichment = pass_for(standard, settings)
    wrong = facts("b632bd36-550c-4e88-9b63-9d5720dd3c53")
    wrong["ansible_hostname"] = "wrong-machine"
    enrichment.add("srv", "ansible_facts", wrong, default_catalogue().declaration, CAPTURED)
    snapshot = build(raw(inventory), enrichment=enrichment)
    host = next(iter(snapshot.hosts.values()))
    assert host.hardware.memory is None
    assert "wrong-machine" not in host.aliases
    assert "ansible_facts:srv:identity" in snapshot.source_failures


def test_failed_refresh_retains_value_and_original_timestamp(standard, settings):
    first = pass_for(standard, settings)
    first.add("srv", "ansible_facts", facts(UUID), default_catalogue().declaration, CAPTURED)
    previous = build(raw(), enrichment=first)
    refreshed = pass_for(standard, settings, previous)
    refreshed.failures["ansible_facts:srv"] = "timeout"
    snapshot = build(raw(), enrichment=refreshed)
    host = next(iter(snapshot.hosts.values()))
    assert host.asset == next(iter(previous.hosts))
    assert host.hardware.memory.usable_bytes == 1024 * 1048576
    origin = snapshot.inventory_origins[("srv", "hardware.memory")]["usable_bytes"]
    assert origin["source"] == "ansible_facts"
    assert origin["observed_at"] == CAPTURED


def test_complete_source_removes_its_disk_but_preserves_other_source_disk(standard, settings):
    first = pass_for(standard, settings)
    first.add("srv", "ansible_facts", facts(UUID), default_catalogue().declaration, CAPTURED)
    previous = build(raw(), enrichment=first)
    value = facts(UUID)
    value["ansible_devices"] = {}
    refreshed = pass_for(standard, settings, previous)
    refreshed.add("srv", "ansible_facts", value, default_catalogue().declaration, CAPTURED)
    snapshot = build(raw(), enrichment=refreshed)
    assert not next(iter(snapshot.hosts.values())).hardware.disks


def test_existing_lldp_binding_combines_sources_and_keeps_physical_view(standard, settings):
    inventory = tree(system={"uuid": UUID}, interfaces=[{"name": "eno1", "phys_address": MAC, "index": 1}],
                     lldp=[{"local_port": "1", "neighbor_name": "sw1", "neighbor_port": "xe-0/0/1"}])
    enrichment = pass_for(standard, settings)
    enrichment.add("srv", "snmp", {"interfaces": [{"name": "eno1", "index": 1, "interface_type": 6, "mac": MAC}],
        "neighbors": [{"local_interface": "eno1", "remote_system": "sw2", "remote_port": "xe-0/0/2"}]},
        default_catalogue().declaration, CAPTURED)
    snapshot = build(raw(inventory), enrichment=enrichment)
    host = next(iter(snapshot.hosts.values()))
    assert {neighbor.system for neighbor in host.network.interfaces["eno1"].lldp_neighbors} == {"sw1", "sw2"}
    assert host.hardware.ports["eno1"].lldp_neighbors == host.network.interfaces["eno1"].lldp_neighbors
    assert host.hardware.ports["eno1"].lldp_neighbor is None


def test_inventory_includes_missing_hardware_and_excludes_disabled_and_zero_addresses(standard, settings):
    Path(settings.ansible_inventory_baseline).write_text("[linux]\nsrv ansible_host=192.0.2.1\n# disabled ansible_host=192.0.2.2\nextra ansible_host=192.0.2.3\n")
    data = raw()
    data.hosts.update({"disabled": {"name": "disabled", "address": "192.0.2.2"},
                      "backup": {"name": "backup", "address": "0.0.0.0"}})
    plan = connections.candidates(data, {}, settings, standard, "test-generation")
    for target in plan.targets:
        connections.classify_target(target, standard)
    content = connections.render(plan, settings, standard)
    assert {target.name for target in plan.targets} == {"srv", "extra"}
    assert "[managed]" in content and "[linux]" in content
    assert "# topology_generation=test-generation" in content
    assert "disabled" not in content and "backup" not in content


def test_ambiguous_inventory_aliases_do_not_select_arbitrary_host(standard, settings):
    Path(settings.ansible_inventory_baseline).write_text("[linux]\na ansible_host=192.0.2.1\nb ansible_host=192.0.2.1\n")
    plan = connections.candidates(raw(), {}, settings, standard, "test")
    assert not plan.targets
    assert plan.failures


def test_inventory_validation_failure_keeps_previous_file(monkeypatch, standard, settings):
    output = Path(settings.runtime_inventory_path)
    output.write_text("old inventory")
    monkeypatch.setattr(connections.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout=""))
    with pytest.raises(RuntimeError):
        connections.write_validated("new inventory", settings)
    assert output.read_text() == "old inventory"


def test_inventory_write_is_private_and_generation_bound(monkeypatch, standard, settings):
    monkeypatch.setattr(connections.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="{}"))
    connections.write_validated("# topology_generation=new\n[managed]\n", settings)
    assert Path(settings.runtime_inventory_path).stat().st_mode & 0o777 == 0o600


async def test_collection_uses_prepared_inventory_and_preserves_unmonitored_host(monkeypatch, standard, settings):
    import nerdush.topology2.enrichment as module
    Path(settings.ansible_inventory_baseline).write_text("[linux]\nsrv ansible_host=192.0.2.1\nextra ansible_host=192.0.2.3\n")
    monkeypatch.setattr(module, "resolve_inventory", lambda *_: {})
    monkeypatch.setattr(connections.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="{}"))

    def collect(selected, config, spec, source="ansible_facts"):
        content = Path(config.runtime_inventory_path).read_text()
        assert "[managed]" in content and "[linux]" in content
        return {target.name: (facts(UUID if target.name == "srv" else "b632bd36-550c-4e88-9b63-9d5720dd3c53"), CAPTURED, True)
                for target in selected}
    monkeypatch.setattr(module, "collect_setup", collect)
    enricher = GraphEnricher(settings, default_catalogue().declaration)
    enrichment = await enricher.acquire(raw(), generation="test")
    snapshot = build(raw(), enrichment=enrichment)
    assert {host.name for host in snapshot.hosts.values()} == {"srv", "extra"}
    extra = next(host for host in snapshot.hosts.values() if host.name == "extra")
    assert extra.criticality == "unmonitored"
    assert extra.checkmk_address is None and not extra.services
    assert snapshot.connection_targets[extra.asset]["monitored"] is False


def test_bad_sector_count_cannot_become_false_disk_capacity(standard):
    value = facts(UUID)
    value["ansible_devices"]["sda"]["sectors"] = "12.5"
    observations = project("ansible_facts", value, standard, default_catalogue().declaration,
                           platform="linux", observed_at=CAPTURED)
    disks = next(observation for observation in observations if observation.path == "hardware.disks")
    assert "size_bytes" not in disks.value["sda"]
    assert disks.state == "partial"


def test_query_lineage_preserves_source_through_sorting_and_aggregation(standard, settings):
    """Check provenance on real LQL execution, including field-only results."""
    from nerdush.config import Topology2QuerySettings
    from nerdush.observations.adapters import normalize_result, resolve_origin
    from nerdush.topology2.enrichment_provenance import attach
    from nerdush.topology2.query_language import execute
    from nerdush.topology2.query_schema import QuerySchema

    enrichment = pass_for(standard, settings)
    enrichment.add("srv", "ansible_facts", facts(UUID), default_catalogue().declaration, CAPTURED)
    snapshot = build(raw(), enrichment=enrichment)
    for query, label in [("GET hosts\nColumns: hardware.memory.usable_bytes AS ram\nOrderBy: ram desc", "ram"),
                         ("GET hosts\nStats: sum hardware.memory.usable_bytes AS total", "total"),
                         ("GET hosts.hardware.memory\nColumns: usable_bytes AS ram", "ram")]:
        result = execute(snapshot, query, QuerySchema(default_catalogue()), Topology2QuerySettings())
        cells = result.pop("_inventory_cells")
        result = attach(normalize_result(result), ObservationSettings(freshness_max_age_seconds={"ansible_facts": 1}), cells)
        ids = result["observations"]["row_overrides"]["0"]["cells"][label]["evidence_ids"]
        origins = [resolve_origin(result["observations"]["groups"], key) for key in ids]
        assert {origin.source for origin in origins} == {"ansible_facts"}
        assert {origin.source_observed_at for origin in origins} == {CAPTURED}


async def test_failed_graph_publication_restores_inventory_and_resident_generation(monkeypatch, standard, settings):
    """Force failure after acquisition while the published inventory stays stable."""
    import nerdush.topology2.enrichment as module
    import nerdush.topology2.repository as repository_module
    from nerdush.topology2.repository import Topology2Repository

    class Reader:
        """Supply the actual catalogue and source rows without an external socket."""
        catalogue = default_catalogue()

        def forget(self):
            """Match the collection-pass cache lifecycle."""

        async def run(self, name):
            """Return source rows in the catalogue's actual collection shapes."""
            return {"all_hosts": list(raw().hosts.values()), "all_services": [], "all_inventory": []}[name]

    monkeypatch.setattr(module, "resolve_inventory", lambda *_: {})
    monkeypatch.setattr(connections.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="{}"))
    monkeypatch.setattr(module, "collect_setup", lambda selected, *_: {
        target.name: (facts(UUID), CAPTURED, True) for target in selected})
    repository = Topology2Repository(Reader(), enricher=GraphEnricher(settings, default_catalogue().declaration))
    previous = await repository.initialize()
    content = Path(settings.runtime_inventory_path).read_text()

    def failed_build(*args, **kwargs):
        """Fail after the new staged inventory is already written."""
        assert Path(settings.runtime_inventory_path).read_text() == content
        raise RuntimeError("forced staging failure")
    monkeypatch.setattr(repository_module, "build", failed_build)
    with pytest.raises(RuntimeError, match="forced staging failure"):
        await repository.refresh()
    assert repository.capture() is previous
    assert Path(settings.runtime_inventory_path).read_text() == content


async def test_collectors_keep_per_branch_completeness(monkeypatch, standard, settings):
    """An unsupported LLDP table must not make chassis inventory incomplete."""
    from nerdush.topology2.enrichment_collectors import BoundedSnmpService
    service = BoundedSnmpService(settings, standard)

    async def inventory(**kwargs):
        """Simulate complete physical chassis evidence."""
        return {"components": [{"index": 1, "class": "3", "serial_number": "VALID-SERIAL", "model": "Switch"}],
                "coverage": {"complete": True}}

    async def interfaces(**kwargs):
        """Simulate a complete static interface table."""
        return {"interfaces": [], "coverage": {"complete": True}}

    async def neighbors(**kwargs):
        """Simulate a device without LLDP support."""
        return {"data": [], "coverage": {"complete": False}}
    monkeypatch.setattr(service, "query_inventory", inventory)
    monkeypatch.setattr(service, "query_interfaces", interfaces)
    monkeypatch.setattr(service, "query_standard", neighbors)
    target = connections.ConnectionTarget("sw", "sw", "192.0.2.1", {}, {}, True)
    payload, complete, _issues = await service.collect(target)
    observations = project("snmp", payload, standard, default_catalogue().declaration,
                           platform="junos", observed_at=CAPTURED, complete=complete)
    assert next(item for item in observations if item.path == "hardware.chassis").complete


def test_partial_projection_does_not_prevent_removal_in_independent_branch(standard, settings):
    """A bad interface observation does not retain disks removed by full setup."""
    initial = pass_for(standard, settings)
    initial.add("srv", "ansible_facts", facts(UUID), default_catalogue().declaration, CAPTURED)
    previous = build(raw(), enrichment=initial)
    value = facts(UUID)
    value["ansible_devices"] = {}
    value["ansible_eno1"]["ipv4"]["netmask"] = "invalid"
    refreshed = pass_for(standard, settings, previous)
    refreshed.add("srv", "ansible_facts", value, default_catalogue().declaration, CAPTURED)
    snapshot = build(raw(), enrichment=refreshed)
    assert not next(iter(snapshot.hosts.values())).hardware.disks


def test_partial_lldp_retains_missing_neighbor_and_original_capture(standard, settings):
    """Only a complete source observation may remove a previously seen neighbor."""
    initial = pass_for(standard, settings)
    payload = {"interfaces": [{"name": "eno1", "interface_type": 6, "mac": MAC}],
        "neighbors": [{"local_interface": "eno1", "remote_system": name, "remote_port": port}
                      for name, port in [("sw1", "p1"), ("sw2", "p2")]]}
    initial.add("srv", "snmp", payload, default_catalogue().declaration, CAPTURED)
    previous = build(raw(), enrichment=initial)
    payload["neighbors"] = payload["neighbors"][:1]
    payload["_branch_complete"] = {"lldp": False}
    refreshed = pass_for(standard, settings, previous)
    refreshed.add("srv", "snmp", payload, default_catalogue().declaration,
                  "2026-10-07T19:00:00+00:00", complete=False)
    snapshot = build(raw(), enrichment=refreshed)
    host = next(iter(snapshot.hosts.values()))
    assert {item.system for item in host.network.interfaces["eno1"].lldp_neighbors} == {"sw1", "sw2"}
    assert snapshot.runs[(host.asset, "host_lldp")].state == "partial"
    origin = snapshot.inventory_origins[("srv", "network")]["interfaces.eno1.lldp_neighbors"]
    assert {item["observed_at"] for item in origin["contributors"]} == {CAPTURED, "2026-10-07T19:00:00+00:00"}
    assert snapshot.inventory_origins[("srv", "hardware.ports")]["eno1.lldp_neighbors"] == origin
    payload["_branch_complete"]["lldp"] = True
    final = pass_for(standard, settings, snapshot)
    final.add("srv", "snmp", payload, default_catalogue().declaration, "2026-10-07T20:00:00+00:00")
    host = next(iter(build(raw(), enrichment=final).hosts.values()))
    assert [item.system for item in host.network.interfaces["eno1"].lldp_neighbors] == ["sw1"]


def test_failed_facts_preserves_classification(standard, settings):
    """Retained Linux evidence must remain usable by the Linux query collector."""
    data = raw()
    data.hosts["srv"]["labels"] = {}
    initial = pass_for(standard, settings)
    initial.add("srv", "ansible_facts", facts(UUID), default_catalogue().declaration, CAPTURED)
    previous = build(data, enrichment=initial)
    snapshot = build(data, enrichment=pass_for(standard, settings, previous))
    assert next(iter(snapshot.hosts.values())).platform == "linux"


def test_complete_empty_interfaces_remove_source_physical_ports(standard, settings):
    """Clearing the interface table clears its old physical projection too."""
    initial = pass_for(standard, settings)
    initial.add("srv", "ansible_facts", facts(UUID), default_catalogue().declaration, CAPTURED)
    previous = build(raw(), enrichment=initial)
    value = facts(UUID)
    value["ansible_interfaces"] = []
    refreshed = pass_for(standard, settings, previous)
    refreshed.add("srv", "ansible_facts", value, default_catalogue().declaration, CAPTURED)
    host = next(iter(build(raw(), enrichment=refreshed).hosts.values()))
    assert not host.hardware.ports and not host.network.interfaces


def test_ansible_mounts_use_existing_storage_forms(standard, settings):
    """Project reported NFS/CIFS paths, keeping unresolved sources as evidence."""
    value = facts(UUID)
    value["ansible_mounts"] = [
        {"mount": "/", "device": "/dev/sda1", "fstype": "ext4", "size_total": 12345},
        {"mount": "/nfs", "device": "nas:/export/data", "fstype": "nfs4"},
        {"mount": "/smb", "device": "//nas/share", "fstype": "cifs"}]
    initial = pass_for(standard, settings)
    initial.add("srv", "ansible_facts", value, default_catalogue().declaration, CAPTURED)
    host = next(iter(build(raw(), enrichment=initial).hosts.values()))
    assert host.storage.system_disk.size_bytes == 12345
    assert host.storage.mounts["/nfs"].kind == "nfs"
    assert host.storage.mounts["/nfs"].source_path == "/export/data"
    assert host.storage.mounts["/smb"].source_path == "/share"
    assert host.storage.mounts["/nfs"].source_host is None


def test_mac_replacement_cannot_inherit_previous_hardware(standard, settings):
    """Name reuse must not transfer the former machine's memory or board."""
    first = pass_for(standard, settings)
    first.add("srv", "ansible_facts", facts(), default_catalogue().declaration, CAPTURED)
    previous = build(raw(), enrichment=first)
    refreshed = pass_for(standard, settings, previous)
    refreshed.add("srv", "ansible_facts", {"ansible_interfaces": ["eno1"],
        "ansible_eno1": {"pciid": "0000:3e:00.0", "macaddress": "b0:83:fe:da:78:f2"}},
        default_catalogue().declaration, CAPTURED)
    snapshot = build(raw(), enrichment=refreshed)
    host = next(iter(snapshot.hosts.values()))
    assert host.asset != next(iter(previous.hosts))
    assert host.hardware.memory is None and host.hardware.server is None


def test_classification_respects_source_priority_and_quarantine(standard, settings):
    """Completion order and rejected host evidence must not choose the platform."""
    declaration = default_catalogue().declaration
    enrichment = pass_for(standard, settings)
    enrichment.add("srv", "netconf", {"ansible_net_system": "Junos"}, declaration, CAPTURED)
    enrichment.add("srv", "ansible_facts", facts(UUID), declaration, CAPTURED)
    assert enrichment.classifications["srv"][0] == "linux"
    data = raw(tree(system={"uuid": UUID}))
    data.hosts["srv"]["labels"] = {}
    rejected = pass_for(standard, settings)
    rejected.add("srv", "ansible_facts", facts("b632bd36-550c-4e88-9b63-9d5720dd3c53"), declaration, CAPTURED)
    host = next(iter(build(data, enrichment=rejected).hosts.values()))
    assert host.platform == "unknown"


def test_lower_priority_original_values_survive_final_canonical_winner(standard, settings):
    settings.enrichment.source_priority = ["ansible_facts", "checkmk", "netconf", "snmp"]
    enrichment = pass_for(standard, settings)
    values = facts(UUID)
    values.update(ansible_system_vendor="Preferred vendor", ansible_product_name="Preferred model")
    declaration = default_catalogue().declaration
    enrichment.add("srv", "ansible_facts", values, declaration, CAPTURED)
    inventory = tree(system={"uuid": UUID, "manufacturer": "Original vendor", "model": "Original model"})
    snapshot = build(raw(inventory), enrichment=enrichment)
    host = next(iter(snapshot.hosts.values()))
    assert host.hardware.server.vendor == "Preferred vendor"
    assert host.hardware.server.model == "Preferred model"
    extension = host.extensions["checkmk"].objects["hardware/system/attributes"]
    assert extension.fields["/manufacturer"].text == "Original vendor"
    assert extension.fields["/model"].text == "Original model"
    assert extension.fields["/manufacturer"].observed_at is None



def test_ansible_dns_projection_preserves_interfaces_and_search_domains(standard, settings):
    enrichment = pass_for(standard, settings)
    payload = {**facts(UUID), "ansible_dns": {"nameservers": ["192.0.2.53", "192.0.2.54"],
                                              "search": ["example.internal"]}}
    enrichment.add("srv", "ansible_facts", payload, default_catalogue().declaration, CAPTURED)
    host = next(iter(build(raw(), enrichment=enrichment).hosts.values()))
    assert set(host.network.interfaces) == {"eno1", "veth1"}
    assert tuple(host.network.dns_servers) == ("192.0.2.53", "192.0.2.54")
    assert tuple(host.network.dns_search) == ("example.internal",)
