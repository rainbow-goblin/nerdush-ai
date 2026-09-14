from __future__ import annotations

import asyncio
import json
import logging
import math
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

from langchain_core.tools import tool

from nerdush.checkmk import TopologyService
from nerdush.config import (
    DelegationSettings,
    ToolCacheSettings,
    ToolLoggingSettings,
    ToolResultEncoding,
)
from nerdush.discovery.linux_proc_tools import LinuxProcService
from nerdush.discovery.netconf_tools import JuniperNetconfService
from nerdush.discovery.network_probe_tools import NetworkProbeService
from nerdush.discovery.pfsense_config import PfSenseConfigService
from nerdush.discovery.snmp_tools import SnmpInterfaceService
from nerdush.memory import IncidentMemory
from nerdush.models import ModelRegistry
from nerdush.network import NetworkDiscoveryService
from nerdush.routing.evidence_topics import detect_evidence_topics_in_text
from nerdush.tool_runtime import (
    current_tool_state,
)
from nerdush.topology import TopologyRepository
from nerdush.websearch import (
    TavilySearchService,
)

from .checkmk_tools import register_checkmk_tools
from .evidence_reading_tool import register_evidence_reading_tools
from .host_locator import resolve_host_locator
from .infrastructure_query_tool import register_infrastructure_query_tools
from .junos_tools import register_junos_tools
from .linux_tools import register_linux_tools
from .model_consultation_tool import register_model_consultation_tools
from .network_diagnostics_tool import register_network_diagnostics_tools
from .network_discovery_tools import register_network_discovery_tools
from .network_probe_tool import register_network_probe_tools
from .operational_knowledge_tool import register_operational_knowledge_tools
from .pfsense_tools import register_pfsense_tools
from .tool_execution import (
    _content_text,  # noqa: F401 -- re-exported for agent/service.py
    invoke_internal_tool,
)
from .tool_execution import (
    execute_tool as _execute_tool,
)
from .topology_exploration_tool import register_topology_exploration_tools
from .topology_tools import register_topology_tools
from .web_search_tool import register_web_search_tools

if TYPE_CHECKING:
    from nerdush.routing.nlp_router import NlpRouter


logger = logging.getLogger(__name__)

# Source adapters are retained for deterministic runtime evidence, caching and
# provenance. They are deliberately excluded from the model-visible tool catalog.
INTERNAL_RUNTIME_TOOL_NAMES = frozenset(
    {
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
        "discover_network_hosts",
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
        "get_junos_system",
        "get_junos_chassis",
        "get_junos_interfaces",
        "get_junos_diagnostics",
        "get_junos_committed_config",
        "get_linux_system",
        "get_linux_hardware",
        "get_linux_interfaces",
        "get_linux_storage",
        "get_linux_zfs",
        "get_linux_diagnostics",
        "search_linux_log_anomalies",
        "get_pfsense_config",
        "run_network_probe",
    }
)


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
async def _required_inspection_sections(
    requested_sections: list[str],
    *,
    selector: str,
    nlp_router: NlpRouter | None,
) -> list[str]:
    """Add mandatory evidence sections inferred from the original request.

    Runs inside the high-level tool, after the model has chosen the target but
    before any result is returned.  Degrades to the model's own section choice
    when the linguistic backend is unavailable: it can only ever add sections,
    never remove one the model asked for.
    """

    state = current_tool_state()
    text = " ".join((str(selector or ""), str(state.user_text if state else ""))).strip()
    language = str(getattr(state, "detected_language", "xx") or "xx")
    match = await detect_evidence_topics_in_text(nlp_router, language, text)
    expanded = list(requested_sections)
    for section in match.sections:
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


