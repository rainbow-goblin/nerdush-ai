from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.checkmk_tools import register_checkmk_tools
from nerdush.agent.context_broker import (
    CollectorRegistry,
    InformationRequest,
    RequestUnderstanding,
)
from nerdush.agent.service import AgentService
from nerdush.agent.understanding_cache import extract_time_window
from nerdush.config import (
    AgentSettings,
    DelegationLevelSettings,
    DelegationSettings,
    ToolCacheSettings,
    ToolLoggingSettings,
    TopologySettings,
)
from nerdush.discovery.inventory import render_inventory
from nerdush.discovery.linux_openssh import resolve_linux_target
from nerdush.models import ResolvedChatCandidate
from nerdush.tool_runtime import remember_entry, tool_request_scope
from nerdush.topology.projection import compact_diff
from nerdush.topology.repository import TopologyRepository


class _Models:
    # Initialize _Models from the supplied settings and collaborators.
    def __init__(self, *, available: bool = True) -> None:
        self.available = available
        self.defaults = SimpleNamespace(
            system_prompt="STATIC", options={}, temperature=None, mode="tool_agent"
        )

    # Resolve chat candidates.
    def resolve_chat_candidates(self, *_args, **_kwargs):
        return [ResolvedChatCandidate("primary", "openai_primary")]

    # Set up the test scenario for available chat profiles.
    def available_chat_profiles(self, names):
        return list(names) if self.available else []

    # Set up the test scenario for connection.
    def connection(self, _name):
        return SimpleNamespace(driver="openai")

    # Set up the test scenario for model.
    def model(self, _name):
        return SimpleNamespace(mode="tool_agent", options={})


# Regression case: topology identity does not require checkmk context.
def test_topology_identity_does_not_require_checkmk_context() -> None:
    payload = {
        "status": "verified",
        "canonical_name": "node2",
        "locators": {
            "checkmk_host": "",
            "inventory_host": "node2",
            "address": "192.168.22.162",
        },
        "identity": {"aliases": ["node2"], "ipv4": ["192.168.22.162"]},
    }

    # Resolve the requested value.
    async def resolve(arguments):
        encoded = json.dumps(payload)
        remember_entry(
            name="resolve_host_identity",
            arguments=arguments,
            payload=encoded,
            payload_chars=len(encoded),
            baseline_chars=len(encoded),
            encoding="json",
            visible_to_model=True,
        )
        return encoded

    identity_tool = SimpleNamespace(
        name="resolve_host_identity", ainvoke=AsyncMock(side_effect=resolve)
    )
    checkmk_tool = SimpleNamespace(name="get_host_context", ainvoke=AsyncMock())
    service = AgentService(
        settings=AgentSettings(),
        models=_Models(),
        sessions=SimpleNamespace(),
        tools=[identity_tool, checkmk_tool],
    )
    state = {
        "user_text": "Show ZFS status on node2",
        "request_understanding": {"seed_entities": ["node2"]},
    }

    with tool_request_scope("request-node2", user_text=state["user_text"]):
        result = asyncio.run(service._resolve_target_node(state))

    assert result["resolved_target"]["status"] == "verified"
    assert result["resolved_target"]["target"] == "node2"
    assert result["resolved_target"]["source"] == "topology"
    checkmk_tool.ainvoke.assert_not_awaited()


# Regression case: delegation preflight stops before evidence collection.
def test_delegation_preflight_stops_before_evidence_collection() -> None:
    settings = AgentSettings(
        delegation=DelegationSettings(
            enabled=True,
            max_level=3,
            levels={
                "E3": DelegationLevelSettings(models=["configured-but-unavailable"])
            },
        )
    )
    evidence_tool = SimpleNamespace(name="get_host_context", ainvoke=AsyncMock())
    service = AgentService(
        settings=settings,
        models=_Models(available=False),
        sessions=SimpleNamespace(),
        tools=[evidence_tool],
    )
    state = {
        "user_text": "Why is node3 unhealthy? E3",
        "resolved_target": {"status": "verified", "target": "node3"},
        "route_decision": {
            "destination": "delegation",
            "policy": {"delegation_level": "E3"},
        },
        "requested_delegation_level": "E3",
    }

    result = asyncio.run(service._collect_evidence_node(state))

    assert result["evidence_bundle"] == {
        "ok": False,
        "error": "no_available_delegation_model",
        "level": "E3",
    }
    evidence_tool.ainvoke.assert_not_awaited()


# Regression case: linux target falls back to verified managed inventory host.
def test_linux_target_falls_back_to_verified_managed_inventory_host(
    tmp_path: Path,
) -> None:
    inventory = tmp_path / "ansible-hosts"
    inventory.write_text(
        "[managed]\nnode3 ansible_host=192.168.22.163\n\n"
        "[production]\nnode3\n\n[all:children]\nmanaged\n",
        encoding="utf-8",
    )
    settings = TopologySettings(ansible_config_path=None)

    target = resolve_linux_target(
        inventory,
        "node3",
        settings=settings,
        aliases=("node3", "192.168.22.163"),
    )

    assert target is not None
    assert target.name == "node3"
    assert target.host == "192.168.22.163"


