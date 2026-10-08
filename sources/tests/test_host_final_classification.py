"""Placement and role derive from merged hardware, with explicit guest safety."""
from types import SimpleNamespace

import pytest
from nerdush.topology2.classification import finalize_host_classification
from nerdush.topology2.merge import default_declaration
from nerdush.topology2.model import Snapshot
from nerdush.topology2.records import Hardware, Host, Server


def graph(**kwargs):
    host = Host(asset="asset:test", name="arbitrary-name", identity_anchor="serial",
                platform="linux", machine_type="unknown", criticality="unknown", **kwargs)
    return Snapshot(hosts={host.asset: host}), host


def classify(snapshot):
    finalize_host_classification(snapshot, default_declaration())


def observed(snapshot, branch, value, source="ansible_facts"):
    snapshot.inventory_observations[("arbitrary-name", source, branch)] = SimpleNamespace(value=value)


@pytest.mark.parametrize("vendor,model,role", [
    ("Dell Inc.", "PowerEdge R750", "server"),
    ("HPE", "ProLiant DL380 Gen10", "server"),
    ("Lenovo", "ThinkSystem SR650", "server"),
    ("Dell Inc.", "Precision 5820", "workstation"),
    ("NetApp", "AFF A250", "storage"),
    ("Synology", "RS1221+", "storage"),
])
def test_final_hardware_recognizes_placement_and_role(vendor, model, role):
    snapshot, host = graph(hardware=Hardware(server=Server(vendor=vendor, model=model)))
    classify(snapshot)
    assert host.machine_type == "physical" and host.device_type == role


@pytest.mark.parametrize("value", [
    {}, {"vendor": "Dell Inc."}, {"model": "Server"},
    {"vendor": "Example", "serial": "123"},
])
def test_incomplete_hardware_stays_unknown(value):
    snapshot, host = graph(hardware=Hardware(server=Server(**value)))
    classify(snapshot)
    assert host.machine_type == "unknown" and host.device_type is None


@pytest.mark.parametrize("role", ["server", "storage", "firewall", "switch"])
def test_role_is_not_physical_placement(role):
    snapshot, host = graph(device_type=role)
    classify(snapshot)
    assert host.machine_type == "unknown" and host.device_type == role


def test_nested_guest_wins_over_physical_firmware_and_host_role():
    snapshot, host = graph(hardware=Hardware(server=Server(vendor="Dell Inc.", model="PowerEdge R750")))
    observed(snapshot, "virtualization", {"role": "host", "host_technologies": ["kvm"]}, "preferred")
    observed(snapshot, "virtualization", {"role": "guest", "type": "kvm"}, "secondary")
    classify(snapshot)
    assert host.machine_type == "virtual" and host.device_type == "server"
    assert snapshot.inventory_report["conflicts"][0]["path"] == "machine_type"
    evidence = snapshot.inventory_report["host_classification"][0]["evidence"]
    assert any(item["source"] == "secondary" for item in evidence)
    classify(snapshot)
    assert len(snapshot.inventory_report["conflicts"]) == 1


def test_nested_guest_technology_is_guest_evidence_without_role():
    snapshot, host = graph()
    observed(snapshot, "virtualization", {"role": "host", "guest_technologies": ["kvm"], "host_technologies": ["kvm"]})
    classify(snapshot)
    assert host.machine_type == "virtual"


def test_hypervisor_capability_does_not_prove_physical_hardware():
    snapshot, host = graph()
    observed(snapshot, "virtualization", {"role": "host", "type": "kvm", "host_technologies": ["kvm"]})
    classify(snapshot)
    assert host.machine_type == "unknown"


def test_explicit_guest_and_role_survive_conflicting_physical_source():
    snapshot, host = graph(device_type="storage")
    host.machine_type = "virtual"
    observed(snapshot, "hardware.server", {"vendor": "Dell Inc.", "model": "PowerEdge R740"})
    classify(snapshot)
    assert host.machine_type == "virtual" and host.device_type == "storage"


