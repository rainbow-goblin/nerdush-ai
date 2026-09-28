from __future__ import annotations

import asyncio
import json

from nerdush.config import TopologySettings
from nerdush.topology.card import build_host_card
from nerdush.topology.graph import build_canonical_graph
from nerdush.topology.identity import host_fingerprint
from nerdush.topology.normalizer import TopologyNormalizer
from nerdush.topology.repository import TopologyRepository


# Set up the test scenario for facts.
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


# Regression case: fingerprint is order independent and prefers default route mac.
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


# Regression case: normalizer promotes fingerprint and deduplicates host aliases.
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


# Regression case: host without physical mac is retained with explicit identity gap.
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


# Regression case: raw nmap address never becomes a canonical host.
def test_raw_nmap_address_never_becomes_a_canonical_host() -> None:
    graph = build_canonical_graph(
        checkmk={"hosts": []},
        nmap={
            "networks": [
                {
                    "network_id": "NET52",
                    "hosts": [
                        {
                            "ip": "192.168.55.230",
                            "hostnames": ["stale.example.internal"],
                            "ports": [
                                {"state": "open", "protocol": "tcp", "port": 22}
                            ],
                        }
                    ],
                }
            ]
        },
    )

    assert not [node for node in graph["nodes"] if node["type"] == "host"]
    assert not [node for node in graph["nodes"] if node["type"] == "service"]
    assert graph["normalization"]["unresolved_observations"]["nmap"] == 1


# Regression case: inventory host is declared even when not active in checkmk.
def test_inventory_host_is_declared_even_when_not_active_in_checkmk() -> None:
    graph = build_canonical_graph(
        checkmk={"hosts": []},
        inventory_hosts={"node2": {"ansible_host": "192.168.22.162"}},
    )

    host = next(node for node in graph["nodes"] if node["type"] == "host")
    assert host["name"] == "node2"
    assert host["attributes"]["identity"]["status"] == "declared"
    assert host["attributes"]["monitoring"]["status"] == "unknown"
    assert host["attributes"]["unaccounted"] is False


# Regression case: completed livestatus marks absent declared host inactive.
def test_completed_livestatus_marks_absent_declared_host_inactive() -> None:
    graph = build_canonical_graph(
        checkmk={"hosts": []},
        inventory_hosts={"node2": {"ansible_host": "192.168.22.162"}},
        source_status={"checkmk": {"state": "completed"}},
    )

    host = next(node for node in graph["nodes"] if node["type"] == "host")
    assert host["attributes"]["monitoring"] == {
        "status": "inactive",
        "configuration_status": "unknown",
    }


# Regression case: disabled checkmk host is declared without promoting stale ip aliases.
def test_disabled_checkmk_host_is_declared_without_promoting_stale_ip_aliases() -> None:
    graph = build_canonical_graph(
        checkmk={"hosts": []},
        checkmk_config={
            "hosts": [
                {
                    "name": "node2",
                    "status": "disabled",
                    "addresses": ["192.168.21.203", "0.11.11.162"],
                    "aliases": ["192.168.53.208", "old-node2.example"],
                }
            ]
        },
    )

    host = next(node for node in graph["nodes"] if node["type"] == "host")
    assert host["attributes"]["monitoring"]["status"] == "disabled"
    assert host["attributes"]["identity"]["status"] == "declared"
    assert "192.168.21.203" not in host["aliases"]
    assert "192.168.53.208" not in host["aliases"]
    assert host["attributes"]["monitoring"]["configured_addresses"] == [
        "192.168.21.203",
        "0.11.11.162",
    ]


# Regression case: configured networks are topology assets with host membership.
def test_configured_networks_are_topology_assets_with_host_membership() -> None:
    facts = _facts("node2", mac="d8:5e:d3:6d:64:8b")
    facts["ansible_default_ipv4"] = {
        "interface": "eno1",
        "address": "192.168.75.162",
    }
    facts["ansible_eno1"]["addresses"] = [
        {"address": "192.168.75.162/22"},
        {"address": "192.168.73.202/22"},
    ]
    graph = build_canonical_graph(
        checkmk={"hosts": []},
        configured_networks=[
            {
                "id": "NET72",
                "name": "NET72",
                "cidr": "192.168.72.0/22",
                "role_hint": None,
                "dns_servers": ["192.168.75.230"],
            }
        ],
        inventory_hosts={"node2": {"ansible_host": "192.168.22.162"}},
        ansible_facts={"node2": facts},
    )

    network = next(node for node in graph["nodes"] if node["type"] == "network")
    host = next(node for node in graph["nodes"] if node["type"] == "host")
    assert network["id"] == "network:NET72"
    assert network["attributes"]["cidr"] == "192.168.72.0/22"
    assert network["attributes"]["dns_servers"] == ["192.168.75.230"]
    membership = next(
        edge for edge in graph["edges"] if edge["relation"] == "member_of_network"
    )
    assert membership["from"] == host["id"]
    assert membership["to"] == network["id"]
    assert membership["attributes"]["identity_status"] == "verified"
    assert membership["attributes"]["verified_addresses"] == [
        "192.168.73.202",
        "192.168.75.162",
    ]
    assert not [
        node
        for node in graph["nodes"]
        if node["type"] == "host" and node["name"] == "192.168.75.230"
    ]


