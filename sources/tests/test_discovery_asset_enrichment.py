"""Retained discovery stages enrich existing assets without guessing identities."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nerdush.config import NetworkDiscoverySettings
from nerdush.network import NetworkDiscoveryService
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.discovery_enrichment import enrich_cached, SOURCE, BRANCH
from nerdush.topology2.dns_enrichment import enrich as enrich_dns
from nerdush.topology2.merge import reindex
from nerdush.topology2.records import Port, from_mapping
from nerdush.topology2.repository import ResidentGraph, Topology2Repository
from nerdush.topology2.source_views import restore
from test_dns_resolution import graph, asset, service, Transport, reply
from test_network_discovery import FakeRedis
from test_graph_enrichment_provenance import settings as settings

DECLARATION = default_catalogue().declaration


async def discovery(address="192.168.55.167", hostname="scan-alias.example", mac=""):
    settings = NetworkDiscoverySettings(nmap_udp_enabled=False,
        nmap_dns_servers=["192.0.2.53"], networks=[{"id": "net", "cidr": "192.168.52.0/22"}])
    instance = NetworkDiscoveryService(FakeRedis(), settings)
    instance._run_fping = AsyncMock(return_value=[address])
    instance._run_nmap = AsyncMock()
    await instance.discover()
    row = {**instance._empty_nmap_row(address), "hostname": hostname, "mac": mac,
           "os": {"name": "scanner OS guess", "accuracy": 95},
           "ports": [{"protocol": "tcp", "port": 22, "service": {"name": "ssh"}}]}
    entry = await instance._cache_nmap_host(settings.networks[0], stage="fast", ip=address,
                                          row=row, scan_duration_ms=10)
    return instance, entry


async def apply(snapshot, instance, *, resolver=None, monitored=None):
    await enrich_cached(snapshot, instance, DECLARATION,
                        monitored_names=monitored if monitored is not None else {h.name for h in snapshot.hosts.values()},
                        resolver=resolver)


async def test_cached_nmap_rows_and_dns_names_belong_to_the_correct_existing_asset():
    snapshot = graph()
    assets = set(snapshot.hosts)
    instance, original = await discovery()
    await apply(snapshot, instance)
    owner = snapshot.hosts[asset(4)]
    assert set(snapshot.hosts) == assets
    assert "192.168.55.167" in owner.network.discovered_addresses
    assert all(SOURCE not in h.sources for a, h in snapshot.hosts.items() if a != asset(4))
    evidence = owner.sources[SOURCE]
    retained = restore(evidence.raw.objects["net/fast/192.168.55.167"])
    assert retained["row"]["ports"][0]["port"] == 22
    assert retained["row"]["os"]["name"] == "scanner OS guess"
    assert evidence.metadata.observed_at == original["scanned_at"]
    assert owner.resolution.branches[BRANCH].origins["192.168.55.167"].observed_at == original["scanned_at"]
    # No scanner fingerprint becomes the canonical OS/hardware identity.
    assert owner.os is None or owner.os.product != "scanner OS guess"
    transport = Transport()
    for server in ("192.0.2.53", "192.0.2.54"):
        transport.overrides[server, "scan-alias.example", "A"] = reply("scan-alias.example", "A", ["192.168.55.167"])
    await enrich_dns(snapshot, service(transport), DECLARATION)
    assert "scan-alias.example" in owner.dns_names
    instance._run_nmap.assert_not_awaited()
    assert instance._run_fping.await_count == 1


@pytest.mark.parametrize("method", ["mac", "verified_exact_name"])
async def test_new_address_is_associated_without_inventing_an_interface_and_expires(method, monkeypatch):
    snapshot = graph()
    address, mac = "192.168.55.199", "02:00:00:00:00:99"
    owner = snapshot.hosts[asset(4)]
    owner.hardware.ports["test-port"] = from_mapping(Port, {"name": "test-port", "mac": mac})
    reindex(snapshot)
    instance, entry = await discovery(address, "node3", mac if method == "mac" else "")
    transport = Transport()
    for server in ("192.0.2.53", "192.0.2.54"):
        transport.overrides[server, "node3", "A"] = reply("node3", "A", [address])
    await apply(snapshot, instance, resolver=service(transport))
    assert address in owner.network.discovered_addresses
    assert owner.network.discovered_addresses[address].prefix is None
    assert all(address not in nic.addresses for nic in owner.network.interfaces.values())
    if method == "verified_exact_name":
        origin = owner.resolution.branches[BRANCH].origins[address]
        assert {item.source for item in origin.contributors} == {SOURCE, "dns"}
        assert origin.freshness_max_age_seconds <= 121
        retained = restore(owner.sources[SOURCE].raw.objects[f"net/fast/{address}"])
        assert set(retained["association_dns_lookup_keys"]) <= set(snapshot.dns_lookups)
    repository = Topology2Repository(SimpleNamespace(catalogue=default_catalogue()))
    repository._resident = ResidentGraph(snapshot, "test", entry["scanned_at"])
    assert repository.resolve_reference(address) == [asset(4)]
    expires = datetime.fromisoformat(entry["expires_at"]).timestamp()
    monkeypatch.setattr("nerdush.topology2.discovery_enrichment.time.time", lambda: expires + 1)
    assert repository.resolve_reference(address) == []


@pytest.mark.parametrize("condition", ["shared_ip", "conflicting_mac", "unconfirmed_name", "not_in_checkmk"])
async def test_ambiguity_or_missing_confirmation_never_attaches_a_scan_to_an_arbitrary_asset(condition):
    snapshot = graph()
    address, mac, hostname = "192.168.55.167", "", "node3"
    if condition == "shared_ip":
        snapshot.hosts[asset(2)].checkmk_address = address
    elif condition == "conflicting_mac":
        mac = "02:00:00:00:00:98"
        snapshot.hosts[asset(2)].hardware.ports["other"] = from_mapping(Port, {"name": "other", "mac": mac})
    elif condition == "unconfirmed_name":
        address = "192.168.55.198"
    reindex(snapshot)
    instance, _ = await discovery(address, hostname, mac)
    monitored = {h.name for h in snapshot.hosts.values()} - ({"node3"} if condition == "not_in_checkmk" else set())
    before = set(snapshot.hosts)
    await apply(snapshot, instance, resolver=service(), monitored=monitored)
    assert set(snapshot.hosts) == before
    assert all(SOURCE not in h.sources and not h.network.discovered_addresses for h in snapshot.hosts.values())
    if condition in {"shared_ip", "conflicting_mac"}:
        assert "ambiguous_asset_association" in snapshot.source_failures[SOURCE]


async def test_direct_dns_can_add_another_ip_of_an_exact_registered_name():
    snapshot, transport = graph(), Transport()
    for server in ("192.0.2.53", "192.0.2.54"):
        transport.overrides[server, "node3", "A"] = reply("node3", "A", ["192.168.55.197"])
    await enrich_dns(snapshot, service(transport), DECLARATION)
    assert snapshot.by_ip["192.168.55.197"] == {asset(4)}
    assert snapshot.hosts[asset(4)].resolution.branches[BRANCH].origins["192.168.55.197"].source == "dns"


async def test_registered_name_resolving_to_another_asset_is_a_conflict():
    snapshot, transport = graph(), Transport()
    for server in ("192.0.2.53", "192.0.2.54"):
        transport.overrides[server, "node3", "A"] = reply("node3", "A", ["192.168.55.24"])
    await enrich_dns(snapshot, service(transport), DECLARATION)
    assert snapshot.dns_resolutions["node3"].status == "conflict"
    assert all("node3" not in h.dns_names for h in snapshot.hosts.values())


async def test_shared_new_dns_address_keeps_every_asset_candidate_without_an_assignment():
    snapshot, transport = graph(), Transport()
    for server in ("192.0.2.53", "192.0.2.54"):
        for name in ("pve1", "node3"):
            transport.overrides[server, name, "A"] = reply(name, "A", ["192.168.55.196"])
    await enrich_dns(snapshot, service(transport), DECLARATION)
    assert all("192.168.55.196" not in h.network.discovered_addresses for h in snapshot.hosts.values())
    assert set(snapshot.dns_resolutions["192.168.55.196"].candidate_assets) == {asset(2), asset(4)}


async def test_missing_resolver_view_cannot_confirm_a_new_address():
    from nerdush.dns_resolution import consistent_forward
    transport = Transport()
    transport.overrides["192.0.2.53", "node3", "A"] = reply("node3", "A", ["192.168.55.195"])
    resolver = service(transport, max_queries_per_refresh=2)
    result = await resolver.resolve(["node3"], bulk=True)
    assert result["names"]["node3"]["complete"]
    assert "dns_query_limit" in result["issues"]
    assert not consistent_forward(result["names"]["node3"], resolver.servers)
    snapshot = graph()
    instance, _ = await discovery("192.168.55.195", "node3")
    await apply(snapshot, instance, resolver=resolver)
    assert all(SOURCE not in h.sources for h in snapshot.hosts.values())


async def test_fast_and_deep_evidence_keeps_independent_times_and_validity():
    import json
    from nerdush.dns_resolution import iso_time, epoch_time
    instance, fast = await discovery()
    network = instance.settings.networks[0]
    deep = await instance._cache_nmap_host(network, stage="deep", ip=fast["ip"],
                                          row=fast["row"], scan_duration_ms=20)
    deep["scanned_at"] = iso_time(epoch_time(deep["scanned_at"]) - 300)
    key = instance._nmap_host_cache_key(network.id, "deep", fast["ip"])
    await instance.redis.set(key, json.dumps(deep), ex=deep["cache_ttl_seconds"])
    entries = await instance.cached_observations()
    assert {entry["stage"]: entry["scanned_at"] for entry in entries} == {
        "fast": fast["scanned_at"], "deep": deep["scanned_at"]}
    snapshot = graph()
    await apply(snapshot, instance)
    owner = snapshot.hosts[asset(4)]
    evidence = owner.sources[SOURCE]
    origin = owner.resolution.branches[BRANCH].origins[fast["ip"]]
    assert epoch_time(origin.observed_at) + origin.freshness_max_age_seconds == epoch_time(deep["expires_at"])
    assert len(origin.contributors) == 2
    for original in (fast, deep):
        retained = restore(evidence.raw.objects[f"net/{original['stage']}/{fast['ip']}"])
        assert retained["scanned_at"] == original["scanned_at"]
        assert retained["expires_at"] == original["expires_at"]
    await instance.redis.delete(instance._nmap_host_cache_key(network.id, "fast", fast["ip"]))
    assert [entry["stage"] for entry in await instance.cached_observations()] == ["deep"]
    instance._run_nmap.assert_not_awaited()


async def test_repository_publishes_cache_before_dns_and_keeps_the_previous_generation(monkeypatch):
    from nerdush.topology2 import repository as module
    from nerdush.topology2.livestatus import build_reader
    from test_topology2_repository import raw_data
    instance, _ = await discovery()
    raw = raw_data()
    raw.hosts["node"]["address"] = "192.168.55.167"
    monkeypatch.setattr(module, "collect", AsyncMock(return_value=raw))
    resolver = service()
    repository = Topology2Repository(build_reader("/unused", default_catalogue()),
                                     network_discovery=instance, dns_resolver=resolver)
    first = await repository.initialize()
    owner = next(iter(first.snapshot.hosts))
    assert SOURCE in first.snapshot.hosts[owner].sources
    assert repository.resolve_reference("scan-alias.example") == []
    for server in resolver.servers:
        resolver._transport.overrides[server, "scan-alias.example", "A"] = reply(
            "scan-alias.example", "A", ["192.168.55.167"])
    # A new resolver removes only test cache state, not retained graph evidence.
    repository.dns_resolver = service(resolver._transport)
    second = await repository.refresh()
    assert second.generation != first.generation
    assert "scan-alias.example" not in first.snapshot.hosts[owner].dns_names
    assert repository.resolve_reference("scan-alias.example") == [owner]
    instance._run_nmap.assert_not_awaited()


async def test_cypher_discovered_address_retains_original_source_evidence(settings):
    from test_graph_enrichment_provenance import engine, origins
    from nerdush.topology2.source_views import seal
    snapshot = graph()
    seal(snapshot, DECLARATION)
    instance, original = await discovery()
    await apply(snapshot, instance)
    query = engine(settings, snapshot)
    result = await query.query("MATCH (d:DiscoveredAddress) RETURN d.dns_names AS names", scope="provenance")
    retained = query.result(result["result_ref"], scope="provenance")
    observed = [origin for index in range(len(retained["rows"])) for origin in origins(retained, index, "names")]
    assert observed
    assert all(origin.source == SOURCE and origin.source_observed_at == original["scanned_at"] for origin in observed)
    transport = Transport()
    for server in ("192.0.2.53", "192.0.2.54"):
        transport.overrides[server, "scan-alias.example", "A"] = reply("scan-alias.example", "A", [original["ip"]])
    await enrich_dns(snapshot, service(transport), DECLARATION)
    query = engine(settings, snapshot)
    result = await query.query("MATCH (d:DiscoveredAddress) RETURN d.dns_names AS names", scope="provenance")
    retained = query.result(result["result_ref"], scope="provenance")
    observed = [origin for index in range(len(retained["rows"])) for origin in origins(retained, index, "names")]
    assert {origin.source for origin in observed} == {SOURCE, "dns"}
    assert all(origin.source_observed_at for origin in observed)


async def test_disabling_graph_dns_does_not_start_name_only_discovery_lookups():
    snapshot, transport = graph(), Transport()
    instance, _ = await discovery("192.168.55.194", "node3")
    await apply(snapshot, instance, resolver=service(transport, enrich_topology=False))
    assert not transport.calls
    assert all(SOURCE not in host.sources for host in snapshot.hosts.values())


async def test_expired_fping_does_not_discard_still_valid_nmap_observations():
    snapshot = graph()
    instance, original = await discovery()
    await instance.redis.delete(instance._fping_cache_key("net"))
    await apply(snapshot, instance)
    assert SOURCE in snapshot.hosts[asset(4)].sources
    assert original["ip"] in snapshot.hosts[asset(4)].network.discovered_addresses
    assert instance._run_fping.await_count == 1
    instance._run_nmap.assert_not_awaited()


async def test_cache_enumeration_uses_the_async_redis_bytes_key_contract():
    from fakeredis.aioredis import FakeRedis as AsyncRedis
    instance, original = await discovery()
    previous = instance.redis
    async with AsyncRedis() as redis:
        instance.redis = redis
        for key, value in previous.values.items():
            await redis.set(key, value, ex=previous.ttls[key])
        await redis.delete(instance._fping_cache_key("net"))
        entries = await instance.cached_observations()
        assert len(entries) == 1
        assert entries[0]["scanned_at"] == original["scanned_at"]
        assert entries[0]["ip"] == original["ip"]
    instance._run_nmap.assert_not_awaited()