def test_virtual_smbios_is_recognized_after_hardware_merge():
    snapshot, host = graph(hardware=Hardware(server=Server(vendor="VMware, Inc.", model="VMware Virtual Platform")))
    classify(snapshot)
    assert host.machine_type == "virtual"


def test_disagreeing_hardware_roles_do_not_pick_an_arbitrary_role():
    snapshot, host = graph()
    observed(snapshot, "hardware.server", {"vendor": "Dell", "model": "PowerEdge R740"}, "one")
    observed(snapshot, "hardware.server", {"vendor": "Dell", "model": "Precision 5820"}, "two")
    classify(snapshot)
    assert host.machine_type == "physical" and host.device_type is None
    assert snapshot.inventory_report["conflicts"][0]["path"] == "device_type"


def test_vendor_and_chassis_evidence_can_live_in_different_branches():
    from nerdush.topology2.records import Chassis

    snapshot, host = graph(hardware=Hardware(server=Server(vendor="GIGABYTE", family="Server"),
        chassis=Chassis(model="CSE-826", type="Rack Mount Chassis")))
    classify(snapshot)
    assert host.machine_type == "physical" and host.device_type == "server"


def test_canonical_nested_virtualization_is_not_erased():
    from nerdush.topology2.records import Virtualization

    original = Virtualization(role="host", type="kvm", guest_technologies=("kvm",), host_technologies=("kvm",))
    snapshot, host = graph(virtualization=original)
    classify(snapshot)
    assert host.machine_type == "virtual"
    assert host.virtualization is original


def test_final_classification_runs_before_indexes_are_built():
    from nerdush.config import Topology2QuerySettings
    from nerdush.topology2.build import build
    from nerdush.topology2.catalogue import default_catalogue
    from nerdush.topology2.query_language import execute
    from nerdush.topology2.query_schema import QuerySchema
    from nerdush.topology2.sources import RawData

    # Simulate a final merge during enrichment finishing. Classification must
    # see this evidence and indexes must agree with a traversal of the graph.
    class FinishingPass:
        def __init__(self):
            self.inner = enrichment_pass()

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def finish(self, snapshot):
            self.inner.finish(snapshot)
            host = next(iter(snapshot.hosts.values()))
            host.hardware.server = Server(vendor="Dell Inc.", model="PowerEdge R750")

    tree = {"Nodes": {"hardware": {"Nodes": {"system": {"Attributes": {"Pairs": {
        "serial": "final-classification-test", "product": "Unknown"}}}}}}}
    snapshot = build(RawData(hosts={"test": {"name": "test"}}, inventory={"test": tree}), enrichment=FinishingPass())
    host = next(iter(snapshot.hosts.values()))
    assert host.machine_type == "physical" and host.device_type == "server"
    query = "GET hosts\nColumns: name machine_type device_type\nFilter: machine_type = physical"
    schema = QuerySchema(default_catalogue())
    indexed = execute(snapshot, query, schema, Topology2QuerySettings())
    assert indexed["rows"]
    snapshot.indexes = None
    assert execute(snapshot, query, schema, Topology2QuerySettings()) == indexed


@pytest.mark.parametrize("role", ["server", "storage", "firewall", "switch", "workstation"])
def test_registration_does_not_turn_a_role_label_into_physical_evidence(role):
    from nerdush.topology2.build import classify as classify_registration

    assert classify_registration({}, {"cmk/os_family": "linux", "cmk/device_type": role}) == ("linux", role, "unknown")



def enrichment_pass(previous=None):
    from pathlib import Path

    from nerdush.topology2.enrichment import EnrichmentPass
    from nerdush.topology2.enrichment_collectors import load_standard

    standard = Path(__file__).parents[1] / "topology_spec" / "enrichment.yml"
    policy = SimpleNamespace(source_priority=["checkmk", "ansible_facts", "netconf", "snmp"], extension_limits=None)
    return EnrichmentPass(load_standard(standard, default_declaration()), policy, previous=previous)


