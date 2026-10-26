"""Exercise the fixed Ansible PCI read through normalized resident GPU records."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import os
import sys

import pytest
import yaml

from nerdush.discovery.pci import gpu_inventory, pci_address
from nerdush.topology2.build import build
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.collector_adapters import SetupAdapter
from nerdush.topology2.connection_inventory import ConnectionTarget
from nerdush.topology2.dump import as_tree
from nerdush.topology2.enrichment import EnrichmentPass
from nerdush.topology2.enrichment_collectors import collect_setup
from nerdush.topology2.enrichment_projection import project

from test_graph_enrichment import CAPTURED, UUID, facts, raw
from test_graph_enrichment import settings as settings, standard as standard


PCI = """Slot:\t0000:02:00.0
Class:\tVGA compatible controller [0300]
Vendor:\tNVIDIA Corporation [10de]
Device:\tGP102 [GeForce GTX 1080 Ti] [1b06]
SVendor:\tASUSTeK Computer Inc. [1043]
SDevice:\tDevice [85f1]
Rev:\ta1

Slot:\t0000:02:00.1
Class:\tAudio device [0403]
Vendor:\tNVIDIA Corporation [10de]
Device:\tGP102 High Definition Audio Controller [10ef]

Slot:\t0001:03:00.0
Device:\tGA100 [A100 PCIe 40GB] [20f1]
Class:\t3D controller [0302]
Vendor:\tNVIDIA Corporation [10de]

