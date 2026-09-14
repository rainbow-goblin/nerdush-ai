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


def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


def test_registers_the_one_tool() -> None:
    tools, _ = _tools()
    assert set(tools) == {"query_infrastructure"}


def test_search_requires_a_query() -> None:
    tools, _ = _tools()
    result = _invoke(tools["query_infrastructure"], operation="search")
    assert result == {"error": "search_query_required"}


def test_search_dispatches_to_search_infrastructure_inventory() -> None:
    search = AsyncMock()
    search.ainvoke = AsyncMock(return_value='{"ok": true}')
    tools, _ = _tools(search_infrastructure_inventory=search)

    result = _invoke(
        tools["query_infrastructure"], operation="search", query="00:11:22"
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


def test_fields_requires_field_paths() -> None:
    tools, _ = _tools()
    result = _invoke(tools["query_infrastructure"], operation="fields")
    assert result == {"error": "field_paths_required"}


def test_list_dispatches_to_get_network_inventory_with_view() -> None:
    inventory = AsyncMock()
    inventory.ainvoke = AsyncMock(return_value='{"ok": true}')
    tools, _ = _tools(get_network_inventory=inventory)

    _invoke(tools["query_infrastructure"], operation="list", view="details")

    inventory.ainvoke.assert_awaited_once_with(
        {
            "hosts": "",
            "view": "details",
            "include_dependencies": False,
            "limit": 500,
            "offset": 0,
        }
    )


def test_changes_dispatches_to_get_topology_changes() -> None:
    changes = AsyncMock()
    changes.ainvoke = AsyncMock(return_value='{"ok": true}')
    tools, _ = _tools(get_topology_changes=changes)

    result = _invoke(tools["query_infrastructure"], operation="changes")

    assert result["source_tool"] == "get_topology_changes"
    changes.ainvoke.assert_awaited_once_with({})


def test_group_dispatches_directly_to_topology_not_internal_tools() -> None:
    tools, topology = _tools()

    result = _invoke(tools["query_infrastructure"], operation="group", query="linux")

    assert result == {"ok": True}
    topology.group_hosts_by_monitoring_selector.assert_awaited_once_with("linux")


def test_targets_list_is_joined_into_comma_separated_text() -> None:
    search = AsyncMock()
    search.ainvoke = AsyncMock(return_value="[]")
    tools, _ = _tools(search_infrastructure_inventory=search)

    _invoke(
        tools["query_infrastructure"],
        operation="search",
        query="disk",
        targets=["node2", "node3", ""],
    )

    call_args = search.ainvoke.await_args.args[0]
    assert call_args["host"] == "node2,node3"