@pytest.mark.parametrize("old_vm_label", [False, True])
@pytest.mark.parametrize("complete", [False, True])
def test_current_complete_physical_evidence_replaces_retained_guest(old_vm_label, complete):
    from nerdush.topology2.build import build
    from nerdush.topology2.sources import RawData

    facts = {"ansible_system": "Linux", "ansible_product_uuid": "e14dc6c4-bdc1-11f1-a018-b083feda78f1",
             "ansible_system_vendor": "VMware, Inc.", "ansible_product_name": "VMware Virtual Platform",
             "ansible_virtualization_role": "guest", "ansible_virtualization_type": "kvm"}
    first = enrichment_pass()
    first.add("srv", "ansible_facts", facts, default_declaration(), "2026-10-08T00:00:00Z")
    row = {"name": "srv", "labels": {"cmk/device_type": "vm"} if old_vm_label else {}}
    previous = build(RawData(hosts={"srv": row}), enrichment=first)
    assert next(iter(previous.hosts.values())).machine_type == "virtual"
    current = enrichment_pass(previous)
    facts.update(ansible_system_vendor="Dell Inc.", ansible_product_name="PowerEdge R750", ansible_virtualization_role="host")
    current.add("srv", "ansible_facts", facts, default_declaration(), "2026-10-08T01:00:00Z", complete=complete)
    refreshed = build(RawData(hosts={"srv": {"name": "srv"}}), enrichment=current)
    host = next(iter(refreshed.hosts.values()))
    assert host.machine_type == ("physical" if complete else "virtual")
    assert host.device_type == ("vm" if old_vm_label and not complete else "server")
    assert host.virtualization.role == "host"
    assert any(item.get("path") == "machine_type" for item in refreshed.inventory_report["conflicts"]) is not complete


def test_checkmk_chassis_type_is_ingested_from_its_own_node():
    from nerdush.topology2.build import build
    from nerdush.topology2.sources import RawData

    tree = {"Nodes": {"hardware": {"Nodes": {
        "system": {"Attributes": {"Pairs": {"manufacturer": "GIGABYTE", "family": "Server",
                    "serial": "chassis-ingestion-test"}}},
        "chassis": {"Attributes": {"Pairs": {"type": "Rack Mount Chassis"}}},
    }}}}
    snapshot = build(RawData(hosts={"srv": {"name": "srv"}}, inventory={"srv": tree}))
    host = next(iter(snapshot.hosts.values()))
    assert host.hardware.chassis.type == "Rack Mount Chassis"
    assert host.machine_type == "physical" and host.device_type == "server"


def test_chassis_only_type_remains_a_typed_observation():
    from nerdush.topology2.inventory import chassis
    from nerdush.topology2.records import Chassis, from_mapping

    tree = {"Nodes": {"hardware": {"Nodes": {"chassis": {"Attributes": {"Pairs": {"type": "Rack Mount Chassis"}}}}}}}
    result = chassis(tree, "hardware/system")
    assert from_mapping(Chassis, result.value).type == "Rack Mount Chassis"


def test_native_chassis_identity_wins_with_visible_conflict():
    from nerdush.topology2.inventory import chassis

    tree = {"Nodes": {"hardware": {"Nodes": {
        "system": {"Attributes": {"Pairs": {"serial": "system-serial"}}},
        "chassis": {"Attributes": {"Pairs": {"serial": "enclosure-serial", "type": "Rack Mount Chassis"}}},
    }}}}
    result = chassis(tree, "hardware/system")
    assert result.value["serial"] == "enclosure-serial"
    assert "hardware/chassis differs from hardware/system" in result.reason


