"""The inspect_infrastructure tool -- the last of the eight tools the model
can actually choose (see INTERNAL_RUNTIME_TOOL_NAMES in agent/tools.py and
tests/test_agent_tool_visibility.py, the safety net this split must keep
passing).

The biggest and most consequential tool in the system: it dispatches to
roughly half of the 39 already-extracted internal collectors by name,
depending on which sections are requested and the target's platform family.
Three module-level helpers move with it -- _zfs_view_from_selector,
_required_inspection_sections, _apply_selector_to_outcome -- since nothing
else in agent/tools.py used any of the three.

Verbatim move, diffed line for line against the original. This module does
NOT take the outer `topology: TopologyService` build_agent_tools parameter:
every reference to `topology` inside this tool's body is a locally shadowed
variable (the resolved topology-asset outcome from get_topology_asset), not
the TopologyService itself.
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from langchain_core.tools import tool

from nerdush.config import ToolCacheSettings, ToolLoggingSettings, ToolResultEncoding
from nerdush.discovery.linux_proc_tools import LinuxProcService
from nerdush.routing.evidence_topics import log_domain_anchor_terms
from nerdush.tool_runtime import current_tool_state
from nerdush.topology import TopologyRepository

from .host_locator import resolve_host_locator
from .tool_execution import execute_tool, invoke_internal_tool

_LOG_DOMAIN_TERMS = log_domain_anchor_terms()


def _effective_selector(selector: str, requested_sections: list[str]) -> str:
    """Suppress a selector that only restates the logs domain, not a filter.

    P0.1 (confirmed live): a request like "Check syslog on node2" led the
    caller to pass selector="syslog" alongside sections including "logs".
    That word classifies the request's topic -- it is not a promise that
    the evidence being asked for contains it literally. Real Check_MK log
    services are named after the file they watch ("Log /var/log/kern.log",
    "Log /var/log/messages"), so using the domain word as a literal filter
    silently excluded active CRIT services that were exactly what the
    request was asking about.

    Scoped narrowly to the logs domain: a word like "raid" is *also* the
    literal, distinguishing part of real Check_MK service names ("RAID
    Status"), so a blanket rule across every domain would trade one
    confirmed defect for an unconfirmed one. Only suppressed when "logs"
    is actually among the requested sections -- outside that context the
    same word is much more likely a deliberate, real filter.
    """
    if "logs" in requested_sections and selector.strip().casefold() in _LOG_DOMAIN_TERMS:
        return ""
    return selector


def _zfs_view_from_selector(selector: str) -> str:
    """Map an inspection selector to a fixed ZFS view without exposing commands."""

    raw = str(selector or "").strip()
    if raw.startswith("{"):
        try:
            value = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            value = None
        if isinstance(value, dict):
            selected = str(value.get("view") or "").strip().lower()
            if selected in {"summary", "datasets", "properties", "pool_properties", "snapshots", "performance"}:
                return selected
    text = raw.casefold()
    if any(word in text for word in ("snapshot", "снимк")):
        return "snapshots"
    if any(word in text for word in ("performance", "iostat", "arc", "производител")):
        return "performance"
    if any(word in text for word in ("zpool", "pool option", "pool setting", "параметр пула", "настройк пула")):
        return "pool_properties"
    if any(word in text for word in ("property", "option", "setting", "compression", "recordsize", "свойств", "компрес")):
        return "properties"
    if any(word in text for word in ("dataset", "filesystem", "datasets", "датасет", "файлов")):
        return "datasets"
    return "summary"


# Data requirements, not tool hints for the model.  These ensure a high-level
# inspection cannot answer "not available" from a static card without first
# attempting the relevant bounded live provider.  The topic vocabulary itself
# lives in routing/evidence_topics.py -- a single lemma-based source of truth
# shared with the pre-flight context planner, covering all five supported
# languages rather than a per-call-site literal keyword list.
def _required_inspection_sections(requested_sections: list[str]) -> list[str]:
    """Add requirements already emitted by the shared UD routing pass."""

    state = current_tool_state()
    expanded = list(requested_sections)
    for section in state.evidence_sections if state is not None else ():
        if section not in expanded:
            expanded.append(section)
    return expanded


def _apply_selector_to_outcome(
    section: str, outcome: dict[str, Any], value: str
) -> dict[str, Any]:
    """Filter a status/problems outcome to services matching `value`.

    `selector` is forwarded as a live query argument for sections that
    accept one natively (diagnostics, logs, hardware, configuration).
    status and problems instead return a fixed Check_MK payload, so
    without this step `selector` was silently ignored for exactly the
    two sections most commonly paired with it: a service-name filter
    such as "Memory" or "Filesystem /". The unfiltered status payload
    can carry 30-90 service rows, and a service that is currently OK
    never appears in the problems payload at all, so the caller had no
    reliable way to isolate the one row it asked for.
    """

    if section not in {"status", "problems"}:
        return outcome
    needle = value.strip().lower()
    if not needle:
        return outcome
    result = outcome.get("result")

    if section == "status" and isinstance(result, dict):
        services = result.get("services")
        rows = services.get("rows") if isinstance(services, dict) else None
        if isinstance(rows, list):
            columns = services.get("columns") or []
            description_index = (
                columns.index("description") if "description" in columns else 1
            )
            matched = [
                row
                for row in rows
                if isinstance(row, list)
                and len(row) > description_index
                and needle in str(row[description_index]).lower()
            ]
            filtered_services = dict(services)
            filtered_services["rows"] = matched
            filtered_result = dict(result)
            filtered_result["services"] = filtered_services
            return {
                **outcome,
                "result": filtered_result,
                "selector_filter": {
                    "selector": value,
                    "matched": len(matched),
                    "total": len(rows),
                },
            }
        if isinstance(result, dict) and "message" in result:
            # Deduplicated against evidence already visible to the
            # model this request: no local payload to filter, so make
            # the pointer itself carry the filter intent instead of a
            # generic "reuse that evidence" instruction.
            return {
                **outcome,
                "result": {
                    **result,
                    "message": (
                        result["message"]
                        + f" Within that evidence, look at the services "
                        f"table for the row whose description matches "
                        f"'{value}'; do not report it as unavailable "
                        f"without checking that table."
                    ),
                },
            }

    if section == "problems":
        if isinstance(result, list):
            matched = [
                item
                for item in result
                if isinstance(item, dict)
                and needle in str(item.get("description", "")).lower()
            ]
            return {
                **outcome,
                "result": matched,
                "selector_filter": {
                    "selector": value,
                    "matched": len(matched),
                    "total": len(result),
                },
            }
        if isinstance(result, dict) and "message" in result:
            return {
                **outcome,
                "result": {
                    **result,
                    "message": (
                        result["message"] + f" Within that evidence, check whether a "
                        f"service matching '{value}' is present; a "
                        f"service in OK state will not appear in the "
                        f"problems list at all, which does not mean "
                        f"its metric is unavailable."
                    ),
                },
            }

    return outcome


def register_infrastructure_inspection_tools(
    internal_tools: dict[str, Any],
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
    tool_cache: ToolCacheSettings,
    topology_repository: TopologyRepository | None = None,
    linux_proc: LinuxProcService | None = None,
) -> list:
    def _selected_sections(value: str) -> tuple[list[str], list[str]]:
        requested = [
            item.strip().lower()
            for item in str(value or "summary").split(",")
            if item.strip()
        ]
        if not requested:
            requested = ["summary"]
        expanded: list[str] = []
        for item in requested:
            if item == "summary":
                expanded.extend(
                    ["status", "problems", "changes", "downtime", "topology"]
                )
            else:
                expanded.append(item)
        known = {
            "status",
            "problems",
            "changes",
            "downtime",
            "hardware",
            "interfaces",
            "storage",
            "zfs",
            "os",
            "virtualization",
            "diagnostics",
            "logs",
            "topology",
            "configuration",
        }
        return list(dict.fromkeys(item for item in expanded if item in known)), [
            item for item in requested if item != "summary" and item not in known
        ]

    @tool
    async def inspect_infrastructure(
        targets: str = "",
        sections: str = "summary",
        time_range_minutes: int = 60,
        depth: int = 1,
        selector: str = "",
        detail: Literal["summary", "details"] = "summary",
        time_window: Literal["rolling", "today"] = "rolling",
        log_mode: Literal["anomalies", "all"] = "anomalies",
        force_refresh: bool = False,
    ) -> str:
        """Inspect current infrastructure through one capability-oriented interface.

        Targets accepts canonical names, aliases, DNS names, non-loopback IPs or
        MAC addresses. Every target is resolved to its canonical identity before
        source access. Sections is a comma-separated allow-list: status, problems,
        changes, downtime, hardware, interfaces, storage, zfs, os, virtualization,
        diagnostics, logs, topology, configuration; summary is the default
        monitoring-and-topology baseline. The tool selects the suitable read-only
        source internally (Check_MK, topology, stored discovery, Linux, Junos or
        pfSense), returns source provenance per section, and never changes state.

        selector narrows a specific section rather than the whole result: for
        status and problems it is a case-insensitive substring match against the
        Check_MK service description (e.g. "Memory", "Filesystem /"); a service
        currently in OK state will not appear under problems at all regardless of
        selector, so an empty problems match does not mean the metric is
        unavailable, only that it is not currently a problem. For diagnostics it
        selects the Linux/Junos diagnostic name; for logs it is a free-text log
        query; for configuration it is a Junos hierarchy or pfSense config
        section. For zfs it selects summary, datasets, properties, pool_properties,
        snapshots or performance; ordinary words such as datasets, snapshots,
        compression and zpool options map to the corresponding fixed read-only view.
        It has no effect on changes, downtime, hardware, interfaces, storage, os,
        virtualization or topology.
        """
        requested_sections, unknown_sections = _selected_sections(sections)
        requested_sections = _required_inspection_sections(requested_sections)
        effective_selector = _effective_selector(selector, requested_sections)
        bounded_minutes = max(1, min(int(time_range_minutes), 10_080))
        timezone_name = ""
        if time_window == "today":
            timezone_name = str(
                getattr(
                    getattr(linux_proc, "settings", None),
                    "discovery_schedule_timezone",
                    "Asia/Jerusalem",
                )
            )
            try:
                local_now = datetime.now(ZoneInfo(timezone_name))
            except Exception:  # noqa: BLE001 - invalid runtime timezone fallback
                timezone_name = "UTC"
                local_now = datetime.now(UTC)
            local_midnight = local_now.replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            bounded_minutes = max(
                1,
                min(
                    math.ceil((local_now - local_midnight).total_seconds() / 60),
                    10_080,
                ),
            )
        bounded_depth = max(1, min(int(depth), 3))
        arguments = {
            "targets": targets,
            "sections": ",".join(requested_sections),
            "time_range_minutes": bounded_minutes,
            "depth": bounded_depth,
            "selector": selector,
            "detail": detail,
            "time_window": time_window,
            "log_mode": log_mode,
        }

        async def operation() -> object:
            if unknown_sections:
                return {
                    "error": "unsupported_inspection_sections",
                    "unsupported": unknown_sections,
                }
            raw_targets = [
                item.strip() for item in str(targets).split(",") if item.strip()
            ]
            if not raw_targets:
                overview = await invoke_internal_tool(
                    internal_tools, "get_monitoring_summary", {}
                )
                problems = await invoke_internal_tool(
                    internal_tools, "get_problem_hosts", {"limit": 100}
                )
                return {
                    "scope": "infrastructure",
                    "sections": {
                        "monitoring_overview": overview,
                        "problem_hosts": problems,
                    },
                    "coverage": {"complete": True},
                }

            async def inspect_one(requested: str) -> dict[str, Any]:
                topology = await invoke_internal_tool(
                    internal_tools, "get_topology_asset", {"query": requested}
                )
                topology_result = topology.get("result")
                platform = ""
                if isinstance(topology_result, dict):
                    platform = str(
                        topology_result.get("platform", {}).get("family") or ""
                    ).lower()
                canonical, _, identity_error = await resolve_host_locator(
                    topology_repository,
                    requested,
                    backend=(
                        "checkmk"
                        if {"status", "problems", "changes", "downtime"}
                        & set(requested_sections)
                        else "inventory"
                    ),
                )
                if identity_error is not None:
                    return {
                        "requested_target": requested,
                        "error": identity_error,
                        "topology": topology,
                    }
                calls: list[tuple[str, str, dict[str, Any]]] = []
                if "status" in requested_sections:
                    calls.append(("status", "get_host_context", {"host": canonical}))
                if "problems" in requested_sections:
                    calls.append(
                        (
                            "problems",
                            "get_problem_services",
                            {
                                "host": canonical,
                                "hard_state_only": False,
                                "unacknowledged_only": False,
                                "exclude_downtime": False,
                                "limit": 100,
                            },
                        )
                    )
                if "changes" in requested_sections:
                    calls.append(
                        (
                            "changes",
                            "get_recent_state_changes",
                            {
                                "host": canonical,
                                "minutes": bounded_minutes,
                                "problems_only": True,
                                "limit": 100,
                            },
                        )
                    )
                if "downtime" in requested_sections:
                    calls.append(
                        (
                            "downtime",
                            "get_downtime_problems",
                            {"host": canonical, "limit": 100},
                        )
                    )
                if "topology" in requested_sections:
                    calls.append(
                        (
                            "topology",
                            "get_topology_subgraph",
                            {"asset": canonical, "depth": bounded_depth},
                        )
                    )
                inventory_sections = {
                    "hardware": "summary",
                    "interfaces": "network",
                    "storage": "storage",
                    "os": "os",
                    "virtualization": "virtualization",
                }
                for section, inventory_section in inventory_sections.items():
                    if section in requested_sections:
                        output_section = (
                            f"{section}_inventory"
                            if (
                                platform == "linux"
                                and section in {"interfaces", "storage", "os", "virtualization"}
                            )
                            or (
                                platform == "junos"
                                and section in {"interfaces", "storage", "os"}
                            )
                            else section
                        )
                        calls.append(
                            (
                                output_section,
                                "get_hardware_inventory",
                                {"host": canonical, "section": inventory_section},
                            )
                        )
                live_sections: dict[str, tuple[str, dict[str, Any]]] = {}
                if platform == "linux":
                    live_sections = {
                        "os": ("get_linux_system", {"host": canonical}),
                        "interfaces": ("get_linux_interfaces", {"host": canonical}),
                        "storage": ("get_linux_storage", {"host": canonical}),
                        "virtualization": (
                            "get_linux_diagnostics",
                            {"host": canonical, "diagnostic": "virtualization"},
                        ),
                        "zfs": (
                            "get_linux_zfs",
                            {
                                "host": canonical,
                                "view": _zfs_view_from_selector(selector),
                            },
                        ),
                    }
                elif platform == "junos":
                    live_sections = {
                        "os": ("get_junos_system", {"host": canonical}),
                        "interfaces": ("get_junos_interfaces", {"host": canonical}),
                        "storage": (
                            "get_junos_diagnostics",
                            {"host": canonical, "diagnostic": "storage", "selector": ""},
                        ),
                    }
                for section in requested_sections:
                    source = live_sections.get(section)
                    if source is not None:
                        source_name, source_arguments = source
                        calls.append((section, source_name, source_arguments))
                if "zfs" in requested_sections and platform != "linux":
                    calls.append(
                        (
                            "zfs",
                            "get_host_details",
                            {"host": canonical, "section": "zfs"},
                        )
                    )
                if "diagnostics" in requested_sections:
                    if platform == "junos":
                        calls.append(
                            (
                                "diagnostics",
                                "get_junos_diagnostics",
                                {
                                    "host": canonical,
                                    "diagnostic": selector or "environment",
                                    "selector": "",
                                },
                            )
                        )
                    elif platform == "linux":
                        calls.append(
                            (
                                "diagnostics",
                                "get_linux_diagnostics",
                                {
                                    "host": canonical,
                                    "diagnostic": selector or "pressure",
                                },
                            )
                        )
                if "logs" in requested_sections and platform == "linux":
                    calls.append(
                        (
                            "logs",
                            "search_linux_log_anomalies",
                            {
                                "host": canonical,
                                "since_minutes": bounded_minutes,
                                "query": effective_selector,
                                "max_events": 100 if detail == "details" else 50,
                                "include_all": log_mode == "all",
                            },
                        )
                    )
                if "configuration" in requested_sections:
                    if platform == "junos":
                        calls.append(
                            (
                                "configuration",
                                "get_junos_committed_config",
                                {
                                    "host": canonical,
                                    "hierarchy": selector or "system",
                                },
                            )
                        )
                    elif platform == "pfsense":
                        calls.append(
                            (
                                "configuration",
                                "get_pfsense_config",
                                {
                                    "host": canonical,
                                    "section": selector or "summary",
                                },
                            )
                        )
                outcomes = await asyncio.gather(
                    *(
                        invoke_internal_tool(
                            internal_tools,
                            source_name,
                            source_arguments,
                            force_refresh=force_refresh,
                        )
                        for _, source_name, source_arguments in calls
                    )
                )
                live_failures: list[dict[str, str]] = []
                for (section, source_name, _), outcome in zip(calls, outcomes):
                    live_source = live_sections.get(section)
                    if live_source is None or source_name != live_source[0]:
                        continue
                    result = outcome.get("result")
                    error = str(outcome.get("error") or "")
                    if not error and isinstance(result, dict):
                        error = str(result.get("error") or "")
                    if error:
                        live_failures.append(
                            {
                                "section": section,
                                "source_tool": source_name,
                                "error": error,
                            }
                        )
                if effective_selector:
                    outcomes = [
                        (
                            outcome
                            if section == "zfs"
                            else _apply_selector_to_outcome(section, outcome, effective_selector)
                        )
                        for (section, _, _), outcome in zip(calls, outcomes)
                    ]
                return {
                    "requested_target": requested,
                    "canonical_host": canonical,
                    "platform": platform or "unknown",
                    "sections": {
                        section: outcome
                        for (section, _, _), outcome in zip(calls, outcomes)
                    },
                    "available_sections": requested_sections,
                    "topology_identity": topology,
                    "coverage": {
                        "complete": not live_failures,
                        "live_sections": sorted(live_sections),
                        "live_unavailable": live_failures,
                    },
                }

            inspected = await asyncio.gather(
                *(inspect_one(item) for item in raw_targets)
            )
            return {
                "scope": "targets",
                "requested_sections": requested_sections,
                "records": inspected,
                "coverage": {
                    "complete": all(
                        bool(item.get("coverage", {}).get("complete", True))
                        for item in inspected
                    ),
                    "requested_targets": len(raw_targets),
                    "returned_targets": len(inspected),
                    "live_unavailable": [
                        failure
                        for item in inspected
                        for failure in item.get("coverage", {}).get("live_unavailable", [])
                    ],
                },
                "time_window": {
                    "kind": time_window,
                    "minutes": bounded_minutes,
                    "timezone": timezone_name or None,
                },
            }

        return await execute_tool(
            "inspect_infrastructure",
            arguments,
            operation,
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    return [inspect_infrastructure]
