"""register_linux_tools no longer needs the whole tool factory built just to
exercise it. tests/test_agent_tools.py already covers several of these
tools end to end through the full factory; these tests cover
_linux_query's identity-resolution behavior directly, since that is the one
piece of real logic (beyond a thin wrapper) this cluster owns.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.linux_tools import register_linux_tools
from nerdush.config import ToolCacheSettings, ToolLoggingSettings


# Set up the test scenario for tools.
def _tools(*, topology_repository=None):
    linux_proc = SimpleNamespace(query=AsyncMock(return_value={"ok": True}))
    tools = register_linux_tools(
        linux_proc,
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="compact",
        tool_cache=ToolCacheSettings(),
        topology_repository=topology_repository,
    )
    return {tool.name: tool for tool in tools}, linux_proc


# Invoke the requested value.
def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


# Regression case: registers all seven tools.
def test_registers_all_seven_tools() -> None:
    tools, _ = _tools()
    assert set(tools) == {
        "get_linux_system",
        "get_linux_hardware",
        "get_linux_interfaces",
        "get_linux_storage",
        "get_linux_zfs",
        "get_linux_diagnostics",
        "search_linux_log_anomalies",
    }


# Regression case: without topology repository queries the host as given.
def test_without_topology_repository_queries_the_host_as_given() -> None:
    # No identity service at all: the raw host string is used directly as
    # both the canonical name and the SSH execution target.
    tools, linux_proc = _tools(topology_repository=None)
    result = _invoke(tools["get_linux_system"], host="node2")
    assert result["ok"] is True
    linux_proc.query.assert_awaited_once_with(
        "node2", "system", force_refresh=False
    )


# Regression case: verified host resolves to its inventory locator.
def test_verified_host_resolves_to_its_inventory_locator() -> None:
    topology_repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "canonical_name": "node2",
                "locators": {"inventory_host": "node2.ssh", "address": "192.0.2.9"},
                "identity": {
                    "product_uuid": "abc-123",
                    "aliases": ["node2-alt"],
                    "ipv4": ["192.0.2.9"],
                },
            }
        )
    )
    tools, linux_proc = _tools(topology_repository=topology_repository)
    _invoke(tools["get_linux_hardware"], host="node2")
    linux_proc.query.assert_awaited_once_with(
        "node2.ssh",
        "hardware",
        force_refresh=False,
        aliases=("node2", "node2.ssh", "192.0.2.9", "node2-alt"),
        expected_uuid="abc-123",
    )


# Regression case: unverified host reports the identity error without querying.
def test_unverified_host_reports_the_identity_error_without_querying() -> None:
    topology_repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={"status": "ambiguous", "error": "multiple_candidates"}
        )
    )
    tools, linux_proc = _tools(topology_repository=topology_repository)
    result = _invoke(tools["get_linux_system"], host="node2")
    assert result == {"error": "multiple_candidates", "query": "node2"}
    linux_proc.query.assert_not_awaited()


# Regression case: verified host missing an inventory locator.
def test_verified_host_missing_an_inventory_locator() -> None:
    topology_repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "canonical_name": "node2",
                "locators": {},
            }
        )
    )
    tools, linux_proc = _tools(topology_repository=topology_repository)
    result = _invoke(tools["get_linux_system"], host="node2")
    assert result == {
        "error": "inventory_locator_unavailable",
        "canonical_host": "node2",
    }
    linux_proc.query.assert_not_awaited()


# Regression case: interfaces detail selects the link operation.
def test_interfaces_detail_selects_the_link_operation() -> None:
    tools, linux_proc = _tools()
    _invoke(tools["get_linux_interfaces"], host="node2", interface="eth0", detail=True)
    linux_proc.query.assert_awaited_once_with(
        "node2", "link", selector="eth0", force_refresh=False
    )


# Regression case: zfs encodes view and pool into the selector.
def test_zfs_encodes_view_and_pool_into_the_selector() -> None:
    tools, linux_proc = _tools()
    _invoke(tools["get_linux_zfs"], host="node2", view="snapshots", pool="dpool16")
    linux_proc.query.assert_awaited_once_with(
        "node2",
        "zfs",
        selector=json.dumps(
            {"view": "snapshots", "pool": "dpool16", "offset": 0, "limit": 0},
            sort_keys=True,
        ),
        force_refresh=False,
    )


# Regression case: log anomalies bounds since minutes and max events.
def test_log_anomalies_bounds_since_minutes_and_max_events() -> None:
    tools, linux_proc = _tools()
    _invoke(
        tools["search_linux_log_anomalies"],
        host="node2",
        since_minutes=999_999,
        max_events=999,
    )
    _, kwargs = linux_proc.query.await_args
    selector = json.loads(kwargs["selector"])
    assert selector["since_minutes"] == 10_080
    assert selector["max_events"] == 100


# Regression case: log anomalies strips control characters from query and regex.
def test_log_anomalies_strips_control_characters_from_query_and_regex() -> None:
    tools, linux_proc = _tools()
    _invoke(
        tools["search_linux_log_anomalies"],
        host="node2",
        query="oom\r\nkiller",
        regex="foo\x00bar",
    )
    _, kwargs = linux_proc.query.await_args
    selector = json.loads(kwargs["selector"])
    assert selector["query"] == "oom killer"
    assert selector["regex"] == "foo bar"
