"""register_topology_tools no longer needs the whole tool factory built just
to exercise it. These tests cover its internal tools directly against a
fake topology_repository, including the asset-not-found short-circuit shared
by get_topology_subgraph/get_topology_blast_radius and the placeholder
behavior of get_host_details.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.topology_tools import register_topology_tools
from nerdush.config import ToolLoggingSettings


def _repository(**overrides):
    base = {
        "resolve_host_identity": AsyncMock(return_value={"ok": True}),
        "resolve_host_identity_from_text": AsyncMock(return_value={"ok": True}),
        "resolve_asset_compact": AsyncMock(return_value={"ok": True}),
        "search_compact": AsyncMock(return_value=[]),
        "resolve_asset": AsyncMock(return_value={"id": "host:node2"}),
        "get_subgraph_compact": AsyncMock(return_value={"ok": True}),
        "get_blast_radius_compact": AsyncMock(return_value={"ok": True}),
        "get_unaccounted_compact": AsyncMock(return_value=[]),
        "list_hardware_inventory": AsyncMock(return_value=[]),
        "get_hardware_inventory": AsyncMock(return_value={"ok": True}),
        "query_hardware_inventory": AsyncMock(return_value={"ok": True}),
        "search_infrastructure_inventory": AsyncMock(return_value={"ok": True}),
        "get_network_inventory": AsyncMock(return_value={"ok": True}),
        "network_identity_catalog": AsyncMock(return_value=[{"id": "NET52", "cidr": "192.168.52.0/22"}]),
        "diff_previous_compact": AsyncMock(return_value={"ok": True}),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _tools(repository=None):
    repository = repository or _repository()
    tools = register_topology_tools(
        repository,
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="compact",
    )
    return {tool.name: tool for tool in tools}, repository


def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


def test_registers_all_topology_tools() -> None:
    tools, _ = _tools()
    assert set(tools) == {
        "resolve_host_identity",
        "get_topology_asset",
        "search_topology_assets",
        "get_topology_subgraph",
        "get_topology_blast_radius",
        "get_unaccounted_hosts",
        "get_topology_changes",
        "get_host_details",
        "list_hardware_inventory",
        "get_hardware_inventory",
        "query_hardware_inventory",
        "search_infrastructure_inventory",
        "get_network_inventory",
        "list_configured_networks",
    }


def test_network_catalog_returns_only_configured_networks() -> None:
    tools, repository = _tools()
    result = _invoke(tools["list_configured_networks"])
    assert result == [{"id": "NET52", "cidr": "192.168.52.0/22"}]
    repository.network_identity_catalog.assert_awaited_once_with(limit=500)


def test_resolve_host_identity_picks_the_from_text_variant() -> None:
    tools, repository = _tools()
    _invoke(tools["resolve_host_identity"], query="node2 has an issue", from_text=True)
    repository.resolve_host_identity_from_text.assert_awaited_once_with(
        "node2 has an issue"
    )
    repository.resolve_host_identity.assert_not_awaited()


def test_resolve_host_identity_default_is_the_exact_variant() -> None:
    tools, repository = _tools()
    _invoke(tools["resolve_host_identity"], query="node2")
    repository.resolve_host_identity.assert_awaited_once_with("node2")


def test_topology_subgraph_reports_when_the_asset_is_not_found() -> None:
    repository = _repository(resolve_asset=AsyncMock(return_value=None))
    tools, _ = _tools(repository)
    result = _invoke(tools["get_topology_subgraph"], asset="ghost")
    assert result == {"error": "asset_not_found_or_ambiguous", "query": "ghost"}
    repository.get_subgraph_compact.assert_not_awaited()


def test_topology_subgraph_splits_relations_into_an_allow_list() -> None:
    tools, repository = _tools()
    _invoke(tools["get_topology_subgraph"], asset="node2", relations="lldp, causal")
    repository.get_subgraph_compact.assert_awaited_once_with(
        "host:node2", depth=1, relations=["lldp", "causal"]
    )


def test_blast_radius_bounds_depth_to_three() -> None:
    tools, repository = _tools()
    _invoke(tools["get_topology_blast_radius"], asset="node2", depth=50)
    repository.get_blast_radius_compact.assert_awaited_once_with(
        "host:node2", depth=3
    )


def test_host_details_is_a_not_implemented_placeholder_for_a_known_host() -> None:
    repository = _repository(
        resolve_asset_compact=AsyncMock(
            return_value={
                "type": "host",
                "name": "node2",
                "platform": {"family": "windows"},
            }
        )
    )
    tools, _ = _tools(repository)
    result = _invoke(tools["get_host_details"], host="node2", section="processes")
    assert result["status"] == "not_implemented"
    assert result["platform_family"] == "windows"


def test_host_details_reports_not_found_for_a_non_host_asset() -> None:
    repository = _repository(
        resolve_asset_compact=AsyncMock(return_value={"type": "service"})
    )
    tools, _ = _tools(repository)
    result = _invoke(tools["get_host_details"], host="node2", section="system")
    assert result == {"status": "not_found", "host": "node2", "section": "system"}


def test_query_hardware_inventory_bounds_offset_and_limit() -> None:
    tools, repository = _tools()
    _invoke(
        tools["query_hardware_inventory"],
        paths="ansible_product_*",
        offset=-5,
        limit=99999,
    )
    repository.query_hardware_inventory.assert_awaited_once_with(
        paths="ansible_product_*", hosts="", offset=0, limit=500
    )


def test_get_topology_changes_uses_first_page_by_default() -> None:
    tools, repository = _tools()
    result = _invoke(tools["get_topology_changes"])
    assert result["ok"] is True
    repository.diff_previous_compact.assert_awaited_once_with(offset=0, limit=100)
