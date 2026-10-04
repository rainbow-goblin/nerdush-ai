"""Resident cards read retained evidence once and reconcile atomically."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nerdush.agent.context_broker import (
    CollectorRegistry, InformationRequest, RequestUnderstanding, SemanticPredicate,
)
from nerdush.agent.semantic_projection import project_semantic_payload
from nerdush.config import TopologySettings
from nerdush.config import ResilienceSettings
from nerdush.semantic_catalog import SemanticFieldCatalog
from nerdush.tool_runtime import current_tool_state, remember_entry, tool_request_scope
from nerdush.topology.repository import TopologyRepository


class RedisStub:
    # Initialize RedisStub from the supplied settings and collaborators.
    def __init__(self, values):
        self.values = values
        self.reads = 0
        self.bulk_reads = 0

    # Retrieve the requested value.
    async def get(self, key):
        self.reads += 1
        return self.values.get(key)

    # Set up the test scenario for mget.
    async def mget(self, keys):
        self.reads += 1
        self.bulk_reads += 1
        return [self.values.get(key) for key in keys]


# Regression case: resident trace explains partial device sizes without values.


# Regression case: resident answer trace locates value lost after prompt delivery.


# Regression case: resident answer trace accounts for evidence read after initial prompt.


# Regression case: bulk canonical hosts use one graph without per host resolution.
def test_bulk_canonical_hosts_use_one_graph_without_per_host_resolution():
    # Run the requested value.
    async def run():
        repository = TopologyRepository.__new__(TopologyRepository)
        repository.settings = TopologySettings()
        nodes = [
            {"id": f"host:{index}", "type": "host", "name": f"node{index}",
             "attributes": {"address": f"192.0.2.{index}",
                            "identity": {"status": "verified"}}}
            for index in range(1, 88)
        ]
        repository.get_graph = AsyncMock(return_value={"nodes": nodes, "edges": []})
        repository.resolve_asset = AsyncMock(
            side_effect=AssertionError("canonical host must not be resolved again")
        )
        repository._hardware_index = AsyncMock(return_value=[
            {"id": item["id"], "name": item["name"]} for item in nodes
        ])
        hosts = ",".join(item["name"] for item in nodes)
        page = await repository.get_network_inventory(hosts=hosts)
        selected = await repository._select_hardware_entries(hosts)
        assert page["count"] == len(selected["entries"]) == 87
        assert repository.get_graph.await_count == 2
        repository.resolve_asset.assert_not_awaited()

    asyncio.run(run())


# Regression case: bulk selector with colliding alias uses general resolver.
def test_bulk_selector_with_colliding_alias_uses_general_resolver():
    # Run the requested value.
    async def run():
        repository = TopologyRepository.__new__(TopologyRepository)
        repository.settings = TopologySettings()
        nodes = [
            {"id": "host:one", "type": "host", "name": "node1",
             "attributes": {"identity": {"status": "verified"}}},
            {"id": "host:two", "type": "host", "name": "node2",
             "aliases": ["node1"],
             "attributes": {"identity": {"status": "verified"}}},
        ]
        repository.get_graph = AsyncMock(return_value={"nodes": nodes, "edges": []})
        repository.resolve_asset = AsyncMock(return_value=None)
        repository._hardware_index = AsyncMock(return_value=[
            {"id": node["id"], "name": node["name"]} for node in nodes
        ])
        result = await repository._select_hardware_entries("node1")
        assert result["entries"] == []
        assert result["errors"][0]["host"] == "node1"
        repository.resolve_asset.assert_awaited_once_with("node1")

    asyncio.run(run())


# Regression case: startup cards serve planning and hardware without per host redis
# reads.
def test_startup_cards_serve_planning_and_hardware_without_per_host_redis_reads():
    # Run the requested value.
    async def run():
        settings = TopologySettings(host_card_refresh_seconds=60)
        prefix = settings.redis_prefix
        node = {"id": "host:node1", "type": "host", "name": "node1",
                "attributes": {"canonical_name": "node1", "address": "192.0.2.10"}}
        document = {"host": {"name": "node1"}, "source": "ansible_facts",
                    "observed_at": "2026-09-27T12:00:00Z",
                    "facts": {"ansible_memtotal_mb": 8192}}
        keys = {
            f"{prefix}:current": "gen1",
            f"{prefix}:generation:gen1:graph": json.dumps({"generation": "gen1", "nodes": [node]}),
            f"{prefix}:hardware:current:host:node1": json.dumps(document),
            f"{prefix}:hardware:current:index": json.dumps([{"id": "host:node1", "name": "node1"}]),
            f"{prefix}:services:current:node1": json.dumps({"services": [], "observed_at": "2026-09-27T12:00:00Z"}),
            f"{prefix}:host-card:revision": "revision-1",
        }
        redis = RedisStub(keys)
        repository = TopologyRepository(redis, settings)
        await repository.initialize()
        reads_after_startup = redis.reads
        for _ in range(3):
            card = await repository.host_card("node1")
            assert card["facts"]["memtotal_mb"]["value"] == 8192
            assert (await repository.planning_host_cards(["node1"]))["node1"] == card
            assert (await repository._hardware_documents(["host:node1"]))["host:node1"] == document
            assert len(await repository._hardware_index()) == 1
        assert redis.reads == reads_after_startup

        repository._next_host_card_refresh = 0
        await repository.refresh_host_cards()
        assert redis.bulk_reads == 1  # unchanged revision needs no card rebuild

        updated = {**document, "facts": {"ansible_memtotal_mb": 16384}}
        redis.values[f"{prefix}:hardware:current:host:node1"] = json.dumps(updated)
        redis.values[f"{prefix}:host-card:revision"] = "revision-2"
        assert (await repository.host_card("node1"))["facts"]["memtotal_mb"]["value"] == 8192
        repository._next_host_card_refresh = 0
        await repository.refresh_host_cards()
        assert (await repository.host_card("node1"))["facts"]["memtotal_mb"]["value"] == 16384

        node2 = {"id": "host:node2", "type": "host", "name": "node2",
                 "attributes": {"canonical_name": "node2"}}
        redis.values[f"{prefix}:current"] = "gen2"
        redis.values[f"{prefix}:generation:gen2:graph"] = json.dumps(
            {"generation": "gen2", "nodes": [node, node2]}
        )
        repository._next_graph_snapshot_refresh = 0
        assert await repository.refresh_host_cards() == 2
        assert (await repository.host_card("node2"))["host"] == "node2"

    asyncio.run(run())


# Regression case: semantic planner reads resident values before redis and escalates only
# gaps.


# Regression case: inventory filter reads redis only for hosts with unknown enumeration.


# Regression case: resident projection preserves filesystem and device dimensions.
def test_resident_projection_preserves_filesystem_and_device_dimensions():
    # Run the requested value.
    async def run():
        settings = TopologySettings()
        prefix = settings.redis_prefix
        node = {"id": "host:one", "type": "host", "name": "one",
                "attributes": {"identity": {"status": "verified"}}}
        document = {
            "observed_at": "2026-09-27T12:00:00Z",
            "facts": {
                "ansible_mounts": [
                    {"mount": "/", "device": "/dev/sda1", "fstype": "ext4",
                     "size_total": 100},
                    {"mount": "/data", "device": "/dev/nvme0n1p1", "fstype": "ext4",
                     "size_total": 900},
                ],
                "ansible_devices": {"nvme0n1": {"model": "FastDrive"}},
            },
        }
        redis = RedisStub({
            f"{prefix}:current": "gen1",
            f"{prefix}:generation:gen1:graph": json.dumps({"nodes": [node]}),
            f"{prefix}:hardware:current:host:one": json.dumps(document),
            f"{prefix}:host-card:revision": "revision-1",
        })
        repository = TopologyRepository(redis, settings)
        await repository.initialize()
        catalog = SemanticFieldCatalog.load_default()
        paths = [
            *catalog.document.fields["host.filesystem.capacity"].bindings["redis"].result_paths,
            *catalog.document.fields["host.storage.device.model"].bindings["redis"].result_paths,
        ]
        rows = await repository.resident_semantic_rows(["one"], fact_paths=paths)
        assert "FastDrive" in json.dumps(rows)
        exact = project_semantic_payload(
            rows, catalog=catalog, fields=["host.filesystem.capacity"],
            targets=["one"], source_tier="redis", dimensions={"mount": "/data"},
        )
        assert exact.covered == {("one", "host.filesystem.capacity")}
        assert json.loads(exact.payload)["observations"][0]["filesystems"][0]["capacity_bytes"] == 900
        ambiguous = project_semantic_payload(
            rows, catalog=catalog, fields=["host.filesystem.capacity"],
            targets=["one"], source_tier="redis",
        )
        assert json.loads(ambiguous.payload)["observations"][0]["status"] == "scope_ambiguous"
        devices = project_semantic_payload(
            rows, catalog=catalog, fields=["host.storage.device.model"],
            targets=["one"], source_tier="redis",
        )
        assert json.loads(devices.payload)["observations"][0]["devices"] == [
            {"device": "nvme0n1", "value": "FastDrive"}
        ]

    asyncio.run(run())


# Regression case: legacy snapshot without revision reloads once per refresh window.
def test_legacy_snapshot_without_revision_reloads_once_per_refresh_window():
    # Run the requested value.
    async def run():
        settings = TopologySettings(host_card_refresh_seconds=60)
        prefix = settings.redis_prefix
        node = {"id": "host:one", "type": "host", "name": "one"}
        key = f"{prefix}:hardware:current:host:one"
        redis = RedisStub({
            f"{prefix}:current": "gen1",
            f"{prefix}:generation:gen1:graph": json.dumps({"nodes": [node]}),
            key: json.dumps({"facts": {"ansible_memtotal_mb": 1024}}),
        })
        repository = TopologyRepository(redis, settings)
        await repository.initialize()
        assert redis.bulk_reads == 1
        await repository.resident_semantic_rows(["one"])
        assert redis.bulk_reads == 1
        redis.values[key] = json.dumps({"facts": {"ansible_memtotal_mb": 2048}})
        repository._next_host_card_refresh = 0
        await repository.resident_semantic_rows(["one"])
        assert redis.bulk_reads == 2
        assert (await repository.host_card("one"))["facts"]["memtotal_mb"]["value"] == 2048

    asyncio.run(run())


# Regression case: repeated single host identity uses one resident index.
def test_repeated_single_host_identity_uses_one_resident_index():
    # Run the requested value.
    async def run():
        settings = TopologySettings()
        prefix = settings.redis_prefix
        nodes = [
            {"id": f"host:node{index}", "type": "host", "name": f"node{index}",
             "sources": ["checkmk_livestatus"],
             "attributes": {"identity": {"status": "verified"},
                            "address": f"192.0.2.{index}"}}
            for index in range(1, 4)
        ]
        redis = RedisStub({
            f"{prefix}:current": "gen1",
            f"{prefix}:generation:gen1:graph": json.dumps({"nodes": nodes}),
            f"{prefix}:host-card:revision": "revision-1",
        })
        repository = TopologyRepository(redis, settings)
        await repository.initialize()
        reads = redis.reads
        with patch.object(repository, "_host_identity_index",
                          side_effect=AssertionError("index rebuilt")), \
             patch.object(repository, "get_graph", new_callable=AsyncMock,
                          side_effect=AssertionError("graph copied")):
            for index in range(1, 4):
                identity = await repository.resolve_host_identity(f"node{index}")
                assert identity["canonical_name"] == f"node{index}"
                assert (await repository.get_node(identity["asset_id"]))["name"] == f"node{index}"
        assert redis.reads == reads

    asyncio.run(run())