Slot:\t0000:00:02.0
Class:\tDisplay controller [0380]
Vendor:\tIntel Corporation [8086]
Device:\tIntegrated Graphics [1234]
"""


def test_tagged_output_retains_models_ids_and_domains_without_audio_functions():
    inventory = gpu_inventory(PCI)
    assert inventory.issues == ()
    rows = inventory.rows
    assert [row["pci_address"] for row in rows] == [
        "00000000:02:00.0", "00000001:03:00.0", "00000000:00:02.0"]
    assert rows[0]["model"] == "GP102 [GeForce GTX 1080 Ti]"
    assert rows[0]["vendor"] == "NVIDIA Corporation"
    assert (rows[0]["vendor_id"], rows[0]["device_id"], rows[0]["revision"]) == ("10de", "1b06", "a1")
    assert rows[0]["subsystem_vendor"] == "ASUSTeK Computer Inc."
    assert rows[0]["subsystem_device_id"] == "85f1"
    assert "subsystem_model" not in rows[0]
    assert rows[1]["class_id"] == "0302"
    assert all(row["inventory_reported"] and "Slot:" in row["raw_record"] for row in rows)
    assert not any("serial" in row or "memory_bytes" in row for row in rows)


def test_numeric_only_unknown_device_keeps_ids_without_inventing_a_model():
    value = "Slot:\t04:00.0\nClass:\t0302\nVendor:\t10de\nDevice:\tffff"
    result = gpu_inventory(value)
    assert result.issues == ()
    assert result.rows[0]["device_id"] == "ffff"
    assert "model" not in result.rows[0] and "vendor" not in result.rows[0]


@pytest.mark.parametrize("address", ["02:00.0", "0000:02:00.0", "00000000:02:00.0", "00000001:0A:1F.7"])
def test_shared_pci_identity_handles_every_supported_domain_width(address):
    normalized = pci_address(address)
    assert normalized == pci_address(normalized)


@pytest.mark.parametrize("address", ["02:20.0", "02:00.8", "bad", "000:02:00.0"])
def test_invalid_pci_identity_is_rejected(address):
    with pytest.raises(ValueError, match="invalid PCI address"):
        pci_address(address)


@pytest.mark.parametrize("text", ["broken output", PCI.replace("0300", "bad!"),
                                PCI.replace("0000:02:00.0", "invalid"),
                                PCI + "\n\n" + PCI.split("\n\n")[0].replace("1b06", "ffff")])
def test_damaged_or_conflicting_records_do_not_become_complete_empty_inventory(text):
    assert gpu_inventory(text).issues


def test_identical_duplicate_pci_records_are_coalesced():
    result = gpu_inventory(PCI + "\n\n" + PCI)
    assert len(result.rows) == 3 and not result.issues


def test_adapter_accepts_only_the_declared_read_command_and_guards(standard):
    SetupAdapter.validate(standard["sources"]["ansible_facts"])
    for key, value in [("ansible.builtin.command", {"argv": ["lspci", ";", "reboot"]}),
                       ("check_mode", True), ("changed_when", True), ("failed_when", True)]:
        spec = deepcopy(standard["sources"]["ansible_facts"])
        spec["playbook"][0]["tasks"][1][key] = value
        with pytest.raises(ValueError, match="fixed PCI display read"):
            SetupAdapter.validate(spec)


def collect(monkeypatch, standard, settings, *, pci_result=None, pci_event="runner_on_ok", reverse=False,
            system="Linux", include_pci=True, fstab_result=None, link_result=None, setup_interfaces=None,
            mount_result=None, setup_mounts=None, nvidia_result=None, export_result=None, advertised_result=None):
    """Emulate runner's task events while inspecting the actual generated playbook."""
    events = [("Gather fixed read-only facts", "runner_on_ok", {"ansible_facts": {
        "system": system, "product_uuid": UUID, "memtotal_mb": 1024,
        **(setup_interfaces or {}), **({"mounts": setup_mounts} if setup_mounts is not None else {})}})]
    if include_pci:
        events.append(("Read PCI display controllers", pci_event,
                       pci_result if pci_result is not None else {"stdout": PCI, "rc": 0}))
    if fstab_result is not None:
        events.append(("Read fixed fstab DNS references", "runner_on_ok", fstab_result))
    if link_result is not None:
        events.append(("Read Linux link relationships", "runner_on_ok", link_result))
    if mount_result is not None:
        events.append(("Read Linux mounted filesystems", "runner_on_ok", mount_result))
    if nvidia_result is not None:
        events.append(("Read optional NVIDIA device inventory", "runner_on_ok", nvidia_result))
    if export_result is not None:
        events.append(("Read optional NFS export configuration", "runner_on_ok", export_result))
    if advertised_result is not None:
        events.append(("Read advertised NFS exports", "runner_on_ok", advertised_result))
    if reverse:
        events.reverse()
    def run(**kwargs):
        playbook = yaml.safe_load((Path(kwargs["project_dir"]) / kwargs["playbook"]).read_text())
        assert playbook[0]["check_mode"] is True
        task = playbook[0]["tasks"][1]
        assert task["check_mode"] is False and task["changed_when"] is False and task["failed_when"] is False
        assert task["ansible.builtin.command"]["argv"] == ["lspci", "-D", "-nn", "-vmm"]
        assert "--check" in kwargs["cmdline"] and "inventory-alias" in kwargs["cmdline"]
        for name, event, result in events:
            kwargs["event_handler"]({"event": "runner_on_start", "event_data": {
                "task": name, "host": "inventory-alias"}})
            kwargs["event_handler"]({"event": event, "event_data": {
                "task": name, "host": "inventory-alias", "res": result}})
        # Output from unrelated debug tasks cannot overwrite the PCI observation.
        kwargs["event_handler"]({"event": "runner_on_ok", "event_data": {
            "task": "unrelated task", "host": "inventory-alias", "res": {"stdout": "bad", "rc": 0}}})
    monkeypatch.setitem(sys.modules, "ansible_runner", SimpleNamespace(run=run))
    target = ConnectionTarget("srv", "inventory-alias", "192.0.2.1", {}, {}, True, method="linux", platform="linux")
    return collect_setup([target], settings, standard)["srv"]


