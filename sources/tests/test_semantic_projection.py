"""The internal evidence/model boundary and multi-mount storage semantics."""

import asyncio
import json

from nerdush.agent.context_broker import ContextPacker
from nerdush.agent.evidence_reading_tool import register_evidence_reading_tools
from nerdush.agent.semantic_projection import project_semantic_payload
from nerdush.agent.tool_execution import execute_tool
from nerdush.config import ToolLoggingSettings
from nerdush.semantic_catalog import SemanticFieldCatalog
from nerdush.tool_runtime import (
    mark_visible,
    remember_entry,
    remember_model_view,
    tool_call_origin,
    tool_request_scope,
)


# Set up the test scenario for facts.
def _facts(host, *, remote_count=0):
    values = {
        "ansible_mounts.0.mount": "/",
        "ansible_mounts.0.device": "/dev/vda1",
        "ansible_mounts.0.fstype": "ext4",
        "ansible_mounts.0.size_total": 10_000,
        "ansible_mounts.1.mount": "/home",
        "ansible_mounts.1.device": "/dev/vdb1",
        "ansible_mounts.1.fstype": "xfs",
        "ansible_mounts.1.size_total": 20_000,
        "ansible_mounts.2.mount": "/bind",
        "ansible_mounts.2.device": "/dev/vdb1",
        "ansible_mounts.2.fstype": "xfs",
        "ansible_mounts.2.size_total": 20_000,
        "ansible_devices.vda.size": "large-unrelated-physical-device",
    }
    for i in range(remote_count):
        values.update({
            f"ansible_mounts.{i+3}.mount": f"/remote/{i}",
            f"ansible_mounts.{i+3}.device": f"storage.example:/share/{i}",
            f"ansible_mounts.{i+3}.fstype": "nfs4",
            f"ansible_mounts.{i+3}.size_total": 900_000_000,
        })
    return {"host": {"name": host, "aliases": [host, "192.0.2.1"]}, "values": values}


# Regression case: fleet projection uses actual table row shape without remote fanout.
def test_fleet_projection_uses_actual_table_row_shape_without_remote_fanout():
    hosts = [f"dev-{i}-vm" for i in range(14)]
    rows = [_facts(host, remote_count=80) for host in hosts]
    raw = json.dumps({
        "results": {"format": "table-v1", "columns": ["host", "values"],
                    "rows": [[row["host"], row["values"]] for row in rows]},
        "count": len(rows),
    })
    view = project_semantic_payload(
        raw, catalog=SemanticFieldCatalog.load_default(),
        fields=["host.filesystem.capacity"], targets=hosts, source_tier="redis",
    )
    data = json.loads(view.payload)
    assert len(view.covered) == 14
    assert len(data["observations"]) == 14
    assert all(row["status"] == "scope_ambiguous" for row in data["observations"])
    assert all(row["filesystem_counts_by_locality"] == {"local": 3, "remote": 80}
               for row in data["observations"])
    assert "/remote/" not in view.payload
    assert "large-unrelated-physical-device" not in view.payload
    assert len(view.payload) < len(raw) // 10


# Regression case: exact remote mount is observed only when requested.
def test_exact_remote_mount_is_observed_only_when_requested():
    row = _facts("dev-vm", remote_count=1)
    raw = {"results": [row]}
    view = project_semantic_payload(
        raw, catalog=SemanticFieldCatalog.load_default(),
        fields=["host.filesystem.capacity"], targets=["dev-vm"],
        dimensions={"mount": "/remote/0"},
    )
    observation = json.loads(view.payload)["observations"][0]
    assert len(observation["filesystems"]) == 1
    assert observation["filesystems"][0]["locality"] == "remote"
    assert observation["summary"] == {"status": "exact", "aggregation": "none"}


# Regression case: exact mount missing does not count another mount as coverage.
def test_exact_mount_missing_does_not_count_another_mount_as_coverage():
    view = project_semantic_payload(
        {"results": [_facts("dev-vm")]},
        catalog=SemanticFieldCatalog.load_default(),
        fields=["host.filesystem.capacity"], targets=["dev-vm"],
        dimensions={"mount": "/data"},
    )
    assert view.covered == frozenset()
    assert view.dimensional_gaps[0]["reason"] == "requested_filesystem_not_observed"


# Regression case: explicit all filesystems lists each capacity without sum.
def test_explicit_all_filesystems_lists_each_capacity_without_sum():
    view = project_semantic_payload(
        {"results": [_facts("dev-vm", remote_count=1)]},
        catalog=SemanticFieldCatalog.load_default(),
        fields=["host.filesystem.capacity"], targets=["dev-vm"],
        dimensions={"all_filesystems": True},
    )
    record = json.loads(view.payload)["observations"][0]
    assert len(record["filesystems"]) == 4
    assert record["summary"] == {"status": "itemized", "aggregation": "none"}
    assert "local_capacity_bytes" not in view.payload


