"""Resident cards read retained evidence once and reconcile atomically."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nerdush.agent.context_broker import (
    CollectorRegistry, InformationRequest, RequestUnderstanding, SemanticPredicate,
)
from nerdush.agent.semantic_projection import project_semantic_payload
from nerdush.agent.service import AgentService, _resident_answer_trace, _resident_field_trace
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
def test_resident_trace_explains_partial_device_sizes_without_values():
    snapshot = SimpleNamespace(
        cards={"node": {"id": "host:node", "facts": {
            "devices": {"state": "value", "value": {"sda": {}, "sdb": {}}},
        }}},
        documents={"host:node": {"facts": {"ansible_devices": {
            "sda": {"size": "500 GB"}, "sdb": {"model": "Disk"},
        }}}},
    )
    row = {"values": {"facts": {"ansible_devices.sda.size": "500 GB"}},
           "enumerations": {"ansible_devices": ["sda", "sdb"]}}
    detail = _resident_field_trace(
        host="node", field="host.storage.device.capacity",
        paths=["facts.ansible_devices.*.size"], snapshot=snapshot,
        row=row, projected=False, accepted=False,
    )
    assert detail["card_fact_states"] == {"devices": "value"}
    assert detail["document_path_count"] == 1
    assert detail["resident_path_count"] == 1
    assert detail["missing_device_names"] == ["sdb"]
    assert detail["reason"] == "enumerated_devices_without_size"
    assert "500 GB" not in json.dumps(detail)

    absent = _resident_field_trace(
        host="other", field="host.storage.device.capacity",
        paths=["facts.ansible_devices.*.size"], snapshot=snapshot,
        row=None, projected=False, accepted=False,
    )
    assert absent["card_present"] is False
    assert absent["reason"] == "host_card_missing"


# Regression case: resident answer trace locates value lost after prompt delivery.
def test_resident_answer_trace_locates_value_lost_after_prompt_delivery():
    observation = {"host": "storage-a", "field": "host.hardware.model",
                   "values": [{"path": "facts.ansible_product_name", "value": "Model Q"}]}
    payload = json.dumps({"observations": [observation]}, ensure_ascii=False,
                         separators=(",", ":"))
    entry = SimpleNamespace(source="resident_host_card", evidence_kind="model_view",
                            visible_to_model=True, payload=payload,
                            evidence_id="E2", evidence_ref="req:E2")
    summary, details = _resident_answer_trace(
        [entry], dynamic_context=payload, model_prompt=payload, static_prefix="",
        answer="| storage-a | модель не определена |",
        loaded_refs=["req:E2:part:1"], pending_refs=[],
    )
    assert summary["answer_fields_traced"] == 1
    assert details[0]["observation_in_dynamic_context"] is True
    assert details[0]["observation_in_model_prompt"] is True
    assert details[0]["entire_evidence_delivered"] is True
    assert details[0]["values"][0]["literal_in_dynamic_context"] is True
    assert details[0]["values"][0]["literal_in_answer"] is False
    assert details[0]["answer_lines"] == ["| storage-a | модель не определена |"]
    assert "Model Q" not in json.dumps(details[0], ensure_ascii=False)


# Regression case: resident answer trace accounts for evidence read after initial prompt.
def test_resident_answer_trace_accounts_for_evidence_read_after_initial_prompt():
    observation = {"host": "storage-b", "field": "host.memory.total",
                   "values": [{"path": "facts.ansible_memtotal_mb", "value": 191517}]}
    payload = json.dumps({"observations": [observation]}, separators=(",", ":"))
    entry = SimpleNamespace(source="resident_host_card", evidence_kind="model_view",
                            visible_to_model=True, payload=payload,
                            evidence_id="E2", evidence_ref="req:E2")
    summary, details = _resident_answer_trace(
        [entry], dynamic_context="", model_prompt="", static_prefix="",
        answer="| storage-b | RAM: нет данных |",
        loaded_refs=["req:E2:part:1"], pending_refs=["req:E2:part:2"],
        later_loaded_refs=["req:E2:part:2"], model_tool_context=payload,
    )
    assert summary["fields_with_entire_evidence_delivered"] == 1
    assert details[0]["initial_pending_parts"] == 1
    assert details[0]["later_loaded_parts"] == 1
    assert details[0]["final_pending_parts"] == 0
    assert details[0]["values"][0]["literal_in_tool_messages"] is True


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
def test_semantic_planner_reads_resident_values_before_redis_and_escalates_only_gaps():
    # Run the requested value.
    async def run():
        settings = TopologySettings()
        prefix = settings.redis_prefix
        nodes = [
            {"id": f"host:{host}", "type": "host", "name": host,
             "attributes": {"identity": {"status": "verified"},
                            "address": f"192.0.2.{index}",
                            "facts": {"processor_vcpus": 8}}}
            for index, host in enumerate(("a-vm", "b-vm"), start=10)
        ]
        document = {"host": {"name": "a-vm"},
                    "observed_at": "2026-09-27T12:00:00Z",
                    "facts": {"ansible_memtotal_mb": 8192,
                              "ansible_processor_vcpus": 8,
                              "ansible_env": {"SECRET": "must_not_leave_snapshot"}}}
        redis = RedisStub({
            f"{prefix}:current": "gen1",
            f"{prefix}:generation:gen1:graph": json.dumps({"nodes": nodes}),
            f"{prefix}:hardware:current:host:a-vm": json.dumps(document),
            f"{prefix}:hardware:current:index": json.dumps([
                {"id": "host:a-vm", "name": "a-vm"}]),
            f"{prefix}:host-card:revision": "revision-1",
        })
        repository = TopologyRepository(redis, settings)
        await repository.initialize()
        baseline_reads = redis.reads

        # Set up the test scenario for network.
        async def network(arguments):
            payload = json.dumps({"hosts": [{"canonical_host": "b-vm", "memory_mb": 4096}]})
            remember_entry(name="get_network_inventory", arguments=arguments,
                           payload=payload, payload_chars=len(payload),
                           baseline_chars=len(payload), encoding="json",
                           visible_to_model=False)
            return payload

        network_tool = SimpleNamespace(
            name="get_network_inventory", ainvoke=AsyncMock(side_effect=network),
        )
        service = AgentService.__new__(AgentService)
        service.semantic_catalog = SemanticFieldCatalog.load_default()
        service.collector_registry = CollectorRegistry(
            semantic_catalog=service.semantic_catalog,
        )
        service.context_broker = SimpleNamespace(max_concurrent_collectors=8)
        service.resilience = ResilienceSettings()
        service.topology_repository = repository
        service._tools_by_name = {network_tool.name: network_tool}
        understanding = RequestUnderstanding(
            request_type="infrastructure_query",
            information_needed=[InformationRequest(
                information_kind="hardware",
                requested_fields=["hostname", "ip", "vcpu", "ram"],
            )],
        )
        state = {
            "request_id": "resident-first",
            "request_understanding": understanding.model_dump(mode="json"),
            "route_decision": {"evidence_requirements": {"data_paths": [], "sections": []}},
            "resolved_target": {"targets": [
                {"canonical_name": "a-vm"}, {"canonical_name": "b-vm"},
            ]},
        }
        with tool_request_scope("resident-first"):
            result = await service._plan_context_node(state)
            views = [entry.payload for entry in current_tool_state().entries.values()
                     if entry.visible_to_model]
        assert redis.reads == baseline_reads
        assert result["context_plan"]["coverage"]["covered_by_source"] == {
            "memory": 7, "redis": 1, "checkmk": 0, "snmp_netconf": 0, "ssh": 0,
        }
        assert result["context_plan"]["status"] == "completed"
        assert [wave["source_tier"] for wave in result["context_plan"]["coverage"]["waves"]] == [
            "memory", "redis",
        ]
        assert "must_not_leave_snapshot" not in "".join(views)
        assert any('"source_tier":"memory"' in view for view in views)
        network_tool.ainvoke.assert_awaited_once()

    asyncio.run(run())


# Regression case: inventory filter reads redis only for hosts with unknown enumeration.
def test_inventory_filter_reads_redis_only_for_hosts_with_unknown_enumeration():
    # Run the requested value.
    async def run():
        settings = TopologySettings()
        prefix = settings.redis_prefix
        hosts = ("nvme-host", "sata-host", "unknown-host")
        graph = {"nodes": [
            {"id": f"host:{host}", "type": "host", "name": host,
             "attributes": {"identity": {"status": "verified"}}}
            for host in hosts
        ], "edges": []}
        documents = {
            f"{prefix}:hardware:current:host:{host}": json.dumps({
                "host": {"name": host}, "observed_at": "2026-09-28T00:00:00Z",
                "facts": {"ansible_devices": {device: {"model": device}}},
            })
            for host, device in (("nvme-host", "nvme0n1"), ("sata-host", "sda"))
        }
        redis = RedisStub({
            f"{prefix}:current": "gen1",
            f"{prefix}:generation:gen1:graph": json.dumps(graph),
            f"{prefix}:hardware:current:index": json.dumps([
                {"id": f"host:{host}", "name": host} for host in hosts
            ]),
            f"{prefix}:host-card:revision": "revision-1",
            **documents,
        })
        repository = TopologyRepository(redis, settings)
        await repository.initialize()

        # Set up the test scenario for inventory.
        async def inventory(arguments):
            assert arguments["hosts"] == "unknown-host"
            payload = json.dumps({"results": [{
                "host": "unknown-host",
                "values": {"ansible_devices.nvme1n1.model": "some model"},
                "enumerations": {"ansible_devices": ["nvme1n1"]},
            }]})
            remember_entry(
                name="query_hardware_inventory", arguments=arguments,
                payload=payload, payload_chars=len(payload),
                baseline_chars=len(payload), encoding="json",
                visible_to_model=False,
            )
            return payload

        inventory_tool = SimpleNamespace(
            name="query_hardware_inventory", ainvoke=AsyncMock(side_effect=inventory)
        )
        service = AgentService.__new__(AgentService)
        service.semantic_catalog = SemanticFieldCatalog.load_default()
        service.collector_registry = CollectorRegistry(
            semantic_catalog=service.semantic_catalog
        )
        service.context_broker = SimpleNamespace(max_concurrent_collectors=8)
        service.resilience = ResilienceSettings()
        service.topology_repository = repository
        service._tools_by_name = {inventory_tool.name: inventory_tool}
        understanding = RequestUnderstanding(
            request_type="infrastructure_query",
            information_needed=[InformationRequest(
                information_kind="hardware", scope="fleet",
                requested_fields=["host.storage.device.name"],
                predicates=[SemanticPredicate(
                    field="host.storage.device.name", operator="contains", value="nvme"
                )],
            )],
        )
        state = {
            "request_id": "semantic-filter",
            "request_understanding": understanding.model_dump(mode="json"),
            "route_decision": {"evidence_requirements": {"data_paths": [], "sections": []}},
            "resolved_target": {"targets": [
                {"canonical_name": host} for host in hosts
            ]},
        }
        with tool_request_scope("semantic-filter"):
            result = await service._plan_context_node(state)
            views = [entry.payload for entry in current_tool_state().entries.values()
                     if entry.visible_to_model]
        assert result["context_plan"]["status"] == "completed"
        assert result["context_plan"]["coverage"]["unresolved"] == 0
        assert "sda" not in "".join(views)
        assert "nvme0n1" in "".join(views)
        inventory_tool.ainvoke.assert_awaited_once()

    asyncio.run(run())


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
