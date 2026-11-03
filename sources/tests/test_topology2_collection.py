"""Regressions for independent collection, byte framing and nested inventory."""

from __future__ import annotations

import ast
import asyncio
import io
import json
import logging
import tempfile
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from nerdush.topology2 import records
from nerdush.topology2.build import build, collect
from nerdush.topology2.collectors import asset_of
from nerdush.topology2.dump import runs_report, write_graph2_dump
from nerdush.topology2.inventory import memory
from nerdush.topology2.livestatus import LivestatusError, LivestatusReader
from nerdush.topology2.merge import MergeRejected, merge
from nerdush.topology2.model import Fragment, Snapshot
from nerdush.topology2.records import from_mapping
from nerdush.topology2.sources import RawData

ASSET = "asset:sha256:" + "0" * 64


def _pairs(value):
    return {"Attributes": {"Pairs": value}}


def _rows(value):
    return {"Table": {"Rows": value}}


def _inventory():
    """Use the observed Check_MK tree shape with synthetic hardware identifiers."""

    return {"Nodes": {
        "hardware": {"Nodes": {
            "system": _pairs({"manufacturer": "Vendor", "product": "Model",
                              "uuid": "00000000-0000-0000-0000-000000000001"}),
            "cpu": _pairs({"model": "CPU", "cpus": 2, "cores_per_cpu": 16, "threads_per_cpu": 32}),
            "memory": {
                "Attributes": {"Pairs": {"total_ram_usable": 6000}},
                "Nodes": {"arrays": {
                    "Table": {"Rows": [{"error_correction": "ECC"}]},
                    "Nodes": {"devices": _rows([
                        {"locator": "DIMM_A", "size": 4096, "type": "DDR4", "form_factor": "DIMM"},
                        {"locator": "DIMM_B", "size": 4096, "type": "DDR4", "form_factor": "DIMM"},
                    ])},
                }},
            },
            "storage": {"Nodes": {"disks": _rows([
                {"fsnode": "/sys/devices/pci/nvme/nvme0/nvme0n1", "size": 9000,
                 "product": "Drive", "serial": "DISK001"},
            ])}},
        }},
        "software": {"Nodes": {
            "os": _pairs({"type": "Linux", "name": "Debian", "version": "11",
                          "code_name": "Bullseye", "kernel_version": "5.10"}),
            "bios": _pairs({"version": "R1", "vendor": "Vendor"}),
        }},
        "networking": {"Nodes": {
            "interfaces": _rows([{"name": "eno1", "index": 2,
                                   "phys_address": "aa:bb:cc:dd:ee:ff", "speed": 1000000000}]),
            "addresses": _rows([{"address": "192.0.2.10", "device": "eno1",
                                 "type": "ipv4", "prefixlength": 24}]),
            "routes": _rows([{"target": "0.0.0.0/0", "gateway": "192.0.2.1",
                              "type": "gateway", "device": "eno1"}]),
            "lldp_cache": {"Nodes": {"neighbors": _rows([
                {"local_port": "2", "neighbor_name": "switch.example.test",
                 "neighbor_port": "port1", "neighbor_id": "aa:bb:cc:dd:ee:01"},
            ])}},
        }},
    }}


def _raw():
    return RawData(
        hosts={"node": {"name": "node", "address": "192.0.2.10",
                         "labels": {"cmk/os_family": "linux"}}},
        inventory={"node": _inventory()},
        services={"node": [{"description": "CPU load", "check_command": "check_mk-cpu",
                            "plugin_output": "this transient text must not be persisted"}]},
    )


@pytest.mark.parametrize("payload,status", [
    ([["node"]], 200), ([["узел"]], 200), ([], 200),
])
def test_fixed16_is_removed_as_bytes(monkeypatch, payload, status):
    body = json.dumps(payload, ensure_ascii=False).encode()

    class Process:
        returncode = 0

        async def communicate(self, _):
            return f"{status} {len(body):11d}\n".encode() + body, b""

    async def spawn(*_, **__):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    reader = LivestatusReader(socket_path="/unused")
    assert asyncio.run(reader._request(["GET hosts", "", ""])) == payload


