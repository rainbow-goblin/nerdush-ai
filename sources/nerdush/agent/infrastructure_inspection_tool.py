"""Public infrastructure inspection facade backed by Host Passports.

The answering model requests semantic sections. The target's complete
host-card/v1 contract translates those sections into stable data paths, and
CollectorRegistry selects the internal runtime collector. Unsupported paths
remain explicit gaps; this facade has no second platform-to-tool dispatch map.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from langchain_core.tools import tool

from nerdush.config import ToolCacheSettings, ToolLoggingSettings, ToolResultEncoding
from nerdush.discovery.linux_proc_tools import LinuxProcService
from nerdush.routing.evidence_topics import log_domain_anchor_terms
from nerdush.tool_runtime import current_tool_state
from nerdush.topology import TopologyRepository
from nerdush.topology.card import (
    build_host_passport,
    passport_inspection_data_paths,
    passport_model_interfaces,
)

from .context_broker import (
    CollectorCall,
    CollectorRegistry,
    InformationRequest,
    RequestUnderstanding,
    today_window_minutes,
)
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
    if (
        "logs" in requested_sections
        and selector.strip().casefold() in _LOG_DOMAIN_TERMS
    ):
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
            if selected in {
                "summary",
                "datasets",
                "properties",
                "pool_properties",
                "snapshots",
                "performance",
            }:
                return selected
    text = raw.casefold()
    if any(word in text for word in ("snapshot", "снимк")):
        return "snapshots"
    if any(word in text for word in ("performance", "iostat", "arc", "производител")):
        return "performance"
    if any(
        word in text
        for word in (
            "zpool",
            "pool option",
            "pool setting",
            "параметр пула",
            "настройк пула",
        )
    ):
        return "pool_properties"
    if any(
        word in text
        for word in (
            "property",
            "option",
            "setting",
            "compression",
            "recordsize",
            "свойств",
            "компрес",
        )
    ):
        return "properties"
    if any(
        word in text
        for word in ("dataset", "filesystem", "datasets", "датасет", "файлов")
    ):
        return "datasets"
    return "summary"


def _diagnostic_choice(selector: str) -> tuple[str, dict[str, Any]]:
    """Optional structured diagnostic plus exact resource, never a command."""
    raw = str(selector or "").strip()
    if not raw.startswith("{"):
        return raw, {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return raw, {}
    if not isinstance(value, dict):
        return raw, {}
    diagnostic = str(value.get("diagnostic") or "").strip()
    parameters = {
        key: item
        for key in ("selector", "table", "interface", "pool", "offset", "limit", "root", "cursor")
        if (item := value.get(key)) is not None
    }
    return diagnostic, parameters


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


# Register infrastructure inspection tools.
# The public tool closures are bound here; calls cross the shared execution boundary for
# cache, evidence, and logging behavior.
def register_infrastructure_inspection_tools(
    internal_tools: dict[str, Any],
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
    tool_cache: ToolCacheSettings,
    topology_repository: TopologyRepository | None = None,
    linux_proc: LinuxProcService | None = None,
    evidence_source_priority: Sequence[str] = ("redis", "checkmk", "snmp_netconf", "ssh"),
) -> list:
    collector_registry = CollectorRegistry(source_priority=evidence_source_priority)

    # Produce selected sections for the agent's evidence workflow.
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
        offset: int = 0,
        limit: int = 100,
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
        selects the Linux/Junos diagnostic name, or JSON with diagnostic and
        an exact selector/interface when a NETCONF operation requires one; for logs it is a free-text log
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
            bounded_minutes, timezone_name = today_window_minutes(timezone_name)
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
            "offset": max(0, int(offset)),
            "limit": max(1, min(int(limit), 500)),
        }

        # Produce operation for the agent's evidence workflow.
        # The tool translates validated arguments into read-only collector calls and
        # returns a structured evidence result.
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
                # A fleet hardware request must never silently become a
                # monitoring-only overview. Read a compact, paginated view.
                fleet_sections = {"hardware", "os", "virtualization", "storage"}
                original_summary = str(sections or "summary").strip().lower() == "summary"
                unsupported = set(requested_sections) - fleet_sections - {
                    "status", "problems"
                }
                if unsupported and not original_summary:
                    return {
                        "error": "fleet_sections_require_targets",
                        "sections": sorted(unsupported),
                        "supported_fleet_sections": sorted(fleet_sections | {"status", "problems"}),
                    }
                inventory_fields = [
                    field
                    for section, names in (
                        ("hardware", ("vendor", "model", "memory_mb", "processor_vcpus", "storage_devices")),
                        ("storage", ("storage_devices",)),
                    )
                    if section in requested_sections
                    for field in names
                ]
                sections_payload: dict[str, Any] = {}
                if fleet_sections.intersection(requested_sections):
                    sections_payload["inventory"] = await invoke_internal_tool(
                        internal_tools,
                        "get_network_inventory",
                        {
                            "view": "summary",
                            "fields": ",".join(dict.fromkeys(inventory_fields)),
                            "offset": max(0, int(offset)),
                            "limit": max(1, min(int(limit), 500)),
                        },
                    )
                if original_summary or "status" in requested_sections:
                    sections_payload["monitoring_overview"] = await invoke_internal_tool(
                        internal_tools, "get_monitoring_summary", {}
                    )
                if original_summary or "problems" in requested_sections:
                    sections_payload["problem_hosts"] = await invoke_internal_tool(
                        internal_tools, "get_problem_hosts", {"limit": 100}
                    )
                inventory_result = sections_payload.get("inventory", {}).get("result", {})
                inventory_coverage = (
                    inventory_result.get("coverage", {})
                    if isinstance(inventory_result, Mapping)
                    else {}
                )
                return {
                    "scope": "infrastructure",
                    "requested_sections": requested_sections,
                    "sections": sections_payload,
                    "coverage": {
                        "complete": all(
                            not outcome.get("error")
                            and not (
                                isinstance(outcome.get("result"), Mapping)
                                and outcome["result"].get("error")
                            )
                            for outcome in sections_payload.values()
                        ) and (not inventory_fields or inventory_coverage.get("complete", False)),
                        "next_offset": inventory_result.get("next_offset")
                        if isinstance(inventory_result, Mapping) else None,
                        "requested_fields_complete": inventory_coverage.get("requested_fields_complete")
                        if inventory_fields else None,
                    },
                }

            # Produce inspect one for the agent's evidence workflow.
            # The tool translates validated arguments into read-only collector calls and
            # returns a structured evidence result.
            async def inspect_one(requested: str) -> dict[str, Any]:
                topology = await invoke_internal_tool(
                    internal_tools, "get_topology_asset", {"query": requested}
                )
                topology_result = topology.get("result")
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

                passport: Mapping[str, Any] | None = None
                passport_loader = getattr(topology_repository, "host_card", None)
                if callable(passport_loader):
                    try:
                        loaded = await passport_loader(canonical)
                    except Exception:  # noqa: BLE001 - gap is returned below
                        loaded = None
                    if isinstance(loaded, Mapping):
                        passport = loaded
                if passport is None:
                    summary = (
                        topology_result if isinstance(topology_result, Mapping) else {}
                    )
                    platform_summary = summary.get("platform")
                    platform = (
                        str(platform_summary.get("family") or "")
                        if isinstance(platform_summary, Mapping)
                        else ""
                    )
                    collection = summary.get("collection")
                    sources = (
                        list(collection.get("sources") or [])
                        if isinstance(collection, Mapping)
                        else []
                    )
                    passport = build_host_passport(
                        {
                            "id": summary.get("id") or f"host:{canonical}",
                            "type": "host",
                            "name": canonical,
                            "aliases": list(summary.get("aliases") or []),
                            "sources": sources,
                            "attributes": {
                                "canonical_name": canonical,
                                "checkmk_labels": {"cmk/os_family": platform}
                                if platform
                                else {},
                            },
                        }
                    )

                platform = str(passport.get("platform_family") or "unknown").lower()
                calls: list[tuple[str, CollectorCall, bool]] = []
                gaps: dict[str, dict[str, Any]] = {}

                # Add request.
                def add_request(
                    output_section: str,
                    request: InformationRequest,
                    *,
                    live: bool = False,
                ) -> None:
                    understanding = RequestUnderstanding(
                        request_type="infrastructure_query",
                        objective=f"Inspect {output_section} for {canonical}",
                        seed_entities=[canonical],
                        information_needed=[request],
                        confidence=1.0,
                    )
                    planned = collector_registry.plan(understanding, host_card=passport)
                    if not planned:
                        gaps[output_section] = {
                            "status": "not_available",
                            "reason": "passport_has_no_collection_contract",
                            "data_paths": list(request.data_paths),
                        }
                        return
                    for index, planned_call in enumerate(planned, start=1):
                        label = (
                            output_section
                            if index == 1
                            else f"{output_section}_{index}"
                        )
                        calls.append((label, planned_call, live))

                monitoring_requests = {
                    "status": InformationRequest(
                        target=canonical,
                        information_kind="current_state",
                    ),
                    "problems": InformationRequest(
                        target=canonical,
                        information_kind="service_health",
                        parameters={
                            "hard_state_only": False,
                            "unacknowledged_only": False,
                            "exclude_downtime": False,
                            "limit": 100,
                        },
                    ),
                    "changes": InformationRequest(
                        target=canonical,
                        information_kind="state_history",
                        parameters={
                            "minutes": bounded_minutes,
                            "problems_only": True,
                            "limit": 100,
                        },
                    ),
                    "downtime": InformationRequest(
                        target=canonical,
                        information_kind="downtime",
                        parameters={"limit": 100},
                    ),
                }
                for section, request in monitoring_requests.items():
                    if section in requested_sections:
                        add_request(section, request)

                if "topology" in requested_sections:
                    add_request(
                        "topology",
                        InformationRequest(
                            target=canonical,
                            information_kind="topology_neighborhood",
                            parameters={"depth": bounded_depth},
                            data_paths=["topology.subgraph"],
                        ),
                        live=True,
                    )
                    neighbor_paths = passport_inspection_data_paths(passport, "topology")
                    if neighbor_paths:
                        add_request(
                            "topology_neighbors",
                            InformationRequest(
                                target=canonical,
                                information_kind="dynamic_data",
                                data_paths=neighbor_paths,
                            ),
                            live=True,
                        )

                inspection = passport_model_interfaces(passport).get("inspection", {})
                section_contracts = (
                    inspection.get("sections", {})
                    if isinstance(inspection, Mapping)
                    else {}
                )
                mandatory_paths = (
                    current_tool_state().evidence_data_paths
                    if current_tool_state() is not None
                    else ()
                )

                # Produce live paths for the agent's evidence workflow.
                def live_paths(section: str, preferred: str = "") -> list[str]:
                    capability = (
                        section_contracts.get(section, {})
                        if isinstance(section_contracts, Mapping)
                        else {}
                    )
                    available = [
                        str(item)
                        for item in (
                            capability.get("data_paths", ())
                            if isinstance(capability, Mapping)
                            else ()
                        )
                    ]
                    required = [
                        actual
                        for requested_path in mandatory_paths
                        for actual in available
                        if collector_registry.data_path_matches(
                            str(requested_path), actual
                        )
                    ]
                    if required:
                        return list(dict.fromkeys(required))
                    return passport_inspection_data_paths(
                        passport, section, selector=preferred
                    )

                inventory_sections = {
                    "hardware": "summary",
                    "interfaces": "network",
                    "storage": "storage",
                    "os": "os",
                    "virtualization": "virtualization",
                }
                for section, inventory_section in inventory_sections.items():
                    if section not in requested_sections:
                        continue
                    paths = live_paths(section)
                    add_request(
                        f"{section}_inventory" if paths else section,
                        InformationRequest(
                            target=canonical,
                            information_kind="hardware",
                            parameters={"section": inventory_section},
                        ),
                    )
                    if paths:
                        add_request(
                            section,
                            InformationRequest(
                                target=canonical,
                                information_kind="dynamic_data",
                                data_paths=paths,
                            ),
                            live=True,
                        )

                variable_sections = {
                    "zfs": _zfs_view_from_selector(selector),
                    "diagnostics": _diagnostic_choice(selector)[0],
                    "logs": "all" if log_mode == "all" else "",
                    "configuration": selector,
                }
                for section, preferred in variable_sections.items():
                    if section not in requested_sections:
                        continue
                    paths = live_paths(section, preferred)
                    if not paths:
                        gaps[section] = {
                            "status": "not_available",
                            "reason": "passport_has_no_collection_contract",
                            "data_paths": [],
                        }
                        continue
                    parameters: dict[str, Any] = {}
                    if section == "logs":
                        parameters = {
                            "since_minutes": bounded_minutes,
                            "query": effective_selector,
                            "max_events": 100 if detail == "details" else 50,
                            "include_all": (
                                log_mode == "all" or "logs.system.lines" in paths
                            ),
                            "time_window": time_window,
                        }
                    elif section == "diagnostics":
                        _, parameters = _diagnostic_choice(selector)
                        if any(path.endswith(".interface_detail") for path in paths):
                            if "interface" not in parameters and "selector" in parameters:
                                parameters["interface"] = parameters.pop("selector")
                    add_request(
                        section,
                        InformationRequest(
                            target=canonical,
                            information_kind=(
                                "logs" if section == "logs" else "dynamic_data"
                            ),
                            parameters=parameters,
                            data_paths=paths,
                        ),
                        live=True,
                    )

                # Invoke planned.
                async def invoke_planned(call: CollectorCall) -> dict[str, Any]:
                    if call.name not in internal_tools:
                        return {
                            "error": "collector_not_installed",
                            "collector": call.name,
                        }
                    return await invoke_internal_tool(
                        internal_tools,
                        call.name,
                        call.arguments,
                        force_refresh=force_refresh,
                    )

                # Respect the same configured source barriers as plan_context.
                # Explicit live sections still run, but only after retained
                # inventory and earlier tiers have completed. Each call runs
                # exactly once; there is no retry or re-planning loop here.
                outcomes: list[dict[str, Any] | None] = [None] * len(calls)
                for tier in (*collector_registry.source_priority, "unranked"):
                    indexed = [
                        (index, call)
                        for index, (_, call, _) in enumerate(calls)
                        if (call.source_tier or "unranked") == tier
                    ]
                    if indexed:
                        results = await asyncio.gather(*(
                            invoke_planned(call) for _, call in indexed
                        ))
                        for (index, _), result in zip(indexed, results, strict=True):
                            outcomes[index] = result
                outcomes = [result or {"error": "collector_not_installed"} for result in outcomes]
                live_failures: list[dict[str, str]] = []
                section_failures: list[dict[str, str]] = []
                partial_sections: list[dict[str, str]] = []
                live_sections = {section for section, _, is_live in calls if is_live}
                for (section, call, is_live), outcome in zip(calls, outcomes):
                    result = outcome.get("result")
                    error = str(outcome.get("error") or "")
                    if not error and isinstance(result, Mapping):
                        error = str(result.get("error") or "")
                    if error:
                        failure = {
                            "section": section,
                            "source_tool": call.name,
                            "error": error,
                        }
                        section_failures.append(failure)
                        if is_live:
                            live_failures.append(failure)
                    elif isinstance(result, Mapping):
                        source_coverage = result.get("coverage")
                        source_data = result.get("data")
                        if (
                            isinstance(source_coverage, Mapping)
                            and source_coverage.get("complete") is False
                        ) or (
                            isinstance(source_data, Mapping)
                            and source_data.get("truncated") is True
                        ):
                            partial_sections.append({
                                "section": section,
                                "source_tool": call.name,
                                "reason": (
                                    "collector_data_truncated"
                                    if isinstance(source_data, Mapping)
                                    and source_data.get("truncated") is True
                                    else "collector_reported_partial_coverage"
                                ),
                            })
                for section, gap in gaps.items():
                    if section in requested_sections:
                        failure = {
                            "section": section,
                            "source_tool": "",
                            "error": str(gap["reason"]),
                        }
                        section_failures.append(failure)
                        live_failures.append(failure)
                if effective_selector:
                    outcomes = [
                        (
                            outcome
                            if section == "zfs"
                            else _apply_selector_to_outcome(
                                section, outcome, effective_selector
                            )
                        )
                        for (section, _, _), outcome in zip(calls, outcomes)
                    ]
                sections_payload = dict(gaps)
                sections_payload.update(
                    {
                        section: {
                            **outcome,
                            **({"data_path": call.data_path} if call.data_path else {}),
                        }
                        for (section, call, _), outcome in zip(calls, outcomes)
                    }
                )
                return {
                    "requested_target": requested,
                    "canonical_host": canonical,
                    "platform": platform,
                    "sections": sections_payload,
                    "available_sections": requested_sections,
                    "topology_identity": topology,
                    "coverage": {
                        "complete": not section_failures and not partial_sections,
                        "live_sections": sorted(live_sections),
                        "live_unavailable": live_failures,
                        "section_unavailable": section_failures,
                        "section_partial": partial_sections,
                        "passport_schema": passport.get("schema"),
                    },
                }

            concurrency = getattr(
                getattr(topology_repository, "settings", None),
                "bulk_inspection_concurrency", 4,
            )
            semaphore = asyncio.Semaphore(max(1, int(concurrency)))

            # Produce inspect bounded for the agent's evidence workflow.
            async def inspect_bounded(target: str) -> dict[str, Any]:
                async with semaphore:
                    return await inspect_one(target)

            inspected = await asyncio.gather(
                *(inspect_bounded(item) for item in raw_targets)
            )
            return {
                "scope": "targets",
                "requested_sections": requested_sections,
                "records": inspected,
                "coverage": {
                    "complete": all(
                        bool(item.get("coverage", {}).get("complete", False))
                        and not item.get("error")
                        for item in inspected
                    ),
                    "requested_targets": len(raw_targets),
                    "returned_targets": len(inspected),
                    "live_unavailable": [
                        failure
                        for item in inspected
                        for failure in item.get("coverage", {}).get(
                            "live_unavailable", []
                        )
                    ],
                    "section_unavailable": [
                        failure
                        for item in inspected
                        for failure in item.get("coverage", {}).get(
                            "section_unavailable", []
                        )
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
