"""The eleven Check_MK summary and context collector tools.

All eleven are internal-only (see INTERNAL_RUNTIME_TOOL_NAMES in
agent/tools.py and tests/test_agent_tool_visibility.py, the safety net this
split must keep passing): the model never picks any of them directly, only
inspect_infrastructure/query_infrastructure do, by name.

Unlike Junos, Linux and pfSense (0.9.60-0.9.62), this cluster is not gated
behind an optional-service check in build_agent_tools: topology and
incidents are both required parameters, so these eleven tools are always
registered.

Fourth cluster moved out of build_agent_tools. Every function body is a
verbatim move, diffed line for line against the original.
"""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.tools import tool

from nerdush.checkmk import TopologyService
from nerdush.config import ToolCacheSettings, ToolLoggingSettings, ToolResultEncoding
from nerdush.memory import IncidentMemory
from nerdush.topology2.repository import Topology2Repository

from .host_locator import resolve_host_locator
from .tool_execution import execute_tool


# Register checkmk tools.
# The public tool closures are bound here; calls cross the shared execution boundary for
# cache, evidence, and logging behavior.
def register_checkmk_tools(
    topology: TopologyService,
    incidents: IncidentMemory,
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
    tool_cache: ToolCacheSettings,
    topology_repository: Topology2Repository | None = None,
) -> list:
    # Produce problem service result for the agent's evidence workflow.
    def _problem_service_result(
        rows: list[dict[str, Any]], *, limit: int
    ) -> dict[str, Any]:
        by_state: dict[str, int] = {}
        hosts: set[str] = set()
        for row in rows:
            state = str(row.get("state_name") or "UNKNOWN").upper()
            by_state[state] = by_state.get(state, 0) + 1
            if host := str(row.get("host_name") or "").strip():
                hosts.add(host)
        bounded_limit = max(1, int(limit))
        return {
            "service_count": len(rows),
            "host_count": len(hosts),
            "hosts": sorted(hosts),
            "by_state": by_state,
            "services": rows,
            "coverage": {
                "complete": len(rows) < bounded_limit,
                "truncated": len(rows) >= bounded_limit,
                "limit": bounded_limit,
            },
        }

    # Produce problem host result for the agent's evidence workflow.
    def _problem_host_result(
        rows: list[dict[str, Any]], *, limit: int
    ) -> dict[str, Any]:
        by_state: dict[str, int] = {}
        for row in rows:
            state = str(row.get("state_name") or "UNKNOWN").upper()
            by_state[state] = by_state.get(state, 0) + 1
        bounded_limit = max(1, int(limit))
        return {
            "host_count": len(rows),
            "by_state": by_state,
            "hosts": rows,
            "coverage": {
                "complete": len(rows) < bounded_limit,
                "truncated": len(rows) >= bounded_limit,
                "limit": bounded_limit,
            },
        }

    async def _canonical_checkmk_arguments(
        arguments: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, str] | None]:
        """Replace an optional Check_MK host selector with its canonical name."""

        selected = str(arguments.get("host") or "").strip()
        if not selected:
            return arguments, None
        canonical, _, error = await resolve_host_locator(
            topology_repository, selected, backend="checkmk"
        )
        if error is not None:
            return arguments, error
        return {**arguments, "host": canonical}, None

    @tool
    async def get_monitoring_summary(force_refresh: bool = False) -> str:
        """Get live Check_MK host/service counts by state. Use when high-level counts themselves answer or materially frame an overview. Do not use as a mandatory first step before detailed diagnosis; for broad diagnosis call the relevant problem/change/downtime tools directly in one parallel batch. Set force_refresh=true only to bypass still-fresh request-local evidence when a deliberate re-check is required."""
        return await execute_tool(
            "get_monitoring_summary",
            {},
            topology.monitoring_summary,
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_critical_services(
        host: str = "",
        hard_state_only: bool = True,
        unacknowledged_only: bool = True,
        exclude_downtime: bool = True,
        limit: int = 100,
        force_refresh: bool = False,
    ) -> str:
        """Get current CRIT services from Check_MK, optionally for one exact host. Set force_refresh=true only when a deliberate re-check of current state is required. Defaults return actionable hard, unacknowledged problems outside downtime. This is a focused CRIT view; do not call it together with get_problem_services unless that separate actionable subset is actually needed. Use get_service_context for full metrics."""
        arguments = {
            "host": host,
            "hard_state_only": hard_state_only,
            "unacknowledged_only": unacknowledged_only,
            "exclude_downtime": exclude_downtime,
            "limit": limit,
        }
        arguments, identity_error = await _canonical_checkmk_arguments(arguments)

        # Produce operation for the agent's evidence workflow.
        async def operation() -> object:
            if identity_error is not None:
                return identity_error
            rows = await topology.critical_services(**arguments)
            return _problem_service_result(rows, limit=limit)

        return await execute_tool(
            "get_critical_services",
            arguments,
            operation,
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_problem_hosts(
        host: str = "",
        hard_state_only: bool = False,
        unacknowledged_only: bool = False,
        exclude_downtime: bool = False,
        limit: int = 100,
        force_refresh: bool = False,
    ) -> str:
        """Get current non-UP Check_MK hosts with state age, acknowledgment, downtime, parent, and group data. Set force_refresh=true only when a deliberate re-check of current state is required."""
        arguments = {
            "host": host,
            "hard_state_only": hard_state_only,
            "unacknowledged_only": unacknowledged_only,
            "exclude_downtime": exclude_downtime,
            "limit": limit,
        }
        arguments, identity_error = await _canonical_checkmk_arguments(arguments)

        # Produce operation for the agent's evidence workflow.
        async def operation() -> object:
            if identity_error is not None:
                return identity_error
            rows = await topology.problem_hosts(**arguments)
            return _problem_host_result(rows, limit=limit)

        return await execute_tool(
            "get_problem_hosts",
            arguments,
            operation,
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_problem_services(
        host: str = "",
        states: str | list[str] = "",
        hard_state_only: bool = False,
        unacknowledged_only: bool = False,
        exclude_downtime: bool = False,
        limit: int = 100,
        force_refresh: bool = False,
    ) -> str:
        """Get current Check_MK problem services, optionally restricted by exact host and one or more states: WARN, CRIT, UNKNOWN. Set force_refresh=true only when a deliberate re-check of current state is required."""
        arguments = {
            "host": host,
            "states": states,
            "hard_state_only": hard_state_only,
            "unacknowledged_only": unacknowledged_only,
            "exclude_downtime": exclude_downtime,
            "limit": limit,
        }
        arguments, identity_error = await _canonical_checkmk_arguments(arguments)

        # Produce operation for the agent's evidence workflow.
        async def operation() -> object:
            if identity_error is not None:
                return identity_error
            rows = await topology.problem_services(**arguments)
            return _problem_service_result(rows, limit=limit)

        return await execute_tool(
            "get_problem_services",
            arguments,
            operation,
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_recent_state_changes(
        minutes: int = 60,
        host: str = "",
        problems_only: bool = True,
        limit: int = 50,
        force_refresh: bool = False,
    ) -> str:
        """Get hosts and services whose current state changed recently. Use for incident timelines, correlation, and cascade analysis. Set force_refresh=true only when a deliberate re-check of current state is required."""
        arguments = {
            "minutes": minutes,
            "host": host,
            "problems_only": problems_only,
            "limit": limit,
        }
        arguments, identity_error = await _canonical_checkmk_arguments(arguments)
        return await execute_tool(
            "get_recent_state_changes",
            arguments,
            lambda: identity_error or topology.recent_state_changes(**arguments),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_downtime_problems(
        host: str = "", limit: int = 100, force_refresh: bool = False
    ) -> str:
        """Get current non-OK hosts and services that are inside scheduled downtime. Use to distinguish maintenance from actionable incidents. Set force_refresh=true only when a deliberate re-check of current state is required."""
        arguments = {"host": host, "limit": limit}
        arguments, identity_error = await _canonical_checkmk_arguments(arguments)
        return await execute_tool(
            "get_downtime_problems",
            arguments,
            lambda: identity_error or topology.downtime_problems(**arguments),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def find_monitored_objects(
        query: str, limit: int = 20, force_refresh: bool = False
    ) -> str:
        """Find Check_MK hosts and services by partial case-insensitive name. Use before exact-name tools when the user supplied an incomplete name. Set force_refresh=true only when a deliberate re-check of current state is required."""
        arguments = {"query": query, "limit": limit}
        return await execute_tool(
            "find_monitored_objects",
            arguments,
            lambda: topology.find_monitored_objects(**arguments),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_group_problems(
        group: str,
        group_kind: Literal["host", "service"] = "host",
        limit: int = 100,
        force_refresh: bool = False,
    ) -> str:
        """Get current non-OK services belonging to an exact Check_MK host group or service group. Set force_refresh=true only when a deliberate re-check of current state is required."""
        arguments = {
            "group": group,
            "group_kind": group_kind,
            "limit": limit,
        }
        return await execute_tool(
            "get_group_problems",
            arguments,
            lambda: topology.group_problems(**arguments),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_host_context(host: str, force_refresh: bool = False) -> str:
        """Get detailed live Check_MK context for one exact host: status, services, parents, groups, and child hosts. Set force_refresh=true only when a deliberate re-check of current state is required."""
        canonical, checkmk_host, error = await resolve_host_locator(
            topology_repository, host, backend="checkmk"
        )
        arguments = {"host": canonical or host}
        return await execute_tool(
            "get_host_context",
            arguments,
            lambda: error or topology.host_context(host=checkmk_host),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_service_context(
        host: str, service: str, force_refresh: bool = False
    ) -> str:
        """Get detailed live Check_MK data for one exact host/service, including long output, metrics, state age, attempts, acknowledgment, and downtime. Set force_refresh=true only when a deliberate re-check of current state is required."""
        arguments = {"host": host, "service": service}
        arguments, identity_error = await _canonical_checkmk_arguments(arguments)
        return await execute_tool(
            "get_service_context",
            arguments,
            lambda: identity_error or topology.service_context(**arguments),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def search_confirmed_incidents(
        query: str,
        host: str = "",
        service: str = "",
        limit: int = 5,
    ) -> str:
        """Semantically search human-confirmed incident resolutions; filters are optional exact names."""
        bounded_limit = max(1, min(limit, 10))
        arguments = {
            "query": query,
            "host": host,
            "service": service,
            "limit": bounded_limit,
        }

        # Produce operation for the agent's evidence workflow.
        async def operation() -> object:
            matches = await incidents.search(
                query_text=query,
                host=host,
                service=service,
                limit=bounded_limit,
            )
            return [match.as_dict() for match in matches]

        return await execute_tool(
            "search_confirmed_incidents",
            arguments,
            operation,
            tool_logging,
            tool_result_encoding,
        )

    return [
        get_monitoring_summary,
        get_critical_services,
        get_problem_hosts,
        get_problem_services,
        get_recent_state_changes,
        get_downtime_problems,
        find_monitored_objects,
        get_group_problems,
        get_host_context,
        get_service_context,
        search_confirmed_incidents,
    ]