@pytest.mark.parametrize("response,reason", [
    (b"short", "incomplete response header"),
    (b"x" * 16 + b"[]", "malformed response header"),
    (b"200           3\n[]", "unexpected body length"),
    (b"500           4\noops", "status 500"),
    (b"200           4\noops", "did not answer with JSON"),
    (b"200           0\n", "did not answer with JSON"),
])
def test_invalid_protocol_responses_fail_with_the_actual_reason(monkeypatch, response, reason):
    class Process:
        returncode = 0

        async def communicate(self, _):
            return response, b""

    async def spawn(*_, **__):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(LivestatusError, match=reason):
        asyncio.run(LivestatusReader(socket_path="/unused")._request(["GET hosts", "", ""]))


def test_nested_names_resolve_to_exact_record_classes():
    ram = from_mapping(records.Memory, {"modules": {
        "DIMM_A": {"size_bytes": 4096, "type": "DDR4", "form_factor": "DIMM"},
    }})
    storage = from_mapping(records.Storage, {
        "system_disk": {"mount": "/", "device": "sda", "filesystem": "ext4"},
        "raid_disks": {"/c0/e1/s2": {"role": "online"}},
        "zfs": {"pool": {"filesystems": {"child": {"filesystems": {"nested": {}}}}}},
    })
    assert isinstance(ram.modules["DIMM_A"], records.MemoryModule)
    assert isinstance(storage.system_disk, records.SystemDisk)
    assert isinstance(storage.raid_disks["/c0/e1/s2"], records.RaidPhysicalDisk)
    assert isinstance(storage.zfs["pool"].filesystems["child"].filesystems["nested"], records.Dataset)


@pytest.mark.parametrize("value", [
    {"mac": "invalid"}, {"mac": "aa:bb:cc:dd:ee:ff", "mtu": "1500"},
    {"mac": "aa:bb:cc:dd:ee:ff", "kind": "invented"},
    {"mac": "aa:bb:cc:dd:ee:ff", "promiscuous": 1},
])
def test_merge_enforces_declared_scalar_and_enum_rules(value):
    snapshot = Snapshot()
    merge(snapshot, Fragment(asset=ASSET, path="", state="ok", function="register",
                             observed_at="t0", value={
                                 "name": "node", "identity_anchor": "product_uuid", "platform": "linux",
                                 "machine_type": "physical", "criticality": "unknown",
                             }))
    with pytest.raises(MergeRejected):
        merge(snapshot, Fragment(asset=ASSET, path="hardware.ports", state="ok",
                                 function="ports", observed_at="t1", value={"eno1": value}))
    assert not snapshot.hosts[ASSET].hardware.ports
    assert snapshot.runs[(ASSET, "ports")].state == "failed"


def test_independent_collection_populates_observed_branches_and_indexes():
    snapshot = build(_raw())
    asset, host = next(iter(snapshot.hosts.items()))
    assert host.os.product == "Debian"
    assert host.hardware.server.model == "Model"
    assert host.hardware.server.bios.version == "R1"
    assert host.hardware.cpu.sockets == 2
    assert host.hardware.cpu.threads_per_core == 2
    assert host.hardware.memory.installed_bytes == 8192
    assert host.hardware.memory.usable_bytes == 6000
    assert host.hardware.disks["nvme0n1"].size_bytes == 9000
    assert host.hardware.ports["eno1"].lldp_neighbor.system == "switch"
    assert host.network.interfaces["eno1"].addresses["192.0.2.10"].prefix == 24
    assert host.network.routes[0].type == "default"
    assert host.network.interfaces["eno1"].network_id is None
    assert snapshot.subnets == {}
    assert snapshot.by_ip["192.0.2.10"] == {asset}
    assert snapshot.by_serial["DISK001"] == {asset}
    assert snapshot.by_serial["00000000-0000-0000-0000-000000000001"] == {asset}
    assert host.services["CPU load"].kind == "check_mk-cpu"
    assert "transient text" not in json.dumps(runs_report(snapshot))


def test_missing_cpu_model_preserves_counts_and_other_branches():
    raw = _raw()
    raw.inventory["node"]["Nodes"]["hardware"]["Nodes"]["cpu"]["Attributes"]["Pairs"]["model"] = ""
    snapshot = build(raw)
    asset, host = next(iter(snapshot.hosts.items()))
    assert host.hardware.cpu.model is None
    assert host.hardware.cpu.sockets == 2
    assert host.hardware.memory.modules
    assert snapshot.runs[(asset, "cpu")].state == "partial"
    assert "model" in snapshot.runs[(asset, "cpu")].reason


