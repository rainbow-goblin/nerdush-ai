"""register_infrastructure_query_tools no longer needs the whole tool
factory built just to exercise it. tests/test_agent_tools.py already covers
the evidence/fleet_evidence projection paths end to end through the full
container; these tests cover the simpler dispatch operations directly.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.infrastructure_query_tool import register_infrastructure_query_tools
from nerdush.config import ToolLoggingSettings


# Set up the test scenario for tools.
def _tools(*, topology=None, **internal_tools):
    topology = topology or SimpleNamespace(
        group_hosts_by_monitoring_selector=AsyncMock(return_value={"ok": True})
    )
    tools = register_infrastructure_query_tools(
        topology,
        internal_tools,
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="compact",
    )
    return {tool.name: tool for tool in tools}, topology


# Invoke the requested value.
def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


# Regression case: registers the one tool.
def test_registers_the_one_tool() -> None:
    tools, _ = _tools()
    assert set(tools) == {"query_infrastructure"}


# Regression case: search requires a query.
def test_search_requires_a_query() -> None:
    tools, _ = _tools()
    result = _invoke(tools["query_infrastructure"], operation="search")
    assert result == {"error": "search_query_required"}


# Regression case: search dispatches to search infrastructure inventory.
def test_search_dispatches_to_search_infrastructure_inventory() -> None:
    search = AsyncMock()
    search.ainvoke = AsyncMock(return_value='{"ok": true}')
    tools, _ = _tools(search_infrastructure_inventory=search)

    result = _invoke(
        tools["query_infrastructure"], operation="search", query="00:11:22", source="inventory"
    )

    assert result["source_tool"] == "search_infrastructure_inventory"
    search.ainvoke.assert_awaited_once_with(
        {
            "query": "00:11:22",
            "host": "",
            "include_hardware": True,
            "include_topology": True,
            "limit": 500,
        }
    )


# Regression case: search discovers monitoring services and retained assets.
def test_search_discovers_monitoring_services_and_retained_assets() -> None:
    monitoring = AsyncMock()
    monitoring.ainvoke = AsyncMock(return_value='{"services": [{"host_name": "pf01", "description": "HAProxy"}]}')
    inventory = AsyncMock()
    inventory.ainvoke = AsyncMock(return_value='{"results": [{"provider_hosts": ["pf01"]}]}')
    tools, _ = _tools(
        find_monitored_objects=monitoring,
        search_infrastructure_inventory=inventory,
    )

    result = _invoke(tools["query_infrastructure"], operation="search", query="HAProxy")

    monitoring.ainvoke.assert_awaited_once_with({"query": "HAProxy", "limit": 50})
    inventory.ainvoke.assert_awaited_once()
    assert result["sources"]["find_monitored_objects"]["result"]["services"][0]["host_name"] == "pf01"
    assert result["sources"]["search_infrastructure_inventory"]["result"]["results"][0]["provider_hosts"] == ["pf01"]
    assert result["coverage"]["failed"] == []


# Regression case: fields requires field paths.
def test_fields_requires_field_paths() -> None:
    tools, _ = _tools()
    result = _invoke(tools["query_infrastructure"], operation="fields")
    assert result == {"error": "field_paths_required"}


# Regression case: fields facade returns selected facts without internal envelope.
def test_fields_facade_returns_selected_facts_without_internal_envelope() -> None:
    collector = AsyncMock()
    collector.ainvoke = AsyncMock(return_value=json.dumps({
        "results": [{"host": {"name": "dev-vm", "aliases": ["private-alias"]},
                     "observed_at": "2026-09-27T00:00:00Z",
                     "values": {"ansible_mounts.0.size_total": 48_000,
                                "other.secret": "unrelated"}}],
        "available_hosts": 1,
    }))
    tools, _ = _tools(query_hardware_inventory=collector)
    result = _invoke(
        tools["query_infrastructure"], operation="fields", targets="dev-vm",
        fields="ansible_mounts.*.size_total",
    )
    assert result["schema"] == "nerdush-fact-path-view/v1"
    assert result["results"] == [{
        "host": "dev-vm", "observed_at": "2026-09-27T00:00:00Z",
        "values": {"ansible_mounts.0.size_total": 48_000},
    }]
    assert "private-alias" not in json.dumps(result)
    assert "unrelated" not in json.dumps(result)


# Regression case: list dispatches to get network inventory with view.
def test_list_dispatches_to_get_network_inventory_with_view() -> None:
    inventory = AsyncMock()
    inventory.ainvoke = AsyncMock(return_value='{"ok": true}')
    tools, _ = _tools(get_network_inventory=inventory)

    _invoke(
        tools["query_infrastructure"],
        operation="list",
        targets="node1",
        view="details",
    )

    inventory.ainvoke.assert_awaited_once_with(
        {
            "hosts": "node1",
            "view": "details",
            "include_dependencies": False,
            "limit": 500,
            "offset": 0,
        }
    )


# Regression case: list projects selected fields over a topology cohort.
def test_list_projects_selected_fields_over_a_topology_cohort() -> None:
    inventory = AsyncMock()
    inventory.ainvoke = AsyncMock(return_value='{"hosts": [], "coverage": {"complete": true}}')
    tools, _ = _tools(get_network_inventory=inventory)

    _invoke(
        tools["query_infrastructure"],
        operation="list",
        fields="model,memory_mb",
        selector="network:NET52;platform:linux",
    )

    inventory.ainvoke.assert_awaited_once_with(
        {
            "hosts": "",
            "view": "summary",
            "include_dependencies": False,
            "fields": "model,memory_mb",
            "selector": "network:NET52;platform:linux",
            "limit": 500,
            "offset": 0,
        }
    )


# Regression case: changes dispatches to get topology changes.
def test_changes_dispatches_to_get_topology_changes() -> None:
    changes = AsyncMock()
    changes.ainvoke = AsyncMock(return_value='{"ok": true}')
    tools, _ = _tools(get_topology_changes=changes)

    result = _invoke(tools["query_infrastructure"], operation="changes")

    assert result["source_tool"] == "get_topology_changes"
    changes.ainvoke.assert_awaited_once_with({})


# Regression case: group dispatches directly to topology not internal tools.
def test_group_dispatches_directly_to_topology_not_internal_tools() -> None:
    tools, topology = _tools()

    result = _invoke(tools["query_infrastructure"], operation="group", query="linux")

    assert result == {"ok": True}
    topology.group_hosts_by_monitoring_selector.assert_awaited_once_with("linux")


# Regression case: targets list is joined into comma separated text.
def test_targets_list_is_joined_into_comma_separated_text() -> None:
    search = AsyncMock()
    search.ainvoke = AsyncMock(return_value="[]")
    tools, _ = _tools(search_infrastructure_inventory=search)

    _invoke(
        tools["query_infrastructure"],
        operation="search",
        query="disk",
        source="inventory",
        targets=["node2", "node3", ""],
    )

    call_args = search.ainvoke.await_args.args[0]
    assert call_args["host"] == "node2,node3"