@pytest.mark.parametrize("vendor,model,factor,role", [
    ("Intel Corporation", None, "Rack Mount Chassis", "server"),
    ("Supermicro", None, "Main Server Chassis", "server"),
    ("Supermicro", "SYS-2028U-TRTP+", None, "server"),
    ("Supermicro", "SYS-1029P-WTR", None, "server"),
    ("ASRock", None, "Desktop", "workstation"),
    ("Intel Corporation", None, "23", "server"),
])
def test_declared_hardware_vocabulary_covers_smbios_forms(vendor, model, factor, role):
    snapshot, host = graph(hardware=Hardware(server=Server(vendor=vendor, model=model, form_factor=factor)))
    classify(snapshot)
    assert host.machine_type == "physical" and host.device_type == role


@pytest.mark.parametrize("vendor", ["Intel Corporation", "Supermicro", "ASRock"])
def test_recognized_manufacturer_and_serial_alone_remain_unknown(vendor):
    snapshot, host = graph(hardware=Hardware(server=Server(vendor=vendor, serial="serial-only")))
    classify(snapshot)
    assert host.machine_type == "unknown" and host.device_type is None


def test_hardware_descriptions_are_owned_by_the_declaration():
    from copy import deepcopy

    declaration = deepcopy(default_declaration())
    declaration.host_classification["hardware_evidence"]["rules"] = [{
        "placement": "physical", "role": "server", "match": {"model": {"values": ["Example Custom Rack"]}}}]
    snapshot, host = graph(hardware=Hardware(server=Server(model="EXAMPLE CUSTOM RACK")))
    finalize_host_classification(snapshot, declaration)
    assert host.machine_type == "physical" and host.device_type == "server"


@pytest.mark.parametrize("rule", [
    {"placement": "physical", "match": {"hostname": {"pattern": "worker"}}},
    {"placement": "physical", "match": {"model": {"pattern": "["}}},
    {"placement": "physical", "match": {"vendor": {"values": []}}},
    {"placement": "physical", "match": {}},
    {"placement": "physical", "role": "undefined", "match": {"model": {"values": ["Server"]}}},
])
def test_invalid_host_evidence_declaration_is_rejected(rule):
    from pathlib import Path

    import yaml
    from nerdush.topology2.schema import Declaration, SchemaError

    document = yaml.safe_load((Path(__file__).parents[1] / "topology_spec" / "schema.yml").read_text())
    document["host_classification"]["hardware_evidence"]["rules"] = [rule]
    with pytest.raises(SchemaError, match="host classification"):
        Declaration(document)


def build_board_facts(**overrides):
    from nerdush.topology2.build import build
    from nerdush.topology2.sources import RawData

    facts = {"ansible_system": "Linux",
             "ansible_product_uuid": "e14dc6c4-bdc1-11f1-a018-b083feda78f1",
             "ansible_board_vendor": "ASRock", "ansible_board_name": "Z390 Pro4",
             "ansible_form_factor": "Desktop", "ansible_virtualization_role": "host",
             "ansible_virtualization_type": "kvm"}
    facts.update(overrides)
    enrichment = enrichment_pass()
    enrichment.add("arbitrary-name", "ansible_facts", facts, default_declaration(), "2026-10-08T01:00:00Z")
    snapshot = build(RawData(hosts={"arbitrary-name": {"name": "arbitrary-name"}}), enrichment=enrichment)
    return snapshot, next(iter(snapshot.hosts.values()))


@pytest.mark.parametrize("factor,role", [("Desktop", "workstation"), ("Rack Mount Chassis", "server")])
def test_raw_ansible_board_corroborates_form_factor_without_rewriting_server_identity(factor, role):
    snapshot, host = build_board_facts(ansible_form_factor=factor)
    assert host.machine_type == "physical" and host.device_type == role
    assert host.hardware.server.vendor is None and host.hardware.server.model is None
    assert host.hardware.server.board.vendor == "ASRock"
    assert host.hardware.server.board.model == "Z390 Pro4"
    evidence = snapshot.inventory_report["host_classification"][0]["evidence"]
    assert any(item["path"] == "hardware.server.board" and item["placement"] == "physical" for item in evidence)


