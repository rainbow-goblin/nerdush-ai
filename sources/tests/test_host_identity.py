from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from nerdush.agent.delegation import extract_host_candidate
from nerdush.topology.graph import build_canonical_graph
from nerdush.topology.repository import TopologyRepository


# Set up the test scenario for repository.
def _repository() -> TopologyRepository:
    repository = TopologyRepository.__new__(TopologyRepository)
    repository.current_generation = AsyncMock(return_value="test-generation")
    repository._host_identity_snapshot = None
    repository._host_identity_snapshot_lock = asyncio.Lock()
    repository.get_graph = AsyncMock(
        return_value={
            "nodes": [
                {
                    "id": "host:node3",
                    "type": "host",
                    "name": "node3",
                    "aliases": [
                        "ceph-node3",
                        "node3.evogrid.internal",
                        "node3.ocp4.internal",
                        "192.168.22.163",
                    ],
                    "attributes": {"address": "192.168.22.163"},
                    "sources": ["checkmk_livestatus", "ansible_facts"],
                },
                {
                    "id": "interface:node3:bond0",
                    "type": "interface",
                    "name": "bond0",
                    "attributes": {
                        "mac": "D8-5E-D3-6D-65-65",
                        "ipv4": "192.168.55.167",
                        "addresses": [
                            {"address": "192.168.55.183/22"},
                            {"address": "192.168.75.163/22"},
                            {"address": "127.0.0.1/8"},
                        ],
                    },
                },
            ],
            "edges": [
                {
                    "id": "edge:bond0",
                    "relation": "part_of",
                    "from": "interface:node3:bond0",
                    "to": "host:node3",
                }
            ],
        }
    )
    repository._hardware_document = AsyncMock(
        return_value={"collector_host": "ceph-node3", "host": {"name": "node3"}}
    )
    return repository


# Regression case: host identity resolves all verified node3 identifiers.
def test_host_identity_resolves_all_verified_node3_identifiers() -> None:
    # Set up the test scenario for scenario.
    async def scenario() -> list[dict]:
        repository = _repository()
        return [
            await repository.resolve_host_identity(value)
            for value in (
                "node3",
                "ceph-node3",
                "node3.evogrid.internal.",
                "192.168.55.167/22",
                "192.168.75.163",
                "d8:5e:d3:6d:65:65",
            )
        ]

    results = asyncio.run(scenario())
    assert {item["canonical_name"] for item in results} == {"node3"}
    assert {item["locators"]["checkmk_host"] for item in results} == {"node3"}
    assert {item["locators"]["inventory_host"] for item in results} == {
        "ceph-node3"
    }
    assert "127.0.0.1" not in results[0]["identity"]["ipv4"]


# Regression case: host identity uses explicit git inventory name without hardware.
def test_host_identity_uses_explicit_git_inventory_name_without_hardware() -> None:
    repository = _repository()
    graph = asyncio.run(repository.get_graph())
    graph["nodes"][0]["attributes"]["ansible_inventory_name"] = "ceph-node3"
    graph["nodes"][0]["sources"].append("ansible_inventory")
    repository.get_graph = AsyncMock(return_value=graph)
    repository._hardware_document = AsyncMock(return_value=None)

    result = asyncio.run(repository.resolve_host_identity("node3"))

    assert result["status"] == "verified"
    assert result["locators"]["inventory_host"] == "ceph-node3"


# Regression case: host identity supports legacy inventory generation without hardware.
def test_host_identity_supports_legacy_inventory_generation_without_hardware() -> None:
    repository = _repository()
    graph = asyncio.run(repository.get_graph())
    graph["nodes"][0]["sources"].append("ansible_inventory")
    repository.get_graph = AsyncMock(return_value=graph)
    repository._hardware_document = AsyncMock(return_value=None)

    result = asyncio.run(repository.resolve_host_identity("node3"))

    assert result["status"] == "verified"
    assert result["locators"]["inventory_host"] == "node3"


