"""The seven Linux (direct read-only OpenSSH) collector tools.

All seven are internal-only (see INTERNAL_RUNTIME_TOOL_NAMES in
agent/tools.py and tests/test_agent_tool_visibility.py, the safety net this
split must keep passing): the model never picks any of them directly, only
inspect_infrastructure/query_infrastructure do, by name.

Second cluster moved out of build_agent_tools, after Junos (0.9.60). Every
function body below -- including the shared _linux_query helper, used only
within this cluster -- is a verbatim move, diffed line for line against the
original.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from langchain_core.tools import tool

from nerdush.config import ToolCacheSettings, ToolLoggingSettings, ToolResultEncoding
from nerdush.discovery.linux_proc_tools import LinuxProcService
from nerdush.topology2.repository import Topology2Repository

from .tool_execution import execute_tool


# Register linux tools.
# The public tool closures are bound here; calls cross the shared execution boundary for
# cache, evidence, and logging behavior.
def register_linux_tools(
    linux_proc: LinuxProcService,
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
    tool_cache: ToolCacheSettings,
    topology_repository: Topology2Repository | None = None,
) -> list:
    async def _linux_query(
        host: str,
        operation: str,
        *,
        selector: str = "",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Resolve logical identity before using the exact SSH inventory locator."""

        if linux_proc is None:
            return {"error": "linux_proc_unavailable"}
        verified_aliases: tuple[str, ...] = ()
        identity: dict[str, Any] = {}
        if topology_repository is None:
            canonical, execution = host, host
        else:
            resolved = await topology_repository.resolve_host_identity(host)
            if resolved.get("status") != "verified":
                return {
                    "error": str(resolved.get("error") or "host_identity_not_found"),
                    "query": str(host),
                }
            canonical = str(resolved.get("canonical_name") or "").strip()
            locators = (
                resolved.get("locators")
                if isinstance(resolved.get("locators"), dict)
                else {}
            )
            execution = str(locators.get("inventory_host") or "").strip()
            if not execution:
                return {
                    "error": "inventory_locator_unavailable",
                    "canonical_host": canonical,
                }
            identity = (
                resolved.get("identity")
                if isinstance(resolved.get("identity"), dict)
                else {}
            )
            verified_aliases = tuple(
                dict.fromkeys(
                    str(value).strip()
                    for value in (
                        canonical,
                        execution,
                        locators.get("address"),
                        *identity.get("aliases", []),
                        *identity.get("ipv4", []),
                    )
                    if str(value or "").strip()
                )
            )
        query_arguments: dict[str, Any] = {"force_refresh": force_refresh}
        if selector:
            query_arguments["selector"] = selector
        if verified_aliases:
            query_arguments["aliases"] = verified_aliases
        if expected_uuid := str(identity.get("product_uuid") or "").strip():
            query_arguments["expected_uuid"] = expected_uuid
        result = await linux_proc.query(execution, operation, **query_arguments)
        if isinstance(result, dict):
            result["canonical_host"] = canonical
        return result

    @tool
    async def get_linux_system(host: str, force_refresh: bool = False) -> str:
        """Get bounded read-only Linux identity, kernel, uptime, load and boot information from allow-listed /proc and /sys files. The exact generated-inventory host is required. Redis cache, single-flight and per-host cooldown always apply."""
        arguments = {"host": host, "operation": "system"}
        return await execute_tool(
            "get_linux_system",
            arguments,
            lambda: _linux_query(host, "system", force_refresh=force_refresh),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_linux_hardware(host: str, force_refresh: bool = False) -> str:
        """Get bounded read-only Linux DMI and CPU hardware identity from fixed /sys and /proc files. Results use a longer Redis cache because hardware identity is stable."""
        arguments = {"host": host, "operation": "hardware"}
        return await execute_tool(
            "get_linux_hardware",
            arguments,
            lambda: _linux_query(host, "hardware", force_refresh=force_refresh),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_linux_interfaces(
        host: str,
        interface: str = "",
        detail: bool = False,
        force_refresh: bool = False,
    ) -> str:
        """Get bounded read-only Linux interface state and counters through direct OpenSSH. Set detail=true only with one exact interface to include fixed ip/ethtool diagnostics. Arbitrary paths and commands are not accepted."""
        operation = "link" if detail else "network"
        arguments = {
            "host": host,
            "operation": operation,
            "selector": interface,
        }
        return await execute_tool(
            "get_linux_interfaces",
            arguments,
            lambda: _linux_query(
                host,
                operation,
                selector=interface,
                force_refresh=force_refresh,
            ),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_linux_storage(
        host: str,
        device: str = "",
        force_refresh: bool = False,
    ) -> str:
        """Get bounded read-only Linux block-device identity, geometry, counters and mounts. Empty device returns all block devices; otherwise supply one exact kernel device name."""
        arguments = {
            "host": host,
            "operation": "storage",
            "selector": device,
        }
        return await execute_tool(
            "get_linux_storage",
            arguments,
            lambda: _linux_query(
                host,
                "storage",
                selector=device,
                force_refresh=force_refresh,
            ),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_linux_zfs(
        host: str,
        view: Literal[
            "summary",
            "datasets",
            "properties",
            "pool_properties",
            "snapshots",
            "performance",
        ] = "summary",
        pool: str = "",
        offset: int = 0,
        limit: int = 0,
        force_refresh: bool = False,
    ) -> str:
        """Get one bounded live OpenZFS view through direct read-only OpenSSH. Summary includes ZFS/Zpool versions, pool capacity and health; datasets includes usage and mountpoints; properties returns a curated secret-free dataset-property allow-list; pool_properties returns zpool settings; snapshots and performance are separate bounded views. No arbitrary ZFS command, key location or key material is exposed."""
        selector = json.dumps(
            {"view": view, "pool": pool, "offset": offset, "limit": limit},
            sort_keys=True,
        )
        arguments = {
            "host": host,
            "operation": "zfs",
            "view": view,
            "pool": pool,
            "offset": offset,
            "limit": limit,
        }
        return await execute_tool(
            "get_linux_zfs",
            arguments,
            lambda: _linux_query(
                host,
                "zfs",
                selector=selector,
                force_refresh=force_refresh,
            ),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_linux_diagnostics(
        host: str,
        diagnostic: Literal[
            "cpu",
            "memory",
            "pressure",
            "cgroups",
            "network_stack",
            "sockets",
            "firewall",
            "conntrack",
            "services",
            "timers",
            "virtualization",
            "lldp",
            "checkmk_agent",
        ],
        force_refresh: bool = False,
    ) -> str:
        """Run one fixed read-only Linux diagnostic through direct OpenSSH. Profiles cover kernel pressure/resources, network stack, sockets, firewall, conntrack, services/timers, virtualization, LLDP and Check_MK agent. No arbitrary PID, path, command, packet capture or privilege escalation is exposed."""
        arguments = {"host": host, "operation": diagnostic}
        return await execute_tool(
            "get_linux_diagnostics",
            arguments,
            lambda: _linux_query(host, diagnostic, force_refresh=force_refresh),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def search_linux_log_anomalies(
        host: str,
        since_minutes: int = 360,
        query: str = "",
        regex: str = "",
        max_events: int = 50,
        include_all: bool = False,
        force_refresh: bool = False,
    ) -> str:
        """Search one exact Linux host for bounded system log evidence through direct read-only OpenSSH. By default only classified anomalies are returned; include_all is reserved for explicit log-display requests. The fixed probe prefers journalctl and falls back to standard syslog files and dmesg. since_minutes is bounded to 1..10080 and max_events to 1..100. query and regex are local bounded filters and are never inserted into SSH commands."""
        bounded_since = max(1, min(int(since_minutes), 10_080))
        bounded_events = max(1, min(int(max_events), 100))
        bounded_query = re.sub(r"[\r\n\x00]+", " ", str(query)).strip()[:160]
        bounded_regex = re.sub(r"[\r\n\x00]+", " ", str(regex)).strip()[:2048]
        selector = json.dumps(
            {
                "since_minutes": bounded_since,
                "query": bounded_query,
                "regex": bounded_regex,
                "max_events": bounded_events,
                "include_all": bool(include_all),
            },
            sort_keys=True,
        )
        arguments = {
            "host": host,
            "since_minutes": bounded_since,
            "query": bounded_query,
            "regex": bounded_regex,
            "max_events": bounded_events,
            "include_all": bool(include_all),
        }
        return await execute_tool(
            "search_linux_log_anomalies",
            arguments,
            lambda: _linux_query(
                host,
                "log_anomalies",
                selector=selector,
                force_refresh=force_refresh,
            ),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    return [
        get_linux_system,
        get_linux_hardware,
        get_linux_interfaces,
        get_linux_storage,
        get_linux_zfs,
        get_linux_diagnostics,
        search_linux_log_anomalies,
    ]
