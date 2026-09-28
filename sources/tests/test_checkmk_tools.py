"""register_checkmk_tools no longer needs the whole tool factory built just
to exercise it. tests/test_agent_tools.py already covers several of these
tools end to end; these cover all eleven directly, plus the canonical-host
substitution _canonical_checkmk_arguments performs and the identity-error
short-circuit shared across most of them.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.checkmk_tools import register_checkmk_tools
from nerdush.config import ToolCacheSettings, ToolLoggingSettings


# Set up the test scenario for tools.
def _tools(*, topology_repository=None):
    topology = SimpleNamespace(
        monitoring_summary=AsyncMock(return_value={"ok": True}),
        critical_services=AsyncMock(return_value=[]),
        problem_hosts=AsyncMock(return_value=[]),
        problem_services=AsyncMock(return_value=[]),
        recent_state_changes=AsyncMock(return_value=[]),
        downtime_problems=AsyncMock(return_value=[]),
        find_monitored_objects=AsyncMock(return_value=[]),
        group_problems=AsyncMock(return_value=[]),
        host_context=AsyncMock(return_value={"ok": True}),
        service_context=AsyncMock(return_value={"ok": True}),
    )
    incidents = SimpleNamespace(search=AsyncMock(return_value=[]))
    tools = register_checkmk_tools(
        topology,
        incidents,
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="compact",
        tool_cache=ToolCacheSettings(),
        topology_repository=topology_repository,
    )
    return {tool.name: tool for tool in tools}, topology, incidents


# Invoke the requested value.
def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.ainvoke(kwargs)))


# Regression case: registers all eleven tools.
def test_registers_all_eleven_tools() -> None:
    tools, _, _ = _tools()
    assert set(tools) == {
        "get_monitoring_summary",
        "get_critical_services",
        "get_problem_hosts",
        "get_problem_services",
        "get_recent_state_changes",
        "get_downtime_problems",
        "find_monitored_objects",
        "get_group_problems",
        "get_host_context",
        "get_service_context",
        "search_confirmed_incidents",
    }


# Regression case: monitoring summary takes no arguments.
def test_monitoring_summary_takes_no_arguments() -> None:
    tools, topology, _ = _tools()
    result = _invoke(tools["get_monitoring_summary"])
    assert result["ok"] is True
    topology.monitoring_summary.assert_awaited_once_with()


# Regression case: critical services forwards its filters.
def test_critical_services_forwards_its_filters() -> None:
    tools, topology, _ = _tools()
    _invoke(tools["get_critical_services"], host="", limit=5)
    topology.critical_services.assert_awaited_once_with(
        host="",
        hard_state_only=True,
        unacknowledged_only=True,
        exclude_downtime=True,
        limit=5,
    )


# Regression case: without topology repository host passes through unresolved.
def test_without_topology_repository_host_passes_through_unresolved() -> None:
    tools, topology, _ = _tools(topology_repository=None)
    _invoke(tools["get_problem_hosts"], host="node2")
    topology.problem_hosts.assert_awaited_once_with(
        host="node2",
        hard_state_only=False,
        unacknowledged_only=False,
        exclude_downtime=False,
        limit=100,
    )


# Regression case: verified host is replaced with its canonical name.
def test_verified_host_is_replaced_with_its_canonical_name() -> None:
    # _canonical_checkmk_arguments substitutes canonical_name here, not the
    # checkmk_host locator -- unlike get_host_context below, which uses the
    # locator. Both existed already in the original; this is a faithful
    # reproduction of that asymmetry, not something introduced by the move.
    topology_repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "canonical_name": "node2",
                "locators": {"checkmk_host": "node2.monitoring"},
            }
        )
    )
    tools, topology, _ = _tools(topology_repository=topology_repository)
    _invoke(tools["get_service_context"], host="Node2", service="CPU load")
    topology.service_context.assert_awaited_once_with(
        host="node2", service="CPU load"
    )


# Regression case: unverified host reports the identity error without querying.
def test_unverified_host_reports_the_identity_error_without_querying() -> None:
    topology_repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={"status": "ambiguous", "error": "multiple_candidates"}
        )
    )
    tools, topology, _ = _tools(topology_repository=topology_repository)
    result = _invoke(tools["get_downtime_problems"], host="node2")
    assert result == {"error": "multiple_candidates", "query": "node2"}
    topology.downtime_problems.assert_not_awaited()


# Regression case: get host context resolves via the checkmk locator directly.
def test_get_host_context_resolves_via_the_checkmk_locator_directly() -> None:
    # Unlike the other host-bearing tools, get_host_context calls
    # resolve_host_locator directly rather than through
    # _canonical_checkmk_arguments, and passes the raw locator (not the
    # canonical name) as the actual query argument.
    topology_repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "canonical_name": "node2",
                "locators": {"checkmk_host": "node2.monitoring"},
            }
        )
    )
    tools, topology, _ = _tools(topology_repository=topology_repository)
    _invoke(tools["get_host_context"], host="Node2")
    topology.host_context.assert_awaited_once_with(host="node2.monitoring")


# Regression case: group problems and find objects skip identity resolution.
def test_group_problems_and_find_objects_skip_identity_resolution() -> None:
    # Neither takes a "host" filter, so neither goes through
    # _canonical_checkmk_arguments at all.
    topology_repository = SimpleNamespace(resolve_host_identity=AsyncMock())
    tools, _topology, _ = _tools(topology_repository=topology_repository)
    _invoke(tools["get_group_problems"], group="storage")
    _invoke(tools["find_monitored_objects"], query="node")
    topology_repository.resolve_host_identity.assert_not_awaited()


# Regression case: search confirmed incidents bounds the limit and shapes matches.
def test_search_confirmed_incidents_bounds_the_limit_and_shapes_matches() -> None:
    match = SimpleNamespace(as_dict=lambda: {"incident_id": "abc"})
    tools, _, incidents = _tools()
    incidents.search = AsyncMock(return_value=[match])
    result = _invoke(
        tools["search_confirmed_incidents"], query="disk full", limit=999
    )
    assert result == [{"incident_id": "abc"}]
    incidents.search.assert_awaited_once_with(
        query_text="disk full", host="", service="", limit=10
    )
