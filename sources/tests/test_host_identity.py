from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from nerdush.agent.delegation import extract_host_candidate
from nerdush.topology.repository import TopologyRepository


def _repository() -> TopologyRepository:
    repository = TopologyRepository.__new__(TopologyRepository)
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


def test_host_identity_resolves_all_verified_node3_identifiers() -> None:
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


def test_host_identity_text_resolution_keeps_one_canonical_target() -> None:
    result = asyncio.run(
        _repository().resolve_host_identity_from_text(
            "Проверь логи на 192.168.75.163; это ceph-node3"
        )
    )

    assert result["status"] == "verified"
    assert result["canonical_name"] == "node3"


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


def test_explicit_ip_or_mac_is_a_valid_runtime_target_selector() -> None:
    assert extract_host_candidate("Проверь Check_MK для 192.168.55.167/22") == (
        "192.168.55.167/22"
    )
    assert extract_host_candidate("Проверь хост с MAC d8:5e:d3:6d:65:65") == (
        "d8:5e:d3:6d:65:65"
    )