@pytest.mark.parametrize("event,result,outcome", [
    ("runner_on_ok", {"stdout": PCI, "rc": 0}, "ok"),
    ("runner_on_skipped", {"skipped": True}, "skipped"),
    ("runner_on_ok", {"stdout": "", "stderr": "lspci: not found", "rc": 127}, "failed"),
    ("runner_on_unreachable", {"msg": "Connection refused"}, "failed"),
    ("runner_on_start", {}, "missing"),
])
def test_task_start_events_do_not_create_failed_pci_observations(
        monkeypatch, standard, settings, caplog, event, result, outcome):
    payload, _, _ = collect(monkeypatch, standard, settings, pci_event=event, pci_result=result)
    assert "event=runner_on_start" not in caplog.text
    if outcome == "skipped":
        assert "hardware.gpus" in payload["_branch_skipped"]
        assert "PCI read failed" not in caplog.text
    elif outcome == "ok":
        assert payload["_branch_complete"]["hardware.gpus"] is True
        assert len(payload["ansible_gpus"]) == 3 and "PCI read failed" not in caplog.text
    else:
        assert payload["_branch_complete"]["hardware.gpus"] is False
        if outcome == "failed":
            assert "PCI read failed" in caplog.text and f"event={event}" in caplog.text
        else:
            assert "did not return a result" in payload["_branch_issues"]["hardware.gpus"][0]
            assert "PCI read failed" not in caplog.text


@pytest.mark.parametrize("reverse", [False, True])
def test_runner_merges_setup_and_pci_events_for_canonical_host(monkeypatch, standard, settings, reverse):
    payload, captured, complete = collect(monkeypatch, standard, settings, reverse=reverse)
    assert complete and captured
    assert payload["ansible_product_uuid"] == UUID and len(payload["ansible_gpus"]) == 3
    assert payload["_branch_complete"]["hardware.gpus"] is True
    assert payload["_branch_issues"]["hardware.gpus"] == []


@pytest.mark.parametrize("reverse", [False, True])
def test_runner_retains_exact_vlan_parent_and_bridge_members(monkeypatch, standard, settings, reverse):
    import json

    setup = {"interfaces": ["p5p1", "p5p1.70", "vbr72"],
             "p5p1": {"pciid": "0000:41:00.0"}, "p5p1.70": {},
             "vbr72": {"type": "bridge", "interfaces": ["p5p1.70", "vnet2"]}}
    links = [{"ifname": "p5p1", "ifindex": 7},
             {"ifname": "p5p1.70", "ifindex": 8, "link_index": 7, "master": "vbr72",
              "linkinfo": {"info_kind": "vlan", "info_data": {"id": 70}}},
             {"ifname": "vbr72", "ifindex": 9, "linkinfo": {"info_kind": "bridge"}}]
    payload, _, complete = collect(monkeypatch, standard, settings, reverse=reverse,
        setup_interfaces=setup, link_result={"stdout": json.dumps(links), "rc": 0})
    assert complete
    assert payload["ansible_p5p1.70"]["parent"] == "p5p1"
    assert payload["ansible_p5p1.70"]["vlan_id"] == 70
    assert payload["ansible_vbr72"]["interfaces"] == ["p5p1.70", "vnet2"]


@pytest.mark.parametrize("reverse", [False, True])
def test_fstab_transport_retains_only_names_and_exposes_acquisition_failure(monkeypatch, standard, settings, reverse):
    payload, _, complete = collect(monkeypatch, standard, settings, reverse=reverse,
        fstab_result={"rc": 0, "stdout": "store.example:/export /remote nfs password=secret.example 0 0\n"})
    assert complete and payload["ansible_dns_references"] == [{"name": "store.example", "source_path": "/etc/fstab:1:source"}]
    assert not payload["ansible_dns_reference_issues"]
    graph = snapshot(standard, settings, payload)
    captured = next(iter(graph.hosts.values())).sources["ansible_facts"].raw
    assert "ansible_dns_references" in captured.objects
    assert "secret.example" not in str(captured)
    failed, _, complete = collect(monkeypatch, standard, settings, fstab_result={"rc": 1, "stdout": ""})
    assert complete and failed["ansible_product_uuid"] == UUID
    assert failed["ansible_dns_reference_issues"] and not failed["ansible_dns_references"]


@pytest.mark.parametrize("result,event", [({"stdout": "", "rc": 127}, "runner_on_ok"),
    ({"msg": "not installed"}, "runner_on_failed"),
    ({"stdout": "broken output", "rc": 0}, "runner_on_ok")])