def test_invalid_dimm_does_not_reduce_installed_ram_to_a_false_total():
    tree = _inventory()
    devices = tree["Nodes"]["hardware"]["Nodes"]["memory"]["Nodes"]["arrays"]["Nodes"]["devices"]
    devices["Table"]["Rows"][1].pop("type")
    result = memory(tree, "hardware/memory")
    assert result.state == "partial"
    assert result.value["usable_bytes"] == 6000
    assert "installed_bytes" not in result.value


def test_an_unknown_machine_is_a_monitoring_target_and_its_gap_is_reported():
    raw = _raw()
    raw.hosts["no_inventory"] = {"name": "no_inventory"}
    snapshot = build(raw)
    assert "no_inventory" in snapshot.monitoring_targets
    assert "no_inventory" in snapshot.skipped_hosts
    assert len(snapshot.hosts) == 1


def test_duplicate_hardware_identity_keeps_both_hosts_with_unique_assets():
    raw = _raw()
    raw.hosts["other"] = {"name": "other"}
    raw.inventory["other"] = _inventory()
    snapshot = build(raw)
    assert len(snapshot.hosts) == 2
    assert "other" not in snapshot.skipped_hosts
    assert "other" not in snapshot.monitoring_targets
    assert {host.name for host in snapshot.hosts.values()} == {"node", "other"}
    assert all(key == host.asset for key, host in snapshot.hosts.items())


def test_corrupted_hardware_model_is_not_presented_as_a_server_model():
    raw = _raw()
    raw.inventory["node"]["Nodes"]["hardware"]["Nodes"]["system"]["Attributes"]["Pairs"]["product"] = (
        "Linux node 5.10 x86_64"
    )
    snapshot = build(raw)
    asset, host = next(iter(snapshot.hosts.items()))
    assert host.hardware.server.model is None
    assert host.hardware.server.vendor == "Vendor"
    assert snapshot.runs[(asset, "server")].state == "ok"
    assert host.os.description == "Linux node 5.10 x86_64"


def test_queries_yml_paths_control_which_branches_are_collected():
    snapshot = build(_raw(), paths={
        "os": {"query": "all_inventory", "subtree": "software/os", "extract": "os"},
    })
    host = next(iter(snapshot.hosts.values()))
    assert host.os
    assert host.hardware.cpu is None
    assert not host.hardware.ports


def test_collection_needs_only_the_reader_and_preserves_individual_source_failures():
    class Reader:
        def __init__(self):
            self.calls = []

        def forget(self):
            pass

        async def run(self, name):
            self.calls.append(name)
            if name == "all_hosts":
                return [{"name": "node"}]
            if name == "all_services":
                raise LivestatusError("service read failed")
            return [{"name": "node", "mk_inventory": json.dumps(_inventory())}]

    reader = Reader()
    raw = asyncio.run(collect(reader))
    assert sorted(reader.calls) == ["all_hosts", "all_inventory", "all_services"]
    assert raw.inventory["node"]
    assert "all_services" in raw.failures
    assert not hasattr(raw, "facts")
    snapshot = build(raw)
    assert snapshot.hosts
    assert snapshot.source_failures["all_services"] == "service read failed"


def test_dump_contains_source_failures_and_unfilled_branches_without_raw_output():
    raw = _raw()
    raw.failures["all_services"] = "service read failed"
    snapshot = build(raw)
    output = io.BytesIO()
    write_graph2_dump(snapshot, None, output)
    with ZipFile(output) as archive:
        report = json.loads(archive.read("runs.json"))
        assert report["source_failures"] == {"all_services": "service read failed"}
        assert "storage.zfs" in report["unfilled_branches"]["node"]
        assert b"transient text" not in archive.read("graph2.json")


def test_identity_placeholders_are_case_insensitive_and_uuid_case_is_normalized():
    first, second = _inventory(), _inventory()
    first["Nodes"]["hardware"]["Nodes"]["system"]["Attributes"]["Pairs"]["uuid"] = "ABCDEF00-0000-0000-0000-000000000001"
    second["Nodes"]["hardware"]["Nodes"]["system"]["Attributes"]["Pairs"]["uuid"] = "abcdef00-0000-0000-0000-000000000001"
    assert asset_of(first, {}) == asset_of(second, {})
    second["Nodes"]["hardware"]["Nodes"]["system"]["Attributes"]["Pairs"]["uuid"] = "UNKNOWN"
    assert asset_of(second, {}) is None


