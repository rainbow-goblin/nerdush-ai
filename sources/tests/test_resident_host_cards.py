"""Resident cards read retained evidence once and reconcile atomically."""

import asyncio
import json

from nerdush.config import TopologySettings
from nerdush.topology.repository import TopologyRepository


class RedisStub:
    def __init__(self, values):
        self.values = values
        self.reads = 0
        self.bulk_reads = 0

    async def get(self, key):
        self.reads += 1
        return self.values.get(key)

    async def mget(self, keys):
        self.reads += 1
        self.bulk_reads += 1
        return [self.values.get(key) for key in keys]


def test_startup_cards_serve_planning_and_hardware_without_per_host_redis_reads():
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
