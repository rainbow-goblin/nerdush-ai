"""register_junos_tools no longer needs the whole tool factory built just to
exercise it -- the concrete payoff of the first real cluster extracted from
build_agent_tools. tests/test_agent_tools.py already covers
get_junos_diagnostics end to end through the full factory; these tests cover
all five tools directly, plus the SNMP fallback path that only
get_junos_interfaces has.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.junos_tools import register_junos_tools
from nerdush.config import ToolCacheSettings, ToolLoggingSettings


# Set up the test scenario for tools.
def _tools(*, snmp_interfaces=None, topology_repository=None):
    netconf = SimpleNamespace(query=AsyncMock(return_value={"ok": True}))
    tools = register_junos_tools(
        netconf,
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="compact",
        tool_cache=ToolCacheSettings(),
        topology_repository=topology_repository,
        snmp_interfaces=snmp_interfaces,
    )
    return {tool.name: tool for tool in tools}, netconf


# Invoke the requested value.
def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


# Regression case: registers all five tools.
def test_registers_all_five_tools() -> None:
    tools, _ = _tools()
    assert set(tools) == {
        "get_junos_system",
        "get_junos_chassis",
        "get_junos_interfaces",
        "get_junos_diagnostics",
        "get_junos_committed_config",
    }


# Regression case: get junos system queries the netconf service.
def test_get_junos_system_queries_the_netconf_service() -> None:
    tools, netconf = _tools()
    result = _invoke(tools["get_junos_system"], host="qfx01")
    assert result["ok"] is True
    netconf.query.assert_awaited_once_with("qfx01", "system", force_refresh=False)


# Regression case: get junos chassis queries the netconf service.
def test_get_junos_chassis_queries_the_netconf_service() -> None:
    tools, netconf = _tools()
    _invoke(tools["get_junos_chassis"], host="qfx01")
    netconf.query.assert_awaited_once_with("qfx01", "chassis", force_refresh=False)


# Regression case: chassis does not replace netconf failure with empty entity mib.
def test_chassis_does_not_replace_netconf_failure_with_empty_entity_mib() -> None:
    repository = SimpleNamespace(resolve_host_identity=AsyncMock(return_value={
        "status": "verified", "canonical_name": "qfx01",
        "locators": {"inventory_host": "qfx01", "address": "192.0.2.5"},
    }))
    snmp = SimpleNamespace(query_inventory=AsyncMock(return_value={
        "source": "snmp", "components": [],
        "coverage": {"entity_mib_supported": False, "complete": False},
    }))
    tools, netconf = _tools(snmp_interfaces=snmp, topology_repository=repository)
    netconf.query.return_value = {"error": "netconf_transport_error"}
    result = _invoke(tools["get_junos_chassis"], host="qfx01")
    assert result == {"error": "netconf_transport_error"}
    snmp.query_inventory.assert_awaited_once()


# Regression case: chassis uses snmp components when they exist.
def test_chassis_uses_snmp_components_when_they_exist() -> None:
    repository = SimpleNamespace(resolve_host_identity=AsyncMock(return_value={
        "status": "verified", "canonical_name": "switch01",
        "locators": {"inventory_host": "switch01", "address": "192.0.2.5"},
    }))
    snmp = SimpleNamespace(query_inventory=AsyncMock(return_value={
        "source": "snmp", "components": [{"model": "PSU"}],
        "coverage": {"entity_mib_supported": True, "complete": True},
    }))
    tools, netconf = _tools(snmp_interfaces=snmp, topology_repository=repository)
    netconf.query.return_value = {"error": "netconf_transport_error"}
    result = _invoke(tools["get_junos_chassis"], host="switch01")
    assert result["components"] == [{"model": "PSU"}]
    assert result["fallback_from"] == "netconf_transport_error"


# Regression case: get junos committed config passes hierarchy as selector.
def test_get_junos_committed_config_passes_hierarchy_as_selector() -> None:
    tools, netconf = _tools()
    _invoke(tools["get_junos_committed_config"], host="qfx01", hierarchy="vlans")
    netconf.query.assert_awaited_once_with(
        "qfx01", "config", selector="vlans", force_refresh=False
    )


# Regression case: interfaces detail requires an exact interface.
def test_interfaces_detail_requires_an_exact_interface() -> None:
    tools, netconf = _tools()
    result = _invoke(
        tools["get_junos_interfaces"], host="qfx01", detail=True, interface=""
    )
    assert result == {"error": "detail_requires_exact_interface", "host": "qfx01"}
    netconf.query.assert_not_awaited()


# Regression case: interfaces falls back to snmp when netconf is busy.
def test_interfaces_falls_back_to_snmp_when_netconf_is_busy() -> None:
    netconf = SimpleNamespace(
        query=AsyncMock(return_value={"error": "netconf_host_busy"})
    )
    topology_repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "canonical_name": "qfx01",
                "locators": {"inventory_host": "qfx01", "address": "192.0.2.5"},
            }
        )
    )
    snmp_interfaces = SimpleNamespace(
        query_interfaces=AsyncMock(return_value={"snmp": True})
    )
    tools = {
        tool.name: tool
        for tool in register_junos_tools(
            netconf,
            tool_logging=ToolLoggingSettings(enabled=False),
            tool_result_encoding="compact",
            tool_cache=ToolCacheSettings(),
            topology_repository=topology_repository,
            snmp_interfaces=snmp_interfaces,
        )
    }
    result = _invoke(tools["get_junos_interfaces"], host="qfx01")
    assert result == {"snmp": True}
    snmp_interfaces.query_interfaces.assert_awaited_once_with(
        host="qfx01", address="192.0.2.5", fallback_from="netconf_host_busy"
    )


# Regression case: interfaces does not fall back without snmp configured.
def test_interfaces_does_not_fall_back_without_snmp_configured() -> None:
    tools, netconf = _tools()
    netconf.query = AsyncMock(return_value={"error": "netconf_host_busy"})
    result = _invoke(tools["get_junos_interfaces"], host="qfx01")
    assert result == {"error": "netconf_host_busy"}