# Regression case: configured dns server links only to one known host.
def test_configured_dns_server_links_only_to_one_known_host() -> None:
    graph = build_canonical_graph(
        checkmk={
            "hosts": [
                {"name": "dns72", "address": "192.168.75.230"},
            ]
        },
        configured_networks=[
            {
                "id": "NET72",
                "name": "NET72",
                "cidr": "192.168.72.0/22",
                "dns_servers": ["192.168.75.230"],
            }
        ],
    )

    edge = next(
        item for item in graph["edges"] if item["relation"] == "uses_dns_server"
    )
    assert edge["from"] == "network:NET72"
    assert edge["to"] == "host:dns72"
    assert edge["attributes"]["address"] == "192.168.75.230"


# Regression case: multihomed node2 is one asset across three networks.
def test_multihomed_node2_is_one_asset_across_three_networks() -> None:
    interfaces = {
        "enp216s0f0": {
            "macaddress": "d8:5e:d3:41:87:2c",
            "pciid": "0000:d8:00.0",
            "ipv4": {"address": "192.168.55.162"},
            "ipv4_secondaries": [
                {"address": "192.168.53.202"},
                {"address": "192.168.53.205"},
            ],
        },
        "eno1": {
            "macaddress": "d8:5e:d3:6d:64:8b",
            "pciid": "0000:01:00.0",
            "ipv4": {"address": "192.168.75.162"},
            "ipv4_secondaries": [
                {"address": "192.168.73.202"},
                {"address": "192.168.73.205"},
            ],
        },
        "eno2": {
            "macaddress": "d8:5e:d3:6d:64:8c",
            "pciid": "0000:01:00.1",
            "ipv4": {"address": "192.168.22.162"},
            "ipv4_secondaries": [
                {"address": "192.168.21.202"},
                {"address": "192.168.21.205"},
            ],
        },
    }
    facts = {
        "ansible_hostname": "node2",
        "ansible_fqdn": "node2.evogrid.internal",
        "ansible_product_uuid": "db938000-fd74-11e7-8000-d85ed36d648b",
        "ansible_product_serial": "GLN7N0812A0001",
        "ansible_board_serial": "LI7N0800013",
        "ansible_chassis_serial": "01234567890123456789AB",
        "ansible_default_ipv4": {
            "interface": "eno1",
            "address": "192.168.75.162",
        },
        "ansible_interfaces": list(interfaces),
        **{f"ansible_{name}": value for name, value in interfaces.items()},
    }
    addresses = [
        "192.168.55.162",
        "192.168.53.202",
        "192.168.53.205",
        "192.168.75.162",
        "192.168.73.202",
        "192.168.73.205",
        "192.168.22.162",
        "192.168.21.202",
        "192.168.21.205",
    ]
    graph = build_canonical_graph(
        checkmk={"hosts": []},
        configured_networks=[
            {"id": "NET52", "name": "NET52", "cidr": "192.168.52.0/22"},
            {"id": "NET22", "name": "NET22", "cidr": "192.168.20.0/22"},
            {"id": "NET72", "name": "NET72", "cidr": "192.168.72.0/22"},
        ],
        inventory_hosts={"node2": {"ansible_host": "192.168.22.162"}},
        ansible_facts={"node2": facts},
        nmap={
            "networks": [
                {
                    "network_id": "all",
                    "hosts": [
                        {
                            "ip": address,
                            "hostnames": (
                                ["ceph-node2.evogene.secure"]
                                if address == "192.168.22.162"
                                else []
                            ),
                            "ports": [],
                        }
                        for address in addresses
                    ],
                }
            ]
        },
    )

    hosts = [node for node in graph["nodes"] if node["type"] == "host"]
    assert len(hosts) == 1
    host = hosts[0]
    assert host["id"].startswith("asset:sha256:")
    assert host["attributes"]["identity"]["status"] == "verified"
    assert set(host["attributes"]["addresses"]) == set(addresses)
    assert "ceph-node2.evogene.secure" in host["aliases"]
    memberships = {
        edge["to"]
        for edge in graph["edges"]
        if edge["relation"] == "member_of_network"
    }
    assert memberships == {"network:NET22", "network:NET52", "network:NET72"}
    assert graph["normalization"]["unresolved_observations"]["nmap"] == 0


# Regression case: pfsense evidence overrides generic freebsd family.
def test_pfsense_evidence_overrides_generic_freebsd_family() -> None:
    node = {
        "id": "host:pf01",
        "type": "host",
        "name": "pf01",
        "attributes": {
            "facts": {"system": "FreeBSD"},
            "pfsense": {"version": "2.7"},
        },
        "sources": ["checkmk_livestatus", "pfsense_config"],
    }

    card = build_host_card(node)

    assert card["platform_family"] == "pfsense"
    assert card["volatile"]["pfsense_config_interfaces"]["state"] == "fetch"
    assert card["volatile"]["pfsense_config_interfaces"]["candidates"][0][
        "tool"
    ] == "get_pfsense_config"


class _Redis:
    # Initialize _Redis from the supplied settings and collaborators.
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.get_calls = 0

    # Set the requested value.
    async def set(self, key, value, **_kwargs):
        self.values[str(key)] = str(value)
        return True

    # Retrieve the requested value.
    async def get(self, key):
        self.get_calls += 1
        return self.values.get(str(key))


# Regression case: normalizer rebuilds graph only from persisted observations.
def test_normalizer_rebuilds_graph_only_from_persisted_observations() -> None:
    # Set up the test scenario for scenario.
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


# Regression case: repository snapshot refresh is atomic and returns copies.
def test_repository_snapshot_refresh_is_atomic_and_returns_copies() -> None:
    # Set up the test scenario for scenario.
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