def test_pci_failure_is_branch_local_and_keeps_successful_setup(monkeypatch, standard, settings, result, event):
    payload, captured, complete = collect(monkeypatch, standard, settings, pci_result=result, pci_event=event)
    observations = {o.path: o for o in project("ansible_facts", payload, standard,
        default_catalogue().declaration, platform="linux", observed_at=captured, complete=complete)}
    assert complete and observations["hardware.memory"].complete
    assert not observations["hardware.gpus"].complete and observations["hardware.gpus"].issues


def test_unreturned_command_is_partial_but_freebsd_does_not_assert_gpu_absence(monkeypatch, standard, settings):
    linux, _, _ = collect(monkeypatch, standard, settings, include_pci=False)
    assert linux["_branch_complete"]["hardware.gpus"] is False
    bsd, _, _ = collect(monkeypatch, standard, settings, include_pci=False, system="FreeBSD")
    assert "ansible_gpus" not in bsd
    skipped, _, complete = collect(monkeypatch, standard, settings, system="FreeBSD",
                                   pci_result={"skipped": True}, pci_event="runner_on_skipped")
    assert complete and "ansible_gpus" not in skipped and "_branch_issues" not in skipped


def test_policy_skipped_gpu_read_is_not_a_failed_or_empty_inventory(monkeypatch, standard, settings):
    payload, captured, complete = collect(monkeypatch, standard, settings,
        pci_result={"skipped": True}, pci_event="runner_on_skipped")
    assert complete and "ansible_gpus" not in payload
    observations = {row.path: row for row in project("ansible_facts", payload, standard,
        default_catalogue().declaration, platform="linux", observed_at=captured)}
    assert observations["hardware.gpus"].state == "absent"
    assert observations["hardware.gpus"].coverage_only
    assert observations["hardware.memory"].complete


def snapshot(standard, settings, payload, *, previous=None, services=False, observed_at=CAPTURED):
    """Pass real source observations through the production enrichment/build path."""
    enrichment = EnrichmentPass(standard, settings.enrichment, previous=previous)
    enrichment.add("srv", "ansible_facts", {**facts(UUID), **payload}, default_catalogue().declaration, observed_at)
    source = raw()
    if services:
        source.services = {"srv": [{"description": "Nvidia GPU utilization 0000:02:00.0",
                                   "check_command": "check_mk-nvidia_smi_gpu_util"}]}
    return build(source, enrichment=enrichment)


def test_an_actual_gpu_is_queryable_and_retains_source_patch_and_raw_evidence(standard, settings):
    graph = snapshot(standard, settings, {"ansible_gpus": gpu_inventory(PCI).rows}, services=True)
    host = next(iter(graph.hosts.values()))
    assert len(host.hardware.gpus) == 3
    gpu = host.hardware.gpus["00000000:02:00.0"]
    assert gpu.inventory_reported and gpu.model == "GP102 [GeForce GTX 1080 Ti]" and gpu.device_id == "1b06"
    assert host.sources["ansible_facts"].patch.hardware.gpus["00000000:02:00.0"].model == gpu.model
    origin = graph.inventory_origins[("srv", "hardware.gpus")]["00000000:02:00.0.model"]
    assert origin["source"] == "ansible_facts" and origin["observed_at"] == CAPTURED
    captured = as_tree(graph)["root"]["hosts"][host.asset]["sources"]["ansible_facts"]["raw"]
    assert captured["objects"]["ansible_gpus"]["fields"]["/0/raw_record"]["text"].startswith("Slot:")
    from nerdush.topology2.cypher_graph import GraphSchema, GraphView
    from nerdush.topology2.cypher_parser import parse
    from nerdush.topology2.cypher_runtime import Executor, Validator
    from nerdush.config import Topology2QuerySettings
    from nerdush.topology2.query_common import WorkBudget
    limits = Topology2QuerySettings()
    schema = GraphSchema(default_catalogue().declaration)
    query = parse("MATCH (h:Host)-[:HAS_GPU]->(g:Gpu) WHERE g.device_id='1b06' "
                  "RETURN h.name AS host,g.model AS model,g.vendor_id AS vendor_id", limits)
    Validator(schema, {}, {}).validate(query)
    executor = Executor(GraphView(graph, schema, WorkBudget(limits)), {})
    assert executor.result(executor.run(query))["rows"] == [{
        "host": "srv", "model": "GP102 [GeForce GTX 1080 Ti]", "vendor_id": "10de"}]