# Regression case: nlp asset guard accepts only one exact authoritative host.
def test_nlp_asset_guard_accepts_only_one_exact_authoritative_host() -> None:
    # Set up the test scenario for scenario.
    async def scenario() -> list[bool]:
        repository = _repository()
        return [
            await repository.is_known_host_reference(value)
            for value in (
                "node3",
                "node3.ocp4.internal",
                "192.168.75.163",
                "d8:5e:d3:6d:65:65",
                "состояние",
                "Кто",
            )
        ]

    assert asyncio.run(scenario()) == [True, True, True, True, False, False]


# Regression case: host reference scan preserves source spans and fqdn.
def test_host_reference_scan_preserves_source_spans_and_fqdn() -> None:
    repository = _repository()

    result = asyncio.run(
        repository.find_host_references(
            "Сравни node3.ocp4.internal. и 192.168.75.163"
        )
    )

    assert result["status"] == "matched"
    assert [item["text"] for item in result["references"]] == [
        "node3.ocp4.internal",
        "192.168.75.163",
    ]
    assert {item["canonical_names"][0] for item in result["references"]} == {
        "node3"
    }
    assert all(item["status"] == "unique" for item in result["references"])


# Regression case: host reference index is built once per generation.
def test_host_reference_index_is_built_once_per_generation() -> None:
    # Set up the test scenario for scenario.
    async def scenario() -> tuple[bool, bool, int]:
        repository = _repository()
        first = await repository.is_known_host_reference("node3")
        second = await repository.is_known_host_reference("192.168.75.163")
        return first, second, repository.get_graph.await_count

    assert asyncio.run(scenario()) == (True, True, 1)


# Regression case: host reference index is rebuilt when generation changes.
def test_host_reference_index_is_rebuilt_when_generation_changes() -> None:
    # Set up the test scenario for scenario.
    async def scenario() -> tuple[bool, bool, int]:
        repository = _repository()
        repository.current_generation = AsyncMock(side_effect=["g1", "g2"])
        graph = await repository.get_graph()
        graph_v2 = {
            "nodes": [dict(node) for node in graph["nodes"]],
            "edges": [dict(edge) for edge in graph["edges"]],
        }
        graph_v2["nodes"][0] = {
            **graph_v2["nodes"][0],
            "name": "node4",
            "aliases": ["node4"],
        }
        repository.get_graph = AsyncMock(side_effect=[graph, graph_v2])

        first = await repository.is_known_host_reference("node3")
        second = await repository.is_known_host_reference("node4")
        return first, second, repository.get_graph.await_count

    assert asyncio.run(scenario()) == (True, True, 2)


# Regression case: host identity text resolution keeps one canonical target.
def test_host_identity_text_resolution_keeps_one_canonical_target() -> None:
    result = asyncio.run(
        _repository().resolve_host_identity_from_text(
            "Проверь логи на 192.168.75.163; это ceph-node3"
        )
    )

    assert result["status"] == "verified"
    assert result["canonical_name"] == "node3"


# Add unaccounted nmap observation.
def _add_unaccounted_nmap_observation(repository: TopologyRepository) -> None:
    graph = asyncio.run(repository.get_graph())
    graph["nodes"].append(
        {
            "id": "host:unaccounted:192.168.75.163",
            "type": "host",
            "name": "192.168.75.163",
            "aliases": ["192.168.75.163", "node3.ocp4.internal"],
            "attributes": {
                "address": "192.168.75.163",
                "unaccounted": True,
            },
            "sources": ["nmap"],
        }
    )
    repository.get_graph = AsyncMock(return_value=graph)


# Regression case: unaccounted nmap observation does not compete with canonical host.
def test_unaccounted_nmap_observation_does_not_compete_with_canonical_host() -> None:
    repository = _repository()
    _add_unaccounted_nmap_observation(repository)

    result = asyncio.run(repository.resolve_host_identity("192.168.75.163"))

    assert result["status"] == "verified"
    assert result["canonical_name"] == "node3"
    assert "ipv4" in result["matched"]["kinds"]