# Regression case: shared zfs datasets are not added as independent capacity.
def test_shared_zfs_datasets_are_not_added_as_independent_capacity():
    row = {"host": "node2", "values": {
        "ansible_mounts.0.mount": "/data/a",
        "ansible_mounts.0.device": "dpool16/a",
        "ansible_mounts.0.fstype": "zfs",
        "ansible_mounts.0.size_total": 1_000_000,
        "ansible_mounts.1.mount": "/data/b",
        "ansible_mounts.1.device": "dpool16/b",
        "ansible_mounts.1.fstype": "zfs",
        "ansible_mounts.1.size_total": 1_000_000,
    }}
    view = project_semantic_payload(
        {"results": [row]}, catalog=SemanticFieldCatalog.load_default(),
        fields=["host.filesystem.capacity"], targets=["node2"],
    )
    assert json.loads(view.payload)["observations"][0]["status"] == "scope_ambiguous"
    assert "capacity_bytes" not in view.payload


# Regression case: device capacity is separate from filesystem and partitions.
def test_device_capacity_is_separate_from_filesystem_and_partitions():
    values = {
        "ansible_devices.nvme0n1.model": "Samsung NVMe",
        "ansible_devices.nvme0n1.size": "2 TB",
        "ansible_devices.nvme0n1.partitions.nvme0n1p1.size": "1 TB",
        "ansible_mounts.0.mount": "/",
        "ansible_mounts.0.device": "/dev/nvme0n1p1",
        "ansible_mounts.0.size_total": 900_000,
    }
    view = project_semantic_payload(
        {"results": [{"host": "dev-vm", "values": values}]},
        catalog=SemanticFieldCatalog.load_default(), source_tier="redis",
        fields=["host.storage.device.capacity", "host.filesystem.capacity"],
        targets=["dev-vm"],
    )
    records = {item["field"]: item for item in json.loads(view.payload)["observations"]}
    assert records["host.storage.device.capacity"]["devices"] == [
        {"device": "nvme0n1", "value": "2 TB"}
    ]
    assert records["host.filesystem.capacity"]["status"] == "scope_ambiguous"
    assert "900000" not in view.payload


# Regression case: raw reference cannot be paged even after attempt to mark visible.
def test_raw_reference_cannot_be_paged_even_after_attempt_to_mark_visible():
    tools = register_evidence_reading_tools(
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="compact",
    )
    reader = tools[0]
    with tool_request_scope("isolated") as state:
        raw = remember_entry(
            name="query_hardware_inventory", arguments={"hosts": "dev-vm"},
            payload='{"secret":"entire collector result"}',
            payload_chars=36, baseline_chars=36, encoding="json",
            visible_to_model=False,
        )
        assert raw is not None
        mark_visible(raw.name, raw.arguments)
        assert raw.visible_to_model is False
        view = remember_model_view(raw, payload='{"disk":"unknown"}')
        assert view is not None
        package = ContextPacker().pack(state.entries.values(), budget_tokens=2000)
        assert "entire collector result" not in package.text
        assert "unknown" in package.text
        complete_package = ContextPacker().pack(
            state.entries.values(), budget_tokens=2000, require_raw=True,
        )
        assert "entire collector result" not in complete_package.text
        blocked = json.loads(asyncio.run(reader.ainvoke({"evidence_refs": raw.evidence_ref})))
        assert blocked["unknown"] == [raw.evidence_ref]
        allowed = json.loads(asyncio.run(reader.ainvoke({"evidence_refs": view.evidence_ref})))
        assert allowed["loaded"][0]["result"] == view.payload


# Regression case: model cache replay uses linked view not cached raw payload.
def test_model_cache_replay_uses_linked_view_not_cached_raw_payload():
    arguments = {"operation": "group", "query": "monitoring.host_state"}

    # Set up the test scenario for must not collect again.
    async def must_not_collect_again():
        raise AssertionError("the projected view is already available")

    with tool_request_scope("cached-view") as state:
        raw = remember_entry(
            name="query_infrastructure", arguments=arguments,
            payload='{"secret":"raw collector content"}',
            payload_chars=34, baseline_chars=34, encoding="json",
            visible_to_model=False,
        )
        assert raw is not None
        view = remember_model_view(raw, payload='{"groups":[{"value":"UP","hosts":["dev-vm"]}]}')
        assert view is not None
        with tool_call_origin("agent"):
            delivered = asyncio.run(execute_tool(
                "query_infrastructure", arguments, must_not_collect_again,
                ToolLoggingSettings(enabled=False), "json",
            ))
        assert "raw collector content" not in delivered
        assert json.loads(delivered) == json.loads(view.payload)
        assert state.entries[raw.key] is raw