# Regression case: baseline only linux host is rendered as managed linux.
def test_baseline_only_linux_host_is_rendered_as_managed_linux() -> None:
    graph = {
        "generation": "generation-1",
        "nodes": [
            {
                "id": "host:node2",
                "type": "host",
                "name": "node2",
                "sources": ["ansible_inventory", "service_probes"],
                "attributes": {
                    "ansible_host": "192.168.22.162",
                    "criticality": "unmonitored",
                    "probes": {
                        "checkmk_agent": {
                            "available": True,
                            "agent_os": "Linux",
                        }
                    },
                },
            }
        ],
        "edges": [],
    }

    output = render_inventory(
        graph,
        {"node2": {"ansible_host": "192.168.22.162"}},
        set(),
    )

    assert "[managed]\nnode2 ansible_host=192.168.22.162" in output
    assert "[linux]\nnode2 ansible_host=192.168.22.162" in output
    assert "[unmonitored]\nnode2 ansible_host=192.168.22.162" in output


# Regression case: network subgraph includes incoming membership edges.
def test_network_subgraph_includes_incoming_membership_edges() -> None:
    repository = TopologyRepository.__new__(TopologyRepository)
    repository.settings = SimpleNamespace(
        max_query_depth=3,
        max_query_nodes=100,
        max_query_edges=100,
    )
    repository.get_graph = AsyncMock(
        return_value={
            "generation": "generation-1",
            "nodes": [
                {"id": "host:node2", "type": "host", "name": "node2"},
                {"id": "network:NET72", "type": "network", "name": "NET72"},
            ],
            "edges": [
                {
                    "id": "edge:membership",
                    "relation": "member_of_network",
                    "from": "host:node2",
                    "to": "network:NET72",
                    "directed": True,
                }
            ],
        }
    )

    result = asyncio.run(repository.get_subgraph("network:NET72", depth=1))

    assert {node["id"] for node in result["nodes"]} == {
        "network:NET72",
        "host:node2",
    }
    assert [edge["relation"] for edge in result["edges"]] == [
        "member_of_network"
    ]


# Regression case: service state alias maps to problem service states.
def test_service_state_alias_maps_to_problem_service_states() -> None:
    request = InformationRequest(
        information_kind="service_health",
        parameters={"service_state": "CRIT"},
    )
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="Show critical services",
        information_needed=[request],
    )

    calls = CollectorRegistry().plan(understanding)

    assert [(call.name, call.arguments) for call in calls] == [
        ("get_problem_services", {"states": "CRIT"})
    ]


# Regression case: problem service tool publishes deterministic counts.
def test_problem_service_tool_publishes_deterministic_counts() -> None:
    topology = SimpleNamespace(
        problem_services=AsyncMock(
            return_value=[
                {"host_name": "node1", "state_name": "CRIT"},
                {"host_name": "node1", "state_name": "CRIT"},
                {"host_name": "node2", "state_name": "WARN"},
            ]
        )
    )
    tools = {
        tool.name: tool
        for tool in register_checkmk_tools(
            topology,
            SimpleNamespace(),
            tool_logging=ToolLoggingSettings(enabled=False),
            tool_result_encoding="compact",
            tool_cache=ToolCacheSettings(enabled=False),
        )
    }

    payload = json.loads(
        asyncio.run(tools["get_problem_services"].ainvoke({"limit": 100}))
    )

    assert payload["service_count"] == 3
    assert payload["host_count"] == 2
    assert payload["by_state"] == {"CRIT": 2, "WARN": 1}
    assert len(payload["services"]) == 3


# Regression case: today time window is canonical and not duplicated.
def test_today_time_window_is_canonical_and_not_duplicated() -> None:
    assert extract_time_window("Show syslog from today") == "today"
    assert extract_time_window("Покажи syslog за сегодня") == "today"


# Regression case: topology diff is counted and paginated.
def test_topology_diff_is_counted_and_paginated() -> None:
    value = {
        "available": True,
        "nodes_added": [
            {"id": f"host:{index}", "type": "host", "name": f"host{index}"}
            for index in range(3)
        ],
        "nodes_removed": [],
        "edges_added": [{"id": f"edge:{index}"} for index in range(4)],
        "edges_removed": [],
    }

    result = compact_diff(value, offset=0, limit=2)

    assert result["counts"] == {
        "nodes_added": 3,
        "nodes_removed": 0,
        "edges_added": 4,
        "edges_removed": 0,
    }
    assert len(result["nodes_added"]) == 2
    assert len(result["edges_added"]) == 2
    assert result["pagination"]["next_offset"] == 2