# Regression case: nmap dns alias is joined to its canonical host by shared ip.
def test_nmap_dns_alias_is_joined_to_its_canonical_host_by_shared_ip() -> None:
    repository = _repository()
    _add_unaccounted_nmap_observation(repository)

    result = asyncio.run(repository.resolve_host_identity("node3.ocp4.internal"))

    assert result["status"] == "verified"
    assert result["canonical_name"] == "node3"
    assert "linked_ipv4" in result["matched"]["kinds"]


# Regression case: dns alias is accepted only when its address matches known host.
def test_dns_alias_is_accepted_only_when_its_address_matches_known_host() -> None:
    repository = _repository()
    repository._resolve_dns_ipv4 = AsyncMock(return_value={"192.168.75.163"})

    result = asyncio.run(repository.resolve_host_identity("node3.ocp4.internal"))

    assert result["status"] == "verified"
    assert result["canonical_name"] == "node3"
    assert "dns_ipv4" in result["matched"]["kinds"]


# Regression case: graph reconciles secondary nmap ip after ansible facts.
def test_graph_reconciles_secondary_nmap_ip_after_ansible_facts() -> None:
    graph = build_canonical_graph(
        checkmk={"hosts": [{"name": "node3", "address": "192.168.22.163"}]},
        nmap={
            "networks": [
                {
                    "network_id": "ocp4",
                    "hosts": [
                        {
                            "ip": "192.168.75.163",
                            "hostnames": ["node3.ocp4.internal"],
                            "ports": [{"state": "open", "protocol": "tcp", "port": 22}],
                        }
                    ],
                }
            ]
        },
        ansible_facts={
            "node3": {
                "ansible_default_ipv4": {"address": "192.168.22.163"},
                "ansible_interfaces": ["bond0"],
                "ansible_bond0": {
                    "ipv4": {"address": "192.168.75.163"},
                    "addresses": [{"address": "192.168.75.163/22"}],
                },
            }
        },
    )

    hosts = [node for node in graph["nodes"] if node["type"] == "host"]
    assert [node["name"] for node in hosts] == ["node3"]
    assert "node3.ocp4.internal" in hosts[0]["aliases"]
    assert graph["summary"]["unaccounted_hosts"] == 0
    assert any(
        edge["relation"] == "runs_on" and edge["to"] == "host:node3"
        for edge in graph["edges"]
    )


# Regression case: host identity fails closed on conflicting matches.
def test_host_identity_fails_closed_on_conflicting_matches() -> None:
    repository = _repository()
    graph = asyncio.run(repository.get_graph())
    graph["nodes"].append(
        {
            "id": "host:node4",
            "type": "host",
            "name": "node4",
            "aliases": ["shared.internal"],
            "attributes": {},
            "sources": ["checkmk_livestatus"],
        }
    )
    graph["nodes"][0]["aliases"].append("shared.internal")
    repository.get_graph = AsyncMock(return_value=graph)

    result = asyncio.run(repository.resolve_host_identity("shared.internal"))

    assert result == {
        "status": "ambiguous",
        "error": "host_identity_ambiguous",
        "query": "shared.internal",
        "candidates": ["node3", "node4"],
    }
    assert asyncio.run(repository.is_known_host_reference("shared.internal")) is False


# Regression case: explicit ip or mac is a valid runtime target selector.
def test_explicit_ip_or_mac_is_a_valid_runtime_target_selector() -> None:
    assert extract_host_candidate("Проверь Check_MK для 192.168.55.167/22") == (
        "192.168.55.167/22"
    )
    assert extract_host_candidate("Проверь хост с MAC d8:5e:d3:6d:65:65") == (
        "d8:5e:d3:6d:65:65"
    )