def build_agent_tools(
    topology: TopologyService,
    incidents: IncidentMemory,
    models: ModelRegistry,
    *,
    enable_model_consultation: bool,
    network_discovery: NetworkDiscoveryService | None = None,
    topology_repository: TopologyRepository | None = None,
    juniper_netconf: JuniperNetconfService | None = None,
    snmp_interfaces: SnmpInterfaceService | None = None,
    linux_proc: LinuxProcService | None = None,
    network_probes: NetworkProbeService | None = None,
    pfsense_config: PfSenseConfigService | None = None,
    web_search: TavilySearchService | None = None,
    nlp_router: NlpRouter | None = None,
    tool_logging: ToolLoggingSettings | None = None,
    tool_result_encoding: ToolResultEncoding = "compact",
    tool_cache: ToolCacheSettings | None = None,
    delegation: DelegationSettings | None = None,
) -> list:
    tool_logging = tool_logging or ToolLoggingSettings()
    tool_cache = tool_cache or ToolCacheSettings()

    async def _host_locator(
        host: str, *, backend: Literal["checkmk", "inventory"]
    ) -> tuple[str, str, dict[str, str] | None]:
        """Resolve every non-empty host input to a canonical backend locator.

        Thin wrapper: the real logic lives in host_locator.py now, so it can
        be imported and tested standalone. Kept here as a same-signature
        closure over topology_repository so none of this file's nine call
        sites needed to change.
        """

        return await resolve_host_locator(topology_repository, host, backend=backend)


    checkmk_tools = register_checkmk_tools(
        topology,
        incidents,
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
        tool_cache=tool_cache,
        topology_repository=topology_repository,
    )

    network_discovery_tools = (
        register_network_discovery_tools(
            network_discovery,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
        )
        if network_discovery is not None
        else []
    )

    topology_tools = (
        register_topology_tools(
            topology_repository,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
        )
        if topology_repository is not None
        else []
    )

    junos_tools = (
        register_junos_tools(
            juniper_netconf,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
            tool_cache=tool_cache,
            topology_repository=topology_repository,
            snmp_interfaces=snmp_interfaces,
        )
        if juniper_netconf is not None
        else []
    )

    linux_tools = (
        register_linux_tools(
            linux_proc,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
            tool_cache=tool_cache,
            topology_repository=topology_repository,
        )
        if linux_proc is not None
        else []
    )

    pfsense_tools = (
        register_pfsense_tools(
            pfsense_config,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
            tool_cache=tool_cache,
            topology_repository=topology_repository,
        )
        if pfsense_config is not None
        else []
    )

    network_probe_tools = (
        register_network_probe_tools(
            network_probes,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
            tool_cache=tool_cache,
        )
        if network_probes is not None
        else []
    )

    result = list(checkmk_tools)
    result.extend(network_discovery_tools)
    result.extend(topology_tools)
    result.extend(junos_tools)
    result.extend(linux_tools)
    result.extend(pfsense_tools)
    result.extend(network_probe_tools)

    model_consultation_tools = register_model_consultation_tools(
        models,
        enable_model_consultation=enable_model_consultation,
        delegation=delegation,
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
    )
    result.extend(model_consultation_tools)

    internal_tools = {item.name: item for item in result}

    async def _invoke_internal(
        name: str,
        arguments: dict[str, Any],
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        return await invoke_internal_tool(
            internal_tools, name, arguments, force_refresh=force_refresh
        )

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
        requested_sections = await _required_inspection_sections(
            requested_sections,
            selector=selector,
            nlp_router=nlp_router,
        )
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
                overview = await _invoke_internal("get_monitoring_summary", {})
                problems = await _invoke_internal("get_problem_hosts", {"limit": 100})
                return {
                    "scope": "infrastructure",
                    "sections": {
                        "monitoring_overview": overview,
                        "problem_hosts": problems,
                    },
                    "coverage": {"complete": True},
                }

            async def inspect_one(requested: str) -> dict[str, Any]:
                topology = await _invoke_internal(
                    "get_topology_asset", {"query": requested}
                )
                topology_result = topology.get("result")
                platform = ""
                if isinstance(topology_result, dict):
                    platform = str(
                        topology_result.get("platform", {}).get("family") or ""
                    ).lower()
                canonical, _, identity_error = await _host_locator(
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
                                "query": selector,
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
                        _invoke_internal(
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
                if selector:
                    outcomes = [
                        (
                            outcome
                            if section == "zfs"
                            else _apply_selector_to_outcome(section, outcome, selector)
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

        return await _execute_tool(
            "inspect_infrastructure",
            arguments,
            operation,
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    infrastructure_query_tools = register_infrastructure_query_tools(
        topology,
        internal_tools,
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
    )

    topology_exploration_tools = register_topology_exploration_tools(
        internal_tools,
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
    )
    network_diagnostics_tools = register_network_diagnostics_tools(
        internal_tools,
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
        tool_cache=tool_cache,
    )
    web_search_tools = register_web_search_tools(
        web_search,
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
        tool_cache=tool_cache,
    )
    evidence_reading_tools = register_evidence_reading_tools(
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
    )

    result.extend(
        [
            inspect_infrastructure,
        ]
    )
    result.extend(infrastructure_query_tools)
    result.extend(topology_exploration_tools)
    result.extend(network_diagnostics_tools)
    result.extend(evidence_reading_tools)
    result.extend(web_search_tools)
    result.extend(
        register_operational_knowledge_tools(
            internal_tools,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
        )
    )
    return result