@pytest.mark.parametrize("overrides", [
    {"ansible_form_factor": None},
    {"ansible_form_factor": "Unrecognized"},
    {"ansible_board_vendor": None},
    {"ansible_board_vendor": "Example"},
    {"ansible_board_vendor": "Dell", "ansible_board_name": "PowerEdge R750", "ansible_form_factor": None},
])
def test_raw_ansible_insufficient_board_evidence_stays_unknown(overrides):
    _, host = build_board_facts(**overrides)
    assert host.machine_type == "unknown" and host.device_type is None


@pytest.mark.parametrize("overrides", [
    {"ansible_virtualization_role": "guest"},
    {"ansible_virtualization_tech_guest": ["kvm"], "ansible_virtualization_tech_host": ["kvm"]},
    {"ansible_system_vendor": "VMware, Inc.", "ansible_product_name": "VMware Virtual Platform"},
])
def test_raw_ansible_guest_evidence_wins_over_corroborated_board(overrides):
    snapshot, host = build_board_facts(**overrides)
    assert host.machine_type == "virtual"
    assert any(item["path"] == "machine_type" and item["preferred"] == "virtual"
               for item in snapshot.inventory_report["conflicts"])


def test_board_product_never_matches_server_model_rules():
    _, host = build_board_facts(ansible_board_vendor="Dell", ansible_board_name="PowerEdge R750")
    assert host.machine_type == "physical" and host.device_type == "workstation"


def test_board_corroboration_uses_declared_form_factor_vocabulary():
    from copy import deepcopy
    from nerdush.topology2.records import Board

    declaration = deepcopy(default_declaration())
    declaration.host_classification["hardware_evidence"]["physical_vendors"] = "example"
    declaration.host_classification["hardware_evidence"]["rules"] = [{
        "placement": "physical", "role": "server", "known_vendor": True,
        "match": {"form_factor": {"values": ["Custom Rack"]}}}]
    snapshot, host = graph(hardware=Hardware(server=Server(
        board=Board(vendor="Example"), form_factor="CUSTOM RACK")))
    finalize_host_classification(snapshot, declaration)
    assert host.machine_type == "physical" and host.device_type == "server"


@pytest.mark.parametrize("virtualization_role,placement", [("host", "physical"), ("guest", "virtual")])
def test_board_packaging_does_not_compete_with_direct_server_product(virtualization_role, placement):
    snapshot, host = build_board_facts(ansible_system_vendor="Dell",
        ansible_product_name="PowerEdge R750", ansible_virtualization_role=virtualization_role)
    assert host.machine_type == placement and host.device_type == "server"
    assert host.hardware.server.vendor == "Dell"
    assert host.hardware.server.model == "PowerEdge R750"
    evidence = snapshot.inventory_report["host_classification"][0]["evidence"]
    assert not any(item["path"] == "hardware.server.board" for item in evidence)
    assert not any(item["path"] == "device_type" for item in snapshot.inventory_report["conflicts"])


def test_board_fallback_keeps_genuine_direct_source_role_conflicts():
    from nerdush.topology2.records import Board

    snapshot, host = graph(hardware=Hardware(server=Server(
        vendor="Dell", model="PowerEdge R750", form_factor="Desktop", board=Board(vendor="ASRock"))))
    observed(snapshot, "hardware.chassis", {"vendor": "Juniper", "model": "QFX5110"}, "snmp")
    classify(snapshot)
    assert host.machine_type == "physical" and host.device_type is None
    conflicts = [item for item in snapshot.inventory_report["conflicts"] if item["path"] == "device_type"]
    assert len(conflicts) == 1 and conflicts[0]["other"] == ["server", "switch"]
    evidence = snapshot.inventory_report["host_classification"][0]["evidence"]
    assert not any(item["path"] == "hardware.server.board" for item in evidence)
