"""register_infrastructure_inspection_tools no longer needs the whole tool
factory built just to exercise it. tests/test_agent_tools.py already covers
inspect_infrastructure end to end through the full container, and
tests/test_inspect_infrastructure_selector.py covers _apply_selector_to_outcome
directly. These tests cover the dispatch logic itself: no-targets fallback,
identity errors, and platform-specific section routing.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.infrastructure_inspection_tool import (
    register_infrastructure_inspection_tools,
)
from nerdush.config import ToolCacheSettings, ToolLoggingSettings


# Provide a test double for tool.
def _fake_tool(result="{}"):
    tool = AsyncMock()
    tool.ainvoke = AsyncMock(return_value=result)
    return tool


# Set up the test scenario for tools.
def _tools(*, topology_repository=None, linux_proc=None, **internal_tools):
    tools = register_infrastructure_inspection_tools(
        internal_tools,
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="compact",
        tool_cache=ToolCacheSettings(),
        topology_repository=topology_repository,
        linux_proc=linux_proc,
    )
    return {tool.name: tool for tool in tools}


# Invoke the requested value.
def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


# Regression case: registers the one tool.
def test_registers_the_one_tool() -> None:
    tools = _tools()
    assert set(tools) == {"inspect_infrastructure"}


# Regression case: unknown section is rejected before any dispatch.
def test_unknown_section_is_rejected_before_any_dispatch() -> None:
    tools = _tools()
    result = _invoke(tools["inspect_infrastructure"], sections="not_a_real_section")
    assert result == {
        "error": "unsupported_inspection_sections",
        "unsupported": ["not_a_real_section"],
    }


# Regression case: no targets falls back to fleet overview.
def test_no_targets_falls_back_to_fleet_overview() -> None:
    summary = _fake_tool('{"hosts": 10}')
    problems = _fake_tool('{"count": 2}')
    tools = _tools(
        get_monitoring_summary=summary,
        get_problem_hosts=problems,
    )

    result = _invoke(tools["inspect_infrastructure"])

    assert result["scope"] == "infrastructure"
    assert result["sections"]["monitoring_overview"]["result"] == {"hosts": 10}
    assert result["sections"]["problem_hosts"]["result"] == {"count": 2}
    summary.ainvoke.assert_awaited_once_with({})
    problems.ainvoke.assert_awaited_once_with({"limit": 100})


# Regression case: fleet hardware section returns hardware fields not monitoring only.
def test_fleet_hardware_section_returns_hardware_fields_not_monitoring_only() -> None:
    inventory = _fake_tool(
        '{"hosts": [{"canonical_host": "node1", "model": "PowerEdge"}], '
        '"coverage": {"complete": true, "requested_fields_complete": true}}'
    )
    tools = _tools(get_network_inventory=inventory)

    result = _invoke(
        tools["inspect_infrastructure"], sections="hardware", targets=""
    )

    assert result["sections"]["inventory"]["result"]["hosts"][0]["model"] == "PowerEdge"
    assert "monitoring_overview" not in result["sections"]
    assert result["coverage"]["complete"] is True
    inventory.ainvoke.assert_awaited_once_with(
        {
            "view": "summary",
            "fields": "vendor,model,memory_mb,processor_vcpus,storage_devices",
            "offset": 0,
            "limit": 100,
        }
    )


# Regression case: unverified target reports the identity error.
def test_unverified_target_reports_the_identity_error() -> None:
    topology_repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={"status": "ambiguous", "error": "multiple_candidates"}
        )
    )
    tools = _tools(
        topology_repository=topology_repository,
        get_topology_asset=_fake_tool('{"platform": {"family": "linux"}}'),
    )

    result = _invoke(tools["inspect_infrastructure"], targets="node2")

    record = result["records"][0]
    assert record["error"] == {
        "error": "multiple_candidates",
        "query": "node2",
    }
    assert record["requested_target"] == "node2"
    assert result["coverage"]["complete"] is False


# Regression case: linux target dispatches linux collectors for os section.
def test_linux_target_dispatches_linux_collectors_for_os_section() -> None:
    topology_repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "canonical_name": "node2",
                "locators": {"checkmk_host": "node2", "inventory_host": "node2"},
            }
        )
    )
    linux_system = _fake_tool('{"kernel": "5.10"}')
    tools = _tools(
        topology_repository=topology_repository,
        get_topology_asset=_fake_tool('{"platform": {"family": "linux"}}'),
        get_linux_system=linux_system,
    )

    result = _invoke(tools["inspect_infrastructure"], targets="node2", sections="os")

    record = result["records"][0]
    assert record["platform"] == "linux"
    assert record["sections"]["os"]["result"] == {"kernel": "5.10"}
    linux_system.ainvoke.assert_awaited_once_with({"host": "node2"})


# Regression case: inspection honors retained before live source barrier.
def test_inspection_honors_retained_before_live_source_barrier() -> None:
    repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(return_value={
            "status": "verified", "canonical_name": "node2",
            "locators": {"inventory_host": "node2", "checkmk_host": "node2"},
        })
    )
    order: list[str] = []

    # Set up the test scenario for retained.
    async def retained(_arguments):
        order.append("redis")
        return '{"facts": {"ansible_distribution": "Linux"}}'

    # Set up the test scenario for live.
    async def live(_arguments):
        order.append("ssh")
        return '{"kernel": "5.10"}'

    inventory = _fake_tool()
    inventory.ainvoke.side_effect = retained
    linux_system = _fake_tool()
    linux_system.ainvoke.side_effect = live
    tools = _tools(
        topology_repository=repository,
        get_topology_asset=_fake_tool('{"platform": {"family": "linux"}}'),
        get_hardware_inventory=inventory,
        get_linux_system=linux_system,
    )
    result = _invoke(tools["inspect_infrastructure"], targets="node2", sections="os")
    assert result["coverage"]["complete"] is True
    assert order == ["redis", "ssh"]


# Regression case: junos target dispatches junos collectors for os section.
def test_junos_target_dispatches_junos_collectors_for_os_section() -> None:
    topology_repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "canonical_name": "junos-314",
                "locators": {
                    "checkmk_host": "junos-314",
                    "inventory_host": "junos-314",
                },
            }
        )
    )
    junos_system = _fake_tool('{"model": "ex4550"}')
    tools = _tools(
        topology_repository=topology_repository,
        get_topology_asset=_fake_tool('{"platform": {"family": "junos"}}'),
        get_junos_system=junos_system,
    )

    result = _invoke(
        tools["inspect_infrastructure"], targets="junos-314", sections="os"
    )

    record = result["records"][0]
    assert record["platform"] == "junos"
    assert record["sections"]["os"]["result"] == {"model": "ex4550"}
    junos_system.ainvoke.assert_awaited_once_with({"host": "junos-314"})


# Regression case: freebsd zfs uses the passport collection contract.
def test_freebsd_zfs_uses_the_passport_collection_contract() -> None:
    topology_repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "canonical_name": "zfs-freebsd",
                "locators": {
                    "checkmk_host": "zfs-freebsd",
                    "inventory_host": "zfs-freebsd",
                },
            }
        )
    )
    zfs = _fake_tool('{"view": "datasets"}')
    tools = _tools(
        topology_repository=topology_repository,
        get_topology_asset=_fake_tool(
            '{"id": "host:zfs-freebsd", "platform": {"family": "freebsd"}}'
        ),
        get_linux_zfs=zfs,
    )

    result = _invoke(
        tools["inspect_infrastructure"],
        targets="zfs-freebsd",
        sections="zfs",
        selector="datasets",
    )

    record = result["records"][0]
    assert record["platform"] == "freebsd"
    assert record["sections"]["zfs"]["result"] == {"view": "datasets"}
    assert record["sections"]["zfs"]["data_path"] == "zfs.datasets"
    zfs.ainvoke.assert_awaited_once_with({"host": "zfs-freebsd", "view": "datasets"})


# Regression case: today time window does not raise without targets.
def test_today_time_window_does_not_raise_without_targets() -> None:
    tools = _tools(
        get_monitoring_summary=_fake_tool("{}"),
        get_problem_hosts=_fake_tool("[]"),
    )
    result = _invoke(tools["inspect_infrastructure"], time_window="today")
    # No targets -> the fleet-overview branch, which doesn't itself include
    # time_window metadata; the tool still resolves and bounds a timezone
    # before reaching that branch, without raising.
    assert result["scope"] == "infrastructure"
