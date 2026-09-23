from __future__ import annotations

import asyncio
import json

from nerdush.config import TopologySettings
from nerdush.topology.graph import build_canonical_graph
from nerdush.topology.identity import host_fingerprint
from nerdush.topology.normalizer import TopologyNormalizer
from nerdush.topology.repository import TopologyRepository


def _facts(name: str, *, mac: str | None = "00:11:22:33:44:55") -> dict:
    interface = {"ipv4": {"address": f"192.0.2.{1 if name == 'host-a' else 2}"}}
    if mac:
        interface.update({"macaddress": mac, "pciid": "0000:01:00.0"})
    return {
        "ansible_hostname": name,
        "ansible_product_uuid": "12345678-1234-1234-1234-123456789abc",
        "ansible_product_serial": "SERIAL-1",
        "ansible_interfaces": ["eno1"],
        "ansible_eno1": interface,
    }


def test_fingerprint_is_order_independent_and_prefers_default_route_mac() -> None:
    first = host_fingerprint(
        physical_macs=["00:11:22:33:44:66", "00:11:22:33:44:55"],
        preferred_mac="00:11:22:33:44:66",
        product_uuid="00000000-0000-0000-0000-000000000000",
        serials=["Default String", "SERIAL-1"],
    )
    second = host_fingerprint(
        physical_macs=["00:11:22:33:44:55", "00:11:22:33:44:66"],
        preferred_mac="00:11:22:33:44:66",
        product_uuid="00000000-0000-0000-0000-000000000000",
        serials=["Default String", "SERIAL-1"],
    )
    assert first["value"] == second["value"]
    assert first["primary_mac"] == "00:11:22:33:44:66"
    assert first["product_uuid"] is None
    assert first["serials"] == ["serial-1"]


def test_normalizer_promotes_fingerprint_and_deduplicates_host_aliases() -> None:
    graph = build_canonical_graph(
        checkmk={
            "hosts": [
                {"name": "host-a", "address": "192.0.2.1"},
                {"name": "host-b", "address": "192.0.2.2"},
            ]
        },
        ansible_facts={"host-a": _facts("host-a"), "host-b": _facts("host-b")},
    )
    hosts = [node for node in graph["nodes"] if node["type"] == "host"]
    interfaces = [node for node in graph["nodes"] if node["type"] == "interface"]
    assert len(hosts) == 1
    assert len(interfaces) == 1
    assert hosts[0]["id"].startswith("asset:sha256:")
    assert {"host-a", "host-b"} <= set(hosts[0]["aliases"])
    assert hosts[0]["attributes"]["identity"]["fingerprint"]["status"] == "verified"
    assert all(
        edge["from"] in {node["id"] for node in graph["nodes"]}
        and edge["to"] in {node["id"] for node in graph["nodes"]}
        for edge in graph["edges"]
    )


def test_host_without_physical_mac_is_retained_with_explicit_identity_gap() -> None:
    graph = build_canonical_graph(
        checkmk={"hosts": [{"name": "nicless", "address": "192.0.2.3"}]},
        ansible_facts={"nicless": _facts("nicless", mac=None)},
    )
    host = next(node for node in graph["nodes"] if node["type"] == "host")
    assert host["id"] == "host:nicless"
    fingerprint = host["attributes"]["identity"]["fingerprint"]
    assert fingerprint["status"] == "insufficient"
    assert fingerprint["reason"] == "no_physical_mac"


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.get_calls = 0

    async def set(self, key, value, **_kwargs):
        self.values[str(key)] = str(value)
        return True

    async def get(self, key):
        self.get_calls += 1
        return self.values.get(str(key))


def test_normalizer_rebuilds_graph_only_from_persisted_observations() -> None:
    async def scenario() -> dict:
        redis = _Redis()
        repository = TopologyRepository(redis, TopologySettings())
        await repository.save_observation(
            "run-1",
            "checkmk",
            {"hosts": [{"name": "node1", "address": "192.0.2.10"}]},
        )
        await repository.save_observation(
            "run-1", "ansible_inventory", {"hosts": {"node1": {}}}
        )
        await repository.save_observation(
            "run-1", "source_status", {"checkmk": {"state": "completed"}}
        )
        return await TopologyNormalizer(repository).normalize_run("run-1")

    graph = asyncio.run(scenario())
    assert graph["summary"]["hosts"] == 1
    assert graph["sources"]["checkmk"]["state"] == "completed"


def test_repository_snapshot_refresh_is_atomic_and_returns_copies() -> None:
    async def scenario() -> tuple[dict, dict, dict, int]:
        redis = _Redis()
        settings = TopologySettings(graph_snapshot_refresh_seconds=300)
        repository = TopologyRepository(redis, settings)
        prefix = settings.redis_prefix
        graph1 = {"generation": "gen-1", "nodes": [{"id": "host:one"}], "edges": []}
        graph2 = {"generation": "gen-2", "nodes": [{"id": "host:two"}], "edges": []}
        redis.values[f"{prefix}:current"] = "gen-1"
        redis.values[f"{prefix}:generation:gen-1:graph"] = json.dumps(graph1)
        await repository.initialize()
        returned = await repository.get_graph()
        returned["nodes"][0]["id"] = "mutated"
        untouched = await repository.get_graph()
        calls_before_change = redis.get_calls
        redis.values[f"{prefix}:current"] = "gen-2"
        redis.values[f"{prefix}:generation:gen-2:graph"] = json.dumps(graph2)
        still_old = await repository.get_graph()
        repository._next_graph_snapshot_refresh = 0
        refreshed = await repository.get_graph()
        return untouched, still_old, refreshed, redis.get_calls - calls_before_change

    untouched, still_old, refreshed, refresh_reads = asyncio.run(scenario())
    assert untouched["nodes"][0]["id"] == "host:one"
    assert still_old["generation"] == "gen-1"
    assert refreshed["generation"] == "gen-2"
    assert refresh_reads == 2