def test_failed_read_retains_previous_gpu_and_age_but_complete_empty_removes_it(standard, settings):
    previous = snapshot(standard, settings, {"ansible_gpus": gpu_inventory(PCI).rows})
    refreshed = snapshot(standard, settings, {"ansible_gpus": [],
        "_branch_complete": {"hardware.gpus": False},
        "_branch_issues": {"hardware.gpus": ["PCI display inventory read failed"]}},
        previous=previous, observed_at="2026-10-13T02:00:00+00:00")
    host = next(iter(refreshed.hosts.values()))
    assert len(host.hardware.gpus) == 3
    assert host.sources["ansible_facts"].metadata.state == "partial"
    retained = host.sources["ansible_facts"].raw.objects["ansible_gpus"]
    assert retained.fields["/0/raw_record"].observed_at == CAPTURED
    assert refreshed.inventory_origins[("srv", "hardware.gpus")]["00000000:02:00.0.model"]["observed_at"] == CAPTURED
    empty = snapshot(standard, settings, {"ansible_gpus": []}, previous=previous)
    assert next(iter(empty.hosts.values())).hardware.gpus == {}


def test_checkmk_and_ansible_inventory_supplement_one_gpu_without_overwriting_priority(standard, settings):
    enrichment = EnrichmentPass(standard, settings.enrichment)
    enrichment.add("srv", "ansible_facts", {**facts(UUID), "ansible_gpus": gpu_inventory(PCI).rows},
                   default_catalogue().declaration, CAPTURED)
    source = raw({"Nodes": {"hardware": {"Nodes": {
        "system": {"Attributes": {"Pairs": {"uuid": UUID}}},
        "video": {"Table": {"Rows": [{"slot": "02:00.0", "name": "NVIDIA Corporation GP102"}]}}
    }}}})
    graph = build(source, enrichment=enrichment)
    host = next(iter(graph.hosts.values()))
    assert len(host.hardware.gpus) == 3
    gpu = host.hardware.gpus["00000000:02:00.0"]
    assert gpu.model == "NVIDIA Corporation GP102" and gpu.vendor_id == "10de"
    assert host.sources["ansible_facts"].patch.hardware.gpus["00000000:02:00.0"].model == "GP102 [GeForce GTX 1080 Ti]"


def test_actual_ansible_check_mode_executes_the_fixed_pci_read(tmp_path, monkeypatch, standard, settings):
    """Use a real local Ansible run to verify task execution and runner events.

    The temporary lspci executable is a deterministic source fixture. No SSH
    connection, real hardware inspection or deployment is involved. CI installs
    the same ansible-core/runner dependencies as production.
    """
    pytest.importorskip("ansible_runner")
    pytest.importorskip("ansible")
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    binary = binary_dir / "lspci"
    binary.write_text("#!/bin/sh\ncat <<'NERDUSH_PCI_FIXTURE'\n" + PCI + "\nNERDUSH_PCI_FIXTURE\n")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(binary_dir) + os.pathsep + os.environ["PATH"])
    inventory = tmp_path / "inventory"
    inventory.write_text("[linux]\ninventory-alias ansible_connection=local "
                         "ansible_python_interpreter=" + sys.executable + "\n[managed]\ninventory-alias\n")
    config = settings.model_copy(update={"runtime_inventory_path": str(inventory),
        "ansible_gather_subset": ["min"], "ansible_forks": 1, "ansible_facts_timeout_seconds": 60})
    target = ConnectionTarget("srv", "inventory-alias", "127.0.0.1", {}, {}, True,
                              method="linux", platform="linux")
    payload, _, complete = collect_setup([target], config, standard)["srv"]
    assert complete and payload["ansible_system"] == "Linux"
    assert len(payload["ansible_gpus"]) == 3
    assert payload["_branch_complete"]["hardware.gpus"] is True