@pytest.mark.parametrize("uuid", ["00000000-0000-0000-0000-000000000000", "not-a-uuid"])
def test_invalid_uuid_does_not_become_an_identity_anchor(uuid):
    tree = _inventory()
    tree["Nodes"]["hardware"]["Nodes"]["system"]["Attributes"]["Pairs"]["uuid"] = uuid
    assert asset_of(tree, {}) is None


@pytest.mark.parametrize("chat_type,user_id,initialized,sent", [
    ("private", 1, True, True), ("group", 1, True, False), ("private", 2, True, False),
    ("private", 1, False, False),
])
def test_graph2_dump_handler_exports_resident_graph_without_recollection(chat_type, user_id, initialized, sent, monkeypatch):
    """Execute the actual handler body, isolating unrelated Telegram imports."""

    handler_path = Path(__file__).resolve().parents[1] / "nerdush" / "telegram" / "handlers.py"
    parsed = ast.parse(handler_path.read_text())
    bodies = [
        node for node in parsed.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in {"graph2_dump_command", "_first_generation_reference"}
    ]
    module = ast.Module(
        body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
              *bodies], type_ignores=[],
    )
    settings = SimpleNamespace(
        telegram=SimpleNamespace(allowed_user_ids={1}),
        checkmk=SimpleNamespace(livestatus_socket="/unused", query_timeout_seconds=1,
                                max_concurrent_queries=1),
    )
    from nerdush.topology2 import repository as resident_module
    from nerdush.topology2.catalogue import default_catalogue
    from nerdush.topology2.livestatus import build_reader
    from nerdush.topology2.repository import Topology2Repository, Topology2Unavailable

    resident_repository = Topology2Repository(build_reader("/unused", default_catalogue()))
    container = SimpleNamespace(settings=settings, topology2=resident_repository)  # no Redis/old graph
    collections = []
    documents = []
    messages = []

    class Message:
        async def reply_text(self, text):
            messages.append(text)

        async def reply_document(self, document, **options):
            with ZipFile(document) as archive:
                documents.append(json.loads(archive.read("graph2.json")))
            assert options["filename"].startswith("nerdush-graph2-")

    async def collect_reader(_):
        collections.append(True)
        return _raw()

    from datetime import UTC, datetime

    monkeypatch.setattr(resident_module, "collect", collect_reader)

    from nerdush.message_formats import default_message_formats
    from nerdush.config import TelegramSettings
    async def send_page(update, text, *_):
        """Use the real rendered text while isolating the Telegram transport."""
        await update.effective_message.reply_text(text)
    namespace = {
        "authorized_update": __import__("nerdush.telegram.access", fromlist=["authorized_update"]).authorized_update,
        "_message_formats": lambda _: default_message_formats(),
        "_send_reply_page": send_page, "TelegramSettings": TelegramSettings,
        "__file__": str(handler_path), "_container": lambda _: container,
        "asyncio": asyncio, "Topology2Unavailable": Topology2Unavailable,
        "write_graph2_dump": write_graph2_dump, "logger": logging.getLogger("test_graph2"),
        "tempfile": tempfile, "datetime": datetime, "UTC": UTC,
    }
    exec(compile(ast.fix_missing_locations(module), str(handler_path), "exec"), namespace)  # noqa: S102 - trusted handler AST
    update = SimpleNamespace(effective_message=Message(),
                             effective_chat=SimpleNamespace(type=chat_type),
                             effective_user=SimpleNamespace(id=user_id))
    async def exercise():
        if initialized:
            await resident_repository.initialize()
        for _ in range(2):
            await namespace["graph2_dump_command"](update, None)

    asyncio.run(exercise())
    assert len(collections) == int(initialized)
    assert bool(documents) is sent
    if sent:
        assert len(documents) == 2
        host = next(iter(documents[0]["root"]["hosts"].values()))
        assert host["hardware"]["memory"]["installed_bytes"] == 8192
    else:
        assert len(messages) == 2
