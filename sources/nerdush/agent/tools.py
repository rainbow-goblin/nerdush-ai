from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import tool
from nerdush.checkmk import TopologyService
from nerdush.agent.context_broker import split_evidence_payload
from nerdush.config import (
    DelegationSettings,
    ToolCacheSettings,
    ToolLoggingSettings,
    ToolResultEncoding,
)
from nerdush.discovery.linux_proc_tools import LinuxProcService
from nerdush.discovery.netconf_tools import JuniperNetconfService
from nerdush.discovery.snmp_tools import SnmpInterfaceService
from nerdush.discovery.network_probe_tools import NetworkProbeService
from nerdush.discovery.pfsense_config import PfSenseConfigService
from nerdush.evidence import EvidenceRef, EvidenceResolver, PathRegistry, SourceResult
from nerdush.memory import IncidentMemory
from nerdush.models import ModelRegistry
from nerdush.network import NetworkDiscoveryService
from nerdush.observability import current_request_id, redact_log_content
from nerdush.tool_runtime import (
    argument_fingerprint,
    current_origin,
    current_tool_state,
    delegation_is_mandatory,
    entry_age_seconds,
    entry_is_fresh,
    evidence_may_reach_model,
    internal_tool_scope,
    is_internal_tool_call,
    loggable_arguments,
    lookup_entry,
    mark_evidence_parts_loaded,
    mark_visible,
    record_call,
    remember_entry,
    reserve_model_tool_call,
)
from nerdush.tool_serialization import (
    DEFAULT_MAX_MODEL_RESULT_CHARS,
    serialize_tool_result,
)
from nerdush.topology import TopologyRepository
from nerdush.websearch import (
    TavilyConfigurationError,
    TavilySearchError,
    TavilySearchService,
)

from .delegation import (
    contains_hidden_reasoning,
    delegation_baseline_arguments,
    delegation_requires_live_evidence,
    explicit_delegation_level,
    extract_host_candidate,
)
from .progress import ProgressEvent, emit_graph_progress
from .resilience import classify_failure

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


_EVIDENCE_ID_RE = re.compile(r"(?<![A-Za-z0-9_])E\d+(?![A-Za-z0-9_])", re.IGNORECASE)
_DELEGATION_LEVEL_RE = re.compile(r"^E[234]$")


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


# These are data requirements, not tool hints for the model.  They ensure that
# a high-level inspection cannot answer "not available" from a static card
# without first attempting the relevant bounded live provider.
_MANDATORY_INSPECTION_HINTS: dict[str, tuple[str, ...]] = {
    "zfs": (
        "zfs", "zpool", "dataset", "datasets", "snapshot", "snapshots",
        "arc", "l2arc", "compression", "recordsize", "dedup", "датасет", "снимк",
    ),
    "logs": ("syslog", "journal", "journalctl", "dmesg", "log line", "лог", "журнал"),
    "interfaces": (
        "interface", "interfaces", "packet loss", "link", "nic", "ethernet",
        "network interface", "интерфейс", "потер", "линк",
    ),
    "storage": (
        "disk", "disks", "diskspace", "filesystem", "mount", "raid", "lvm", "smart",
        "storage", "диск", "место", "файлов", "раздел",
    ),
    "os": ("uptime", "kernel", "operating system", "версия ядра", "аптайм"),
    "virtualization": ("virtualization", "hypervisor", "kvm", "vmware", "виртуализац"),
}


def _required_inspection_sections(
    requested_sections: list[str],
    *,
    selector: str,
) -> list[str]:
    """Add mandatory evidence sections inferred from the original request.

    This is intentionally deterministic and runs inside the high-level tool,
    after the model has chosen the target but before any result is returned.
    """

    state = current_tool_state()
    text = " ".join((str(selector or ""), str(state.user_text if state else ""))).casefold()
    expanded = list(requested_sections)
    for section, hints in _MANDATORY_INSPECTION_HINTS.items():
        if section not in expanded and any(hint in text for hint in hints):
            expanded.append(section)
    return expanded


def _origin_exposes_evidence(origin: str) -> bool:
    return origin in {"agent", "runtime-evidence"}


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _tool_progress_started(name: str, arguments: dict[str, Any]) -> None:
    """Expose the real inner tool phase without arguments or result content."""

    state = current_tool_state()
    request_id = state.request_id if state is not None else current_request_id()
    if not request_id:
        return
    current = 0
    if state is not None:
        state.progress_active_tools += 1
        current = state.progress_completed_tools + state.progress_active_tools
    if name == "consult_model":
        level = str(arguments.get("level", "")).strip().upper()
        emit_graph_progress(
            ProgressEvent.create(
                request_id=request_id,
                phase="delegating",
                node="tool",
                detail=level if _DELEGATION_LEVEL_RE.fullmatch(level) else "",
            )
        )
        return
    emit_graph_progress(
        ProgressEvent.create(
            request_id=request_id,
            phase="collecting_evidence",
            node="tool",
            current=current,
        )
    )


def _tool_progress_completed(name: str, arguments: dict[str, Any]) -> None:
    """Close one inner phase and return the surface to response generation."""

    state = current_tool_state()
    request_id = state.request_id if state is not None else current_request_id()
    if not request_id:
        return
    if state is not None:
        state.progress_active_tools = max(0, state.progress_active_tools - 1)
        state.progress_completed_tools += 1
    phase = "delegating" if name == "consult_model" else "collecting_evidence"
    level = str(arguments.get("level", "")).strip().upper()
    emit_graph_progress(
        ProgressEvent.create(
            request_id=request_id,
            phase=phase,
            status="completed",
            node="tool",
            detail=(
                level
                if phase == "delegating" and _DELEGATION_LEVEL_RE.fullmatch(level)
                else ""
            ),
            current=(state.progress_completed_tools if state is not None else 0),
        )
    )
    if state is None or state.progress_active_tools == 0:
        emit_graph_progress(
            ProgressEvent.create(
                request_id=request_id,
                phase="generating_response",
                node="tool_agent",
            )
        )


def _requested_evidence_ids(value: str) -> list[str]:
    result: list[str] = []
    for match in _EVIDENCE_ID_RE.finditer(str(value)):
        evidence_id = match.group(0).upper()
        if evidence_id not in result:
            result.append(evidence_id)
    return result


def _deterministic_evidence_bundle(
    evidence_ids: str,
    *,
    max_chars: int,
) -> tuple[str, list[str], list[str]]:
    """Resolve evidence IDs against the request-local store.

    The primary model's free-form evidence argument is deliberately not used as
    infrastructure evidence. If no IDs are supplied, all current non-delegation
    entries are selected in collection order for runtime-enforced escalation.
    """

    state = current_tool_state()
    entries = [
        entry
        for entry in (state.entries.values() if state is not None else [])
        if entry.name != "consult_model" and entry.visible_to_model
    ]
    by_id = {entry.evidence_id.upper(): entry for entry in entries}
    requested = _requested_evidence_ids(evidence_ids)
    selected_ids = requested or [entry.evidence_id for entry in entries]
    unknown = [item for item in selected_ids if item.upper() not in by_id]
    if unknown:
        return "", [], unknown

    blocks: list[str] = []
    used: list[str] = []
    remaining = max_chars
    for evidence_id in selected_ids:
        entry = by_id[evidence_id.upper()]
        block = "\n".join(
            [
                f"[{entry.evidence_id}] tool={entry.name}",
                "arguments="
                + json.dumps(
                    entry.arguments,
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ),
                "result=",
                entry.payload,
            ]
        )
        separator = "\n\n" if blocks else ""
        available = remaining - len(separator)
        if available <= 0:
            break
        blocks.append(separator + block[:available])
        used.append(entry.evidence_id)
        remaining -= len(separator) + min(len(block), available)
        if len(block) > available:
            break
    return "".join(blocks), used, []


async def _execute_tool(
    name: str,
    arguments: dict[str, Any],
    operation: Callable[[], object | Awaitable[object]],
    settings: ToolLoggingSettings,
    result_encoding: ToolResultEncoding,
    *,
    cache_enabled: bool = True,
    cache_freshness_seconds: float | None = None,
    force_refresh: bool = False,
) -> str:
    start = time.monotonic()
    origin = current_origin()
    fingerprint = argument_fingerprint(name, arguments)
    logged_arguments = loggable_arguments(
        arguments,
        content_enabled=settings.content,
    )
    allowed, budget_error = reserve_model_tool_call(
        name,
        arguments,
        max_calls=None,
        max_identical_calls=None,
    )
    _tool_progress_started(name, arguments)

    if settings.enabled:
        logger.info(
            "TOOL_START %s",
            _json(
                {
                    "name": name,
                    "request_id": current_request_id(),
                    "origin": origin,
                    "arguments": logged_arguments,
                    "argument_fingerprint": fingerprint,
                    "force_refresh": force_refresh,
                }
            ),
        )

    cached = lookup_entry(name, arguments) if cache_enabled else None
    cached_age_seconds = entry_age_seconds(cached) if cached is not None else None
    cache_bypass_reason: str | None = None
    if cached is not None:
        if force_refresh:
            cache_bypass_reason = "force_refresh"
        elif not entry_is_fresh(cached, cache_freshness_seconds):
            cache_bypass_reason = "stale"

    if allowed and cached is not None and cache_bypass_reason is None:
        # If the model has already seen the exact payload in this request, return
        # only a stable reference. If a speculative prefetch was not injected due
        # to the actual payload budget, replay the cached full payload once.
        returned_reference = bool(cached.visible_to_model)
        if returned_reference:
            payload = _json(
                {
                    "cache_hit": True,
                    "evidence_id": cached.evidence_id,
                    "message": (
                        "Exact fresh tool result already supplied earlier in this request; "
                        "reuse that evidence instead of requesting it again."
                    ),
                }
            )
        else:
            payload = cached.payload
            if _origin_exposes_evidence(origin):
                mark_visible(name, arguments)

        duration_ms = round((time.monotonic() - start) * 1000)
        record_call(
            name=name,
            arguments=arguments,
            evidence_id=cached.evidence_id,
            cache_hit=True,
            returned_reference=returned_reference,
            result_chars=cached.payload_chars,
            baseline_result_chars=cached.baseline_chars,
            duration_ms=duration_ms,
        )
        if settings.enabled:
            logger.info(
                "TOOL_END %s",
                _json(
                    {
                        "name": name,
                        "request_id": current_request_id(),
                        "origin": origin,
                        "duration_ms": duration_ms,
                        "arguments": logged_arguments,
                        "argument_fingerprint": fingerprint,
                        "force_refresh": force_refresh,
                        "evidence_id": cached.evidence_id,
                        "cache_hit": True,
                        "cache_return": "reference"
                        if returned_reference
                        else "full_replay",
                        "cache_age_seconds": round(cached_age_seconds or 0.0, 3),
                        "cache_freshness_seconds": cache_freshness_seconds,
                        "fetched_at": cached.fetched_at,
                        "result_chars": len(payload),
                        "cached_result_chars": cached.payload_chars,
                        "baseline_result_chars": cached.baseline_chars,
                        "result_encoding": "cache-ref"
                        if returned_reference
                        else cached.encoding,
                    }
                ),
            )
        _tool_progress_completed(name, arguments)
        return payload

    try:
        if not allowed:
            result = {
                "error": budget_error,
                "tool": name,
                "stop_tool_calls": True,
                "message": (
                    "The model-visible tool budget is exhausted. Use the evidence "
                    "already returned and produce the best bounded final answer now."
                ),
            }
        else:
            pending = operation()
            result = await pending if inspect.isawaitable(pending) else pending
    except Exception as exc:
        if settings.enabled:
            logger.exception(
                "TOOL_ERROR %s",
                _json(
                    {
                        "name": name,
                        "request_id": current_request_id(),
                        "origin": origin,
                        "arguments": logged_arguments,
                        "argument_fingerprint": fingerprint,
                        "force_refresh": force_refresh,
                    }
                ),
            )
        # Tool failures are evidence failures, not model failures. Returning a
        # bounded envelope keeps the current agent turn alive and prevents each
        # fallback model from repeating the same failing operation.
        disposition = classify_failure(exc, component="tool")
        result = {
            "error": "tool_execution_failed",
            "tool": name,
            "error_type": type(exc).__name__,
            "retryable": disposition.retryable,
        }

    serialized = serialize_tool_result(
        result,
        mode=result_encoding,
        max_model_chars=(
            DEFAULT_MAX_MODEL_RESULT_CHARS
            if evidence_may_reach_model() and not is_internal_tool_call()
            else None
        ),
    )
    payload = serialized.payload
    entry = remember_entry(
        name=name,
        arguments=arguments,
        payload=payload,
        payload_chars=serialized.payload_chars,
        baseline_chars=serialized.baseline_chars,
        encoding=serialized.encoding,
        visible_to_model=_origin_exposes_evidence(origin),
        replace_existing=(cached is not None),
    )
    evidence_id = entry.evidence_id if entry is not None else ""
    duration_ms = round((time.monotonic() - start) * 1000)
    record_call(
        name=name,
        arguments=arguments,
        evidence_id=evidence_id,
        cache_hit=False,
        returned_reference=False,
        result_chars=serialized.payload_chars,
        baseline_result_chars=serialized.baseline_chars,
        duration_ms=duration_ms,
    )

    if settings.enabled:
        event: dict[str, Any] = {
            "name": name,
            "request_id": current_request_id(),
            "origin": origin,
            "duration_ms": duration_ms,
            "arguments": logged_arguments,
            "argument_fingerprint": fingerprint,
            "force_refresh": force_refresh,
            "evidence_id": evidence_id,
            "cache_hit": False,
            "cache_bypass_reason": cache_bypass_reason,
            "replaced_evidence_id": cached.evidence_id if cached is not None else None,
            "cached_age_seconds": (
                round(cached_age_seconds, 3) if cached_age_seconds is not None else None
            ),
            "cache_freshness_seconds": cache_freshness_seconds,
            "fetched_at": entry.fetched_at if entry is not None else time.time(),
            "result_chars": serialized.payload_chars,
            "baseline_result_chars": serialized.baseline_chars,
            "chars_saved": serialized.chars_saved,
            "result_encoding": serialized.encoding,
        }
        if serialized.baseline_chars:
            event["size_ratio"] = round(
                serialized.payload_chars / serialized.baseline_chars,
                3,
            )
        if settings.content:
            event["result"] = redact_log_content(
                payload,
                settings.max_content_chars,
            )
        logger.info("TOOL_END %s", _json(event))
    _tool_progress_completed(name, arguments)
    return payload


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
        """Resolve every non-empty host input to a canonical backend locator."""

        requested = str(host or "").strip()
        if not requested or topology_repository is None:
            return requested, requested, None
        resolved = await topology_repository.resolve_host_identity(requested)
        if resolved.get("status") != "verified":
            return (
                "",
                "",
                {
                    "error": str(resolved.get("error") or "host_identity_not_found"),
                    "query": requested,
                },
            )
        canonical = str(resolved.get("canonical_name") or "").strip()
        locators = resolved.get("locators")
        locators = locators if isinstance(locators, dict) else {}
        locator = str(locators.get(f"{backend}_host") or "").strip()
        if not locator:
            return (
                "",
                "",
                {
                    "error": f"{backend}_locator_unavailable",
                    "canonical_host": canonical,
                },
            )
        return canonical, locator, None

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

    async def _canonical_checkmk_arguments(
        arguments: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, str] | None]:
        """Replace an optional Check_MK host selector with its canonical name."""

        selected = str(arguments.get("host") or "").strip()
        if not selected:
            return arguments, None
        canonical, _, error = await _host_locator(selected, backend="checkmk")
        if error is not None:
            return arguments, error
        return {**arguments, "host": canonical}, None

    @tool
    async def get_monitoring_summary(force_refresh: bool = False) -> str:
        """Get live Check_MK host/service counts by state. Use when high-level counts themselves answer or materially frame an overview. Do not use as a mandatory first step before detailed diagnosis; for broad diagnosis call the relevant problem/change/downtime tools directly in one parallel batch. Set force_refresh=true only to bypass still-fresh request-local evidence when a deliberate re-check is required."""
        return await _execute_tool(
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
        return await _execute_tool(
            "get_critical_services",
            arguments,
            lambda: identity_error or topology.critical_services(**arguments),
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
        return await _execute_tool(
            "get_problem_hosts",
            arguments,
            lambda: identity_error or topology.problem_hosts(**arguments),
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def get_problem_services(
        host: str = "",
        hard_state_only: bool = False,
        unacknowledged_only: bool = False,
        exclude_downtime: bool = False,
        limit: int = 100,
        force_refresh: bool = False,
    ) -> str:
        """Get current WARN, CRIT, and UNKNOWN Check_MK services, optionally restricted to one exact host. Set force_refresh=true only when a deliberate re-check of current state is required. Prefer this broad service-problem view for general diagnosis; use get_critical_services only when a distinct actionable CRIT subset is needed, and get_service_context for selected full metrics."""
        arguments = {
            "host": host,
            "hard_state_only": hard_state_only,
            "unacknowledged_only": unacknowledged_only,
            "exclude_downtime": exclude_downtime,
            "limit": limit,
        }
        arguments, identity_error = await _canonical_checkmk_arguments(arguments)
        return await _execute_tool(
            "get_problem_services",
            arguments,
            lambda: identity_error or topology.problem_services(**arguments),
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
        return await _execute_tool(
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
        return await _execute_tool(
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
        return await _execute_tool(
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
        return await _execute_tool(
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
        canonical, checkmk_host, error = await _host_locator(host, backend="checkmk")
        arguments = {"host": canonical or host}
        return await _execute_tool(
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
        return await _execute_tool(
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

        async def operation() -> object:
            matches = await incidents.search(
                query_text=query,
                host=host,
                service=service,
                limit=bounded_limit,
            )
            return [match.as_dict() for match in matches]

        return await _execute_tool(
            "search_confirmed_incidents",
            arguments,
            operation,
            tool_logging,
            tool_result_encoding,
        )

    if network_discovery is not None:

        @tool
        async def discover_network_hosts(
            network_id: str = "", force_refresh: bool = False
        ) -> str:
            """Discover ICMP-reachable IPv4 hosts with fping in configured allow-listed networks. Use the Redis-cached result until its discovery TTL expires; an expired or missing cache is rescanned automatically. network_id must be a configured network id; empty or 'all' means all configured networks. Set force_refresh=true only for an explicit deliberate rescan."""
            arguments = {"network_id": network_id}
            return await _execute_tool(
                "discover_network_hosts",
                arguments,
                lambda: network_discovery.discover(
                    network_id=network_id, force_refresh=force_refresh
                ),
                tool_logging,
                tool_result_encoding,
                cache_enabled=False,
                force_refresh=force_refresh,
            )

    if topology_repository is not None:

        @tool
        async def resolve_host_identity(query: str, from_text: bool = False) -> str:
            """Resolve one explicit host identity to its canonical Check_MK name. query may be an exact Check_MK name, internal hostname, DNS name, non-loopback IPv4 address (with optional CIDR prefix), or MAC address. The resolver verifies all known source-attributed identities in the canonical topology and fails closed on absent or ambiguous matches. Use this before any single-host tool when the user did not provide an exact canonical name."""
            arguments = {"query": query, "from_text": bool(from_text)}
            return await _execute_tool(
                "resolve_host_identity",
                arguments,
                lambda: (
                    topology_repository.resolve_host_identity_from_text(query)
                    if from_text
                    else topology_repository.resolve_host_identity(query)
                ),
                tool_logging,
                tool_result_encoding,
            )

        @tool
        async def get_topology_asset(query: str) -> str:
            """Resolve one host, service, interface or external asset from the current topology. Host results use the normalized compact summary and point to detail tools instead of embedding large raw inventories. Use exact names, aliases, IP addresses or canonical IDs. Returns no result when the name is ambiguous."""
            arguments = {"query": query}
            return await _execute_tool(
                "get_topology_asset",
                arguments,
                lambda: topology_repository.resolve_asset_compact(query),
                tool_logging,
                tool_result_encoding,
            )

        @tool
        async def search_topology_assets(
            query: str, node_type: str = "", limit: int = 20
        ) -> str:
            """Search the compiled infrastructure topology by name, alias, IP or ID. Host matches use the normalized compact summary. node_type may be host, service, interface, external, group or storage_endpoint."""
            bounded = max(1, min(int(limit), 100))
            arguments = {"query": query, "node_type": node_type, "limit": bounded}
            types = [node_type] if node_type else []
            return await _execute_tool(
                "search_topology_assets",
                arguments,
                lambda: topology_repository.search_compact(
                    query, node_types=types, limit=bounded
                ),
                tool_logging,
                tool_result_encoding,
            )

        @tool
        async def get_topology_subgraph(
            asset: str,
            depth: int = 1,
            relations: str = "",
        ) -> str:
            """Get a bounded compact neighborhood around one topology asset. Host nodes contain summaries and detail-tool bookmarks, not raw interface or LLDP arrays. relations is an optional comma-separated allow-list. LLDP connected_to and Check_MK reachability_parent are structural, not causal evidence."""
            bounded_depth = max(1, min(int(depth), 3))
            arguments = {"asset": asset, "depth": bounded_depth, "relations": relations}

            async def operation() -> object:
                node = await topology_repository.resolve_asset(asset)
                if not node:
                    return {"error": "asset_not_found_or_ambiguous", "query": asset}
                allowed = [
                    item.strip() for item in relations.split(",") if item.strip()
                ]
                return await topology_repository.get_subgraph_compact(
                    str(node["id"]), depth=bounded_depth, relations=allowed
                )

            return await _execute_tool(
                "get_topology_subgraph",
                arguments,
                operation,
                tool_logging,
                tool_result_encoding,
            )

        @tool
        async def get_topology_blast_radius(asset: str, depth: int = 3) -> str:
            """Get reverse causal dependents for an asset. Traverses only explicit causal relations; Check_MK parents and LLDP links are deliberately excluded."""
            bounded_depth = max(1, min(int(depth), 3))
            arguments = {"asset": asset, "depth": bounded_depth}

            async def operation() -> object:
                node = await topology_repository.resolve_asset(asset)
                if not node:
                    return {"error": "asset_not_found_or_ambiguous", "query": asset}
                return await topology_repository.get_blast_radius_compact(
                    str(node["id"]), depth=bounded_depth
                )

            return await _execute_tool(
                "get_topology_blast_radius",
                arguments,
                operation,
                tool_logging,
                tool_result_encoding,
            )

        @tool
        async def get_unaccounted_hosts(limit: int = 100) -> str:
            """List compact host summaries discovered by network, LLDP or Ansible sources but absent from Check_MK. They are classified unmonitored and require separate review."""
            bounded = max(1, min(int(limit), 500))
            arguments = {"limit": bounded}
            return await _execute_tool(
                "get_unaccounted_hosts",
                arguments,
                lambda: topology_repository.get_unaccounted_compact(bounded),
                tool_logging,
                tool_result_encoding,
            )

        @tool
        async def list_hardware_inventory(limit: int = 500) -> str:
            """List hosts whose complete sanitized hardware facts were retained from the latest full discovery, including source, timestamp and fact count. Use this to measure hardware coverage before making network-wide inventory claims."""
            bounded = max(1, min(int(limit), 500))
            arguments = {"limit": bounded}
            return await _execute_tool(
                "list_hardware_inventory",
                arguments,
                lambda: topology_repository.list_hardware_inventory(bounded),
                tool_logging,
                tool_result_encoding,
            )

        @tool
        async def get_hardware_inventory(
            host: str,
            section: Literal[
                "summary",
                "identity",
                "cpu",
                "memory",
                "storage",
                "network",
                "os",
                "virtualization",
                "all",
            ] = "summary",
            fact: str = "",
        ) -> str:
            """Read hardware facts retained by the latest full discovery for one exact host. Sections provide focused access; section=all returns the complete sanitized Ansible setup or NETCONF payload and may be large. Set fact to one exact Ansible fact key for efficient arbitrary field access. This is stored discovery evidence, not a new connection to the host."""
            arguments = {"host": host, "section": section, "fact": fact}
            return await _execute_tool(
                "get_hardware_inventory",
                arguments,
                lambda: topology_repository.get_hardware_inventory(
                    host, section=section, fact=fact
                ),
                tool_logging,
                tool_result_encoding,
            )

        @tool
        async def query_hardware_inventory(
            paths: str,
            hosts: str = "",
            offset: int = 0,
            limit: int = 50,
        ) -> str:
            """Select identical hardware facts across multiple hosts or the entire infrastructure. Use this for comparative/list questions when the desired fields are known, such as every server model, CPU count, RAM size, disk model/serial, or NIC attributes. paths is a comma-separated list of Ansible fact paths and supports * wildcards, for example: ansible_product_*, ansible_processor_*, ansible_devices.*.model, ansible_devices.*.serial. hosts is an optional comma-separated list of exact host names; leave it empty for all inventoried hosts. Results are paginated with offset/limit; follow next_offset until null when the user requests all infrastructure. Do not use this to locate an unknown value such as an arbitrary MAC—use search_infrastructure_inventory instead."""
            bounded_offset = max(0, int(offset))
            bounded_limit = max(1, min(int(limit), 500))
            arguments = {
                "paths": paths,
                "hosts": hosts,
                "offset": bounded_offset,
                "limit": bounded_limit,
            }
            return await _execute_tool(
                "query_hardware_inventory",
                arguments,
                lambda: topology_repository.query_hardware_inventory(**arguments),
                tool_logging,
                tool_result_encoding,
            )

        @tool
        async def search_infrastructure_inventory(
            query: str,
            host: str = "",
            include_hardware: bool = True,
            include_topology: bool = True,
            limit: int = 100,
        ) -> str:
            """Find an unknown value or identifier anywhere in retained hardware facts and canonical topology. Use this for MAC addresses, IP addresses, serial numbers, WWN, disk models, NIC names, PCI identifiers, host aliases, interface descriptions, or any text when the fact path is not known. MAC matching ignores common separators. host optionally restricts the search to one exact host and its topology interfaces. Returned matches include source, asset/host, exact path and scalar value. Increase limit only when necessary; if truncated=true, narrow the query or host. For known fields across many hosts use query_hardware_inventory instead."""
            bounded_limit = max(1, min(int(limit), 500))
            arguments = {
                "query": query,
                "host": host,
                "include_hardware": include_hardware,
                "include_topology": include_topology,
                "limit": bounded_limit,
            }
            return await _execute_tool(
                "search_infrastructure_inventory",
                arguments,
                lambda: topology_repository.search_infrastructure_inventory(
                    **arguments
                ),
                tool_logging,
                tool_result_encoding,
            )

        @tool
        async def get_network_inventory(
            hosts: str = "",
            include_dependencies: bool = False,
            offset: int = 0,
            limit: int = 500,
            view: Literal["summary", "details"] = "summary",
        ) -> str:
            """Return an inventory view with explicit coverage.

            The default summary covers every selected canonical host using only
            canonical name, primary IP, OS, asset kind, virtualization and
            monitoring fields. It is the correct tool for requests such as
            "show servers" or "full server list". Use details only for a bounded
            host set when raw NIC, route, DNS and topology facts are required.
            Details are cursor-paginated; summary pagination is used only when
            more than 500 selected hosts exist. Dependencies are off by default
            because they are orthogonal to a server list.
            """
            bounded_offset = max(0, int(offset))
            bounded_limit = max(1, min(int(limit), 500))
            arguments = {
                "hosts": hosts,
                "include_dependencies": include_dependencies,
                "offset": bounded_offset,
                "limit": bounded_limit,
                "view": view,
            }
            return await _execute_tool(
                "get_network_inventory",
                arguments,
                lambda: topology_repository.get_network_inventory(**arguments),
                tool_logging,
                tool_result_encoding,
            )

        @tool
        async def get_host_details(
            host: str,
            section: Literal[
                "system",
                "hardware",
                "interfaces",
                "storage",
                "services",
                "processes",
                "events",
            ],
        ) -> str:
            """Reserved read-only detail provider for Linux, Windows, FreeBSD and otherwise unsupported hosts. This is intentionally a typed placeholder: it returns a not_implemented reminder until a cached platform collector is added. Junos compact summaries point to the existing get_junos_* tools instead."""
            arguments = {"host": host, "section": section}

            async def operation() -> object:
                node = await topology_repository.resolve_asset_compact(host)
                if not node or node.get("type") != "host":
                    return {
                        "status": "not_found",
                        "host": host,
                        "section": section,
                    }
                family = str(node.get("platform", {}).get("family") or "unknown")
                return {
                    "status": "not_implemented",
                    "tool": "get_host_details",
                    "host": node.get("name"),
                    "platform_family": family,
                    "section": section,
                    "message": (
                        "Reserved bookmark only: implement the cached read-only "
                        f"{family} provider for section '{section}'."
                    ),
                }

            return await _execute_tool(
                "get_host_details",
                arguments,
                operation,
                tool_logging,
                tool_result_encoding,
                cache_enabled=False,
            )

        @tool
        async def get_topology_changes() -> str:
            """Compare the current canonical topology with the previous retained generation."""
            return await _execute_tool(
                "get_topology_changes",
                {},
                topology_repository.diff_previous_compact,
                tool_logging,
                tool_result_encoding,
            )

    if juniper_netconf is not None:

        @tool
        async def get_junos_system(host: str, force_refresh: bool = False) -> str:
            """Get read-only live Junos system identity/version information for one exact generated-inventory host. Results are Redis-cached across requests. force_refresh bypasses data cache but never the per-device safety cooldown."""
            canonical, inventory_host, identity_error = await _host_locator(
                host, backend="inventory"
            )
            arguments = {"host": canonical or host, "operation": "system"}
            return await _execute_tool(
                "get_junos_system",
                arguments,
                lambda: (
                    identity_error
                    or juniper_netconf.query(
                        inventory_host, "system", force_refresh=force_refresh
                    )
                ),
                tool_logging,
                tool_result_encoding,
                cache_enabled=tool_cache.enabled,
                cache_freshness_seconds=tool_cache.live_freshness_seconds,
                force_refresh=force_refresh,
            )

        @tool
        async def get_junos_chassis(host: str, force_refresh: bool = False) -> str:
            """Get read-only Junos chassis hardware inventory, including installed components and serial numbers. Uses a long-lived Redis cache; force_refresh cannot bypass the device cooldown."""
            canonical, inventory_host, identity_error = await _host_locator(
                host, backend="inventory"
            )
            arguments = {"host": canonical or host, "operation": "chassis"}
            return await _execute_tool(
                "get_junos_chassis",
                arguments,
                lambda: (
                    identity_error
                    or juniper_netconf.query(
                        inventory_host, "chassis", force_refresh=force_refresh
                    )
                ),
                tool_logging,
                tool_result_encoding,
                cache_enabled=tool_cache.enabled,
                cache_freshness_seconds=tool_cache.live_freshness_seconds,
                force_refresh=force_refresh,
            )

        @tool
        async def get_junos_interfaces(
            host: str,
            interface: str = "",
            detail: bool = False,
            force_refresh: bool = False,
        ) -> str:
            """Get read-only Junos interface state. Empty interface returns a bounded terse overview. detail=true requires one exact interface and returns its detailed state. Results are cached and rate-limited per device."""
            if detail and not interface.strip():
                return _json({"error": "detail_requires_exact_interface", "host": host})
            operation = "interface_detail" if detail else "interfaces"
            canonical, inventory_host, identity_error = await _host_locator(
                host, backend="inventory"
            )
            arguments = {
                "host": canonical or host,
                "operation": operation,
                "selector": interface,
            }
            async def query_interfaces() -> dict[str, Any]:
                if identity_error:
                    return identity_error
                result = await juniper_netconf.query(
                    inventory_host, operation, selector=interface, force_refresh=force_refresh
                )
                if (
                    operation == "interfaces"
                    and snmp_interfaces is not None
                    and result.get("error") in {"netconf_host_busy", "netconf_transport_error"}
                    and topology_repository is not None
                ):
                    identity = await topology_repository.resolve_host_identity(canonical or host)
                    locators = identity.get("locators") if isinstance(identity, dict) else {}
                    address = locators.get("address") if isinstance(locators, dict) else None
                    if address:
                        return await snmp_interfaces.query_interfaces(
                            host=canonical or host, address=str(address),
                            fallback_from=str(result["error"]),
                        )
                return result

            return await _execute_tool(
                "get_junos_interfaces",
                arguments,
                query_interfaces,
                tool_logging,
                tool_result_encoding,
                cache_enabled=tool_cache.enabled,
                cache_freshness_seconds=tool_cache.live_freshness_seconds,
                force_refresh=force_refresh,
            )

        @tool
        async def get_junos_diagnostics(
            host: str,
            diagnostic: Literal[
                "alarms",
                "environment",
                "routing_engine",
                "storage",
                "interface_optics",
                "lldp",
                "lacp",
                "bgp_summary",
                "bgp_neighbor",
                "ospf_neighbors",
                "isis_adjacencies",
                "route",
                "route_summary",
                "arp",
                "mac_table",
                "vlans",
            ],
            selector: str = "",
            table: str = "inet.0",
            force_refresh: bool = False,
        ) -> str:
            """Run one allow-listed read-only Junos diagnostic. Health operations cover alarms, chassis environment, routing-engine load/memory and storage. Protocol operations cover LLDP, LACP, BGP, OSPF, IS-IS, route summary and VLANs. selector is an exact interface for optics/LACP/optional LLDP, neighbor IP for BGP, destination prefix for route, IP for ARP, or exact MAC for mac_table. Large unfiltered route, ARP and MAC tables are prohibited. Redis cache, single-flight and per-device cooldown always apply."""
            canonical, inventory_host, identity_error = await _host_locator(
                host, backend="inventory"
            )
            arguments = {
                "host": canonical or host,
                "operation": diagnostic,
                "selector": selector,
                "table": table,
            }
            return await _execute_tool(
                "get_junos_diagnostics",
                arguments,
                lambda: (
                    identity_error
                    or juniper_netconf.query(
                        inventory_host,
                        diagnostic,
                        selector=selector,
                        table=table,
                        force_refresh=force_refresh,
                    )
                ),
                tool_logging,
                tool_result_encoding,
                cache_enabled=tool_cache.enabled,
                cache_freshness_seconds=tool_cache.live_freshness_seconds,
                force_refresh=force_refresh,
            )

        @tool
        async def get_junos_committed_config(
            host: str,
            hierarchy: Literal[
                "chassis",
                "ethernet-switching-options",
                "interfaces",
                "policy-options",
                "protocols",
                "routing-instances",
                "routing-options",
                "snmp",
                "switch-options",
                "system",
                "vlans",
            ],
            force_refresh: bool = False,
        ) -> str:
            """Get one allow-listed hierarchy from the committed Junos configuration in display-set form. Candidate configuration and write operations are inaccessible. Credentials, communities and key material are redacted before caching or model exposure."""
            canonical, inventory_host, identity_error = await _host_locator(
                host, backend="inventory"
            )
            arguments = {
                "host": canonical or host,
                "operation": "config",
                "selector": hierarchy,
            }
            return await _execute_tool(
                "get_junos_committed_config",
                arguments,
                lambda: (
                    identity_error
                    or juniper_netconf.query(
                        inventory_host,
                        "config",
                        selector=hierarchy,
                        force_refresh=force_refresh,
                    )
                ),
                tool_logging,
                tool_result_encoding,
                cache_enabled=tool_cache.enabled,
                cache_freshness_seconds=tool_cache.live_freshness_seconds,
                force_refresh=force_refresh,
            )

    if linux_proc is not None:

        @tool
        async def get_linux_system(host: str, force_refresh: bool = False) -> str:
            """Get bounded read-only Linux identity, kernel, uptime, load and boot information from allow-listed /proc and /sys files. The exact generated-inventory host is required. Redis cache, single-flight and per-host cooldown always apply."""
            arguments = {"host": host, "operation": "system"}
            return await _execute_tool(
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
            return await _execute_tool(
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
            return await _execute_tool(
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
            return await _execute_tool(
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
            return await _execute_tool(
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
            return await _execute_tool(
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
            return await _execute_tool(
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

    if pfsense_config is not None:

        @tool
        async def get_pfsense_config(
            host: str,
            section: Literal[
                "summary",
                "system",
                "interfaces",
                "gateways",
                "static_routes",
                "virtual_ips",
                "high_availability",
                "dns",
                "ntp",
                "haproxy",
                "firewall",
                "nat",
                "aliases",
                "packages",
                "certificates",
                "dependencies",
            ],
            selector: str = "",
            force_refresh: bool = False,
        ) -> str:
            """Get one normalized secret-free section of the cached pfSense configuration. Hosts must be in the generated [pfsense] inventory group. The collector reads only /cf/conf/config.xml over direct OpenSSH, stores no raw XML, and reuses the parsed snapshot until an explicit refresh or discovery detects a changed SHA-256 digest. selector applies a bounded textual filter inside the selected section."""
            canonical, inventory_host, identity_error = await _host_locator(
                host, backend="inventory"
            )
            arguments = {
                "host": canonical or host,
                "section": section,
                "selector": selector,
            }
            return await _execute_tool(
                "get_pfsense_config",
                arguments,
                lambda: (
                    identity_error
                    or pfsense_config.query(
                        inventory_host,
                        section,
                        selector=selector,
                        force_refresh=force_refresh,
                    )
                ),
                tool_logging,
                tool_result_encoding,
                cache_enabled=tool_cache.enabled,
                cache_freshness_seconds=tool_cache.live_freshness_seconds,
                force_refresh=force_refresh,
            )

    if network_probes is not None:

        @tool
        async def run_network_probe(
            target: str,
            probe: Literal["ping", "mtr", "tracepath", "tcp", "http", "tls", "dns"],
            source: str = "monitoring",
            port: int = 0,
            path: str = "/",
            scheme: Literal["http", "https"] = "https",
            count: int = 4,
            force_refresh: bool = False,
        ) -> str:
            """Run one cached bounded network-path probe from monitoring or an exact Linux inventory host. Targets must remain inside configured discovery networks/DNS suffixes and TCP ports are allow-listed. Rate limits apply even with force_refresh."""
            arguments = {
                "target": target,
                "probe": probe,
                "source": source,
                "port": port,
                "path": path,
                "scheme": scheme,
                "count": count,
            }
            return await _execute_tool(
                "run_network_probe",
                arguments,
                lambda: network_probes.query(
                    target,
                    probe,
                    source=source,
                    port=port,
                    path=path,
                    scheme=scheme,
                    count=count,
                    force_refresh=force_refresh,
                ),
                tool_logging,
                tool_result_encoding,
                cache_enabled=tool_cache.enabled,
                cache_freshness_seconds=tool_cache.live_freshness_seconds,
                force_refresh=force_refresh,
            )

    result = [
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
    if network_discovery is not None:
        result.append(discover_network_hosts)
    if topology_repository is not None:
        result.extend(
            [
                resolve_host_identity,
                get_topology_asset,
                search_topology_assets,
                get_topology_subgraph,
                get_topology_blast_radius,
                get_unaccounted_hosts,
                get_topology_changes,
                get_host_details,
                list_hardware_inventory,
                get_hardware_inventory,
                query_hardware_inventory,
                search_infrastructure_inventory,
                get_network_inventory,
            ]
        )
    if juniper_netconf is not None:
        result.extend(
            [
                get_junos_system,
                get_junos_chassis,
                get_junos_interfaces,
                get_junos_diagnostics,
                get_junos_committed_config,
            ]
        )
    if linux_proc is not None:
        result.extend(
            [
                get_linux_system,
                get_linux_hardware,
                get_linux_interfaces,
                get_linux_storage,
                get_linux_zfs,
                get_linux_diagnostics,
                search_linux_log_anomalies,
            ]
        )
    if pfsense_config is not None:
        result.append(get_pfsense_config)
    if network_probes is not None:
        result.append(run_network_probe)

    delegation = delegation or DelegationSettings()
    if enable_model_consultation and delegation.enabled:

        @tool(return_direct=True)
        async def consult_model(
            level: str,
            task: str,
            evidence: str = "",
            evidence_ids: str = "",
            action_evidence: dict[str, Any] | list[Any] | None = None,
        ) -> str:
            """Delegate the final user-facing analysis to one allowed stronger model.

            Use only after collecting the relevant live evidence. The delegated
            model receives a bounded evidence bundle and its answer is returned
            directly to the user; do not ask it to execute tools or treat its
            reasoning as infrastructure evidence. Use E2 for difficult analysis,
            E3 for complex RCA or conflicting evidence, and E4 only for an
            exceptional unresolved case.
            """
            normalized_level = str(level).strip().upper()
            origin = current_origin()
            if action_evidence is not None and origin != "action-dsl":
                return _json(
                    {
                        "delegated_final": False,
                        "error": "action_evidence_not_permitted",
                    }
                )
            if action_evidence is not None and not isinstance(
                action_evidence, (dict, list)
            ):
                return _json(
                    {
                        "delegated_final": False,
                        "error": "invalid_action_evidence",
                    }
                )
            arguments = {
                "level": normalized_level,
                "task": task,
                "evidence": evidence,
                "evidence_ids": evidence_ids,
                "action_evidence": action_evidence,
            }

            async def operation() -> object:
                if (
                    not normalized_level.startswith("E")
                    or not normalized_level[1:].isdigit()
                ):
                    return {
                        "delegated_final": False,
                        "error": "invalid_delegation_level",
                        "level": normalized_level,
                    }
                level_number = int(normalized_level[1:])
                if level_number > delegation.max_level:
                    return {
                        "delegated_final": False,
                        "error": "delegation_level_not_allowed",
                        "max_level": delegation.max_level,
                    }
                level_settings = delegation.levels.get(normalized_level)
                if level_settings is None:
                    return {
                        "delegated_final": False,
                        "error": "delegation_level_not_configured",
                    }

                state = current_tool_state()
                previous_calls = 0
                if state is not None:
                    previous_calls = sum(
                        call.name == "consult_model" for call in state.calls
                    )
                explicit_level = (
                    explicit_delegation_level(state.user_text)
                    if state is not None
                    else None
                )
                evidence_call_count = sum(
                    entry.name != "consult_model" and entry.visible_to_model
                    for entry in (state.entries.values() if state is not None else [])
                )
                if action_evidence is not None:
                    evidence_call_count += 1
                original_request = state.user_text if state is not None else ""
                if delegation_requires_live_evidence(original_request):
                    baseline_host = extract_host_candidate(original_request)
                    if not baseline_host:
                        return {
                            "delegated_final": False,
                            "error": "insufficient_evidence_for_delegation",
                            "reason": "host_not_identified",
                            "level": normalized_level,
                        }
                    baseline = delegation_baseline_arguments(baseline_host)

                    def has_current_host_evidence(
                        name: str,
                        required_arguments: dict,
                    ) -> bool:
                        required_host = str(required_arguments.get("host", "")).strip()
                        state = current_tool_state()
                        entries = state.entries.values() if state is not None else ()
                        return any(
                            entry.name == name
                            and entry.visible_to_model
                            and (
                                not required_host
                                or str(entry.arguments.get("host", "")).strip()
                                == required_host
                            )
                            for entry in entries
                        )

                    missing_baseline = [
                        name
                        for name, required_arguments in baseline.items()
                        if not has_current_host_evidence(name, required_arguments)
                    ]
                    if missing_baseline:
                        return {
                            "delegated_final": False,
                            "error": "insufficient_evidence_for_delegation",
                            "reason": "baseline_incomplete",
                            "level": normalized_level,
                            "host": baseline_host,
                            "missing_tools": missing_baseline,
                        }
                if (
                    not delegation_is_mandatory()
                    and explicit_level != normalized_level
                    and evidence_call_count < level_settings.min_evidence_calls
                ):
                    return {
                        "delegated_final": False,
                        "error": "insufficient_evidence_for_delegation_level",
                        "level": normalized_level,
                        "required_evidence_calls": level_settings.min_evidence_calls,
                        "actual_evidence_calls": evidence_call_count,
                    }
                if (
                    previous_calls >= delegation.max_calls_per_request
                    and not delegation_is_mandatory()
                ):
                    return {
                        "delegated_final": False,
                        "error": "delegation_call_limit_reached",
                        "level": normalized_level,
                    }

                allowed = set(models.consultation_profiles())
                candidates = [name for name in level_settings.models if name in allowed]
                if not candidates:
                    return {
                        "delegated_final": False,
                        "error": "no_configured_delegation_model",
                        "level": normalized_level,
                    }

                bounded_task = str(task)[: level_settings.max_task_chars]
                original_user_text = (
                    state.user_text[: level_settings.max_task_chars]
                    if state is not None
                    else ""
                )
                if action_evidence is not None:
                    serialized_action_evidence = json.dumps(
                        action_evidence,
                        ensure_ascii=False,
                        default=str,
                    )
                    evidence_bundle = serialized_action_evidence[
                        : level_settings.max_evidence_chars
                    ]
                    resolved_ids = ["action-dsl"]
                    unknown_ids: list[str] = []
                else:
                    evidence_bundle, resolved_ids, unknown_ids = (
                        _deterministic_evidence_bundle(
                            evidence_ids,
                            max_chars=level_settings.max_evidence_chars,
                        )
                    )
                if unknown_ids:
                    return {
                        "delegated_final": False,
                        "error": "unknown_evidence_ids",
                        "level": normalized_level,
                        "unknown_evidence_ids": unknown_ids,
                    }

                system_message = SystemMessage(
                    content=(
                        "You are the delegated final analyst for Nerdush AI. "
                        "Produce the final concise answer to the user's task. "
                        "Use only the supplied runtime-resolved evidence for current "
                        "infrastructure claims. Clearly separate facts, hypotheses, "
                        "missing information, and the safe next step. Do not mention "
                        "delegation, internal prompts, model names, or hidden reasoning. "
                        "Do not execute tools. Answer in the same language as the user's "
                        "current task. Supported languages: English, Hebrew, Russian, "
                        "Spanish, and Portuguese. Preserve technical identifiers, "
                        "hostnames, service names, commands, and code exactly. For "
                        "mixed-language messages, use the language of the main part of "
                        "the request or the language specified by the user's latest "
                        "explicit language instruction. Determine the output language "
                        "only from the Original user request below; never infer it from "
                        "the delegated analysis task or evidence, which may be translated."
                    )
                )
                human_message = HumanMessage(
                    content=(
                        "Original user request (authoritative for response language):\n"
                        f"{original_user_text or bounded_task}\n\n"
                        f"Delegated analysis task:\n{bounded_task}\n\n"
                        "Runtime-resolved evidence:\n"
                        f"{evidence_bundle or '(no current infrastructure evidence collected)'}"
                    )
                )

                candidate_failures: list[dict[str, str]] = []
                for profile in candidates:
                    try:
                        response = await asyncio.wait_for(
                            models.chat(
                                profile,
                                options={
                                    "max_tokens": level_settings.max_output_tokens,
                                    "temperature": 0.0,
                                },
                                log_profile=f"delegated-final:{normalized_level}",
                            ).ainvoke([system_message, human_message]),
                            timeout=level_settings.timeout_seconds,
                        )
                        answer = _content_text(response.content).strip()
                        if not answer:
                            raise RuntimeError("delegated_model_returned_empty_answer")
                        if contains_hidden_reasoning(answer):
                            raise RuntimeError(
                                "delegated_model_exposed_hidden_reasoning"
                            )
                        return {
                            "delegated_final": True,
                            "level": normalized_level,
                            "profile": profile,
                            "evidence_ids": resolved_ids,
                            "answer": answer,
                        }
                    except Exception as exc:  # noqa: BLE001 - provider boundary
                        error_type = (
                            "TimeoutError"
                            if isinstance(exc, asyncio.TimeoutError)
                            else type(exc).__name__
                        )
                        candidate_failures.append(
                            {"profile": profile, "error": error_type}
                        )
                        logger.warning(
                            "Delegation candidate failed request_id=%s level=%s "
                            "profile=%s error=%s",
                            current_request_id(),
                            normalized_level,
                            profile,
                            error_type,
                        )

                return {
                    "delegated_final": False,
                    "error": "delegation_candidates_failed",
                    "level": normalized_level,
                    "attempts": candidate_failures,
                }

            return await _execute_tool(
                "consult_model",
                arguments,
                operation,
                tool_logging,
                tool_result_encoding,
                cache_enabled=False,
            )

        result.append(consult_model)

    internal_tools = {item.name: item for item in result}

    async def _invoke_internal(
        name: str,
        arguments: dict[str, Any],
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        selected = internal_tools.get(name)
        if selected is None:
            return {"source_tool": name, "error": "source_not_available"}
        call_arguments = dict(arguments)
        if force_refresh and name in {
            "get_host_context",
            "get_problem_services",
            "get_recent_state_changes",
            "get_downtime_problems",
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
            "discover_network_hosts",
        }:
            call_arguments["force_refresh"] = True
        try:
            with internal_tool_scope():
                raw = await selected.ainvoke(call_arguments)
            try:
                payload: object = json.loads(_content_text(raw))
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = _content_text(raw)
            entry = lookup_entry(name, call_arguments)
            if (
                entry is not None
                and isinstance(payload, dict)
                and payload.get("cache_hit") is True
                and payload.get("evidence_id") == entry.evidence_id
            ):
                try:
                    payload = json.loads(entry.payload)
                except (TypeError, ValueError, json.JSONDecodeError):
                    payload = entry.payload
            outcome: dict[str, Any] = {"source_tool": name, "result": payload}
            if entry is not None:
                outcome["evidence"] = {
                    "evidence_id": entry.evidence_id,
                    "source": entry.source,
                    "observed_at": datetime.fromtimestamp(
                        entry.fetched_at,
                        tz=UTC,
                    )
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "payload_hash": entry.payload_hash,
                }
            return outcome
        except Exception as exc:  # noqa: BLE001 - capability boundary
            return {
                "source_tool": name,
                "error": "source_execution_failed",
                "error_type": type(exc).__name__,
            }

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
        requested_sections = _required_inspection_sections(
            requested_sections,
            selector=selector,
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

    registry = PathRegistry()

    async def _fetch_projection_source(
        source: str,
        section: str,
        target: str,
    ) -> SourceResult:
        if (source, section) != ("checkmk_livestatus", "host_services"):
            return SourceResult(
                source=source,
                section=section,
                error="source_not_available",
            )
        outcome = await _invoke_internal("get_host_context", {"host": target})
        evidence = outcome.get("evidence")
        provenance: tuple[EvidenceRef, ...] = ()
        if isinstance(evidence, dict) and evidence.get("evidence_id"):
            provenance = (
                EvidenceRef(
                    evidence_id=str(evidence["evidence_id"]),
                    source=str(evidence.get("source") or source),
                    observed_at=str(evidence.get("observed_at") or ""),
                    payload_hash=str(evidence.get("payload_hash") or ""),
                ),
            )
        payload = outcome.get("result")
        source_error = str(outcome.get("error") or "")
        if not source_error and isinstance(payload, dict) and payload.get("error"):
            source_error = str(payload["error"])
        return SourceResult(
            source=source,
            section=section,
            payload=payload,
            provenance=provenance,
            error=source_error,
        )

    evidence_resolver = EvidenceResolver(
        _fetch_projection_source,
        registry=registry,
    )

    @tool
    async def query_infrastructure(
        operation: Literal[
            "list",
            "search",
            "fields",
            "compare",
            "evidence",
            "fleet_evidence",
            "changes",
            "monitoring_overview",
            "group",
        ],
        targets: str | list[str] = "",
        query: str = "",
        fields: str = "",
        view: Literal["summary", "details"] = "summary",
        include_dependencies: bool = False,
        limit: int = 500,
        offset: int = 0,
    ) -> str:
        """Query, filter or compare retained infrastructure data across sources.

        Use list for complete compact asset coverage, search for an unknown
        identifier such as an IP/MAC/serial, fields for allow-listed fact-path
        selection, compare for retained facts across named targets, evidence for
        registered live Check_MK paths across named targets, fleet_evidence for
        the same symmetric paths across every monitored canonical host, changes for topology
        generations, monitoring_overview for live fleet counts, and group for one
        allow-listed monitoring selector supplied in query.
        Results are bounded and always include coverage/truncation information.
        """
        target_text = (
            ",".join(str(item).strip() for item in targets if str(item).strip())
            if isinstance(targets, list)
            else str(targets)
        )
        bounded_limit = max(1, min(int(limit), 500))
        bounded_offset = max(0, int(offset))
        arguments = {
            "operation": operation,
            "targets": target_text,
            "query": query,
            "fields": fields,
            "view": view,
            "include_dependencies": include_dependencies,
            "limit": bounded_limit,
            "offset": bounded_offset,
        }

        async def operation_impl() -> object:
            if operation == "fleet_evidence":
                requested_paths = [
                    item.strip() for item in str(fields).split(",") if item.strip()
                ] or ["checkmk.host.state", "checkmk.resources.summary"]
                inventory_outcome = await _invoke_internal(
                    "get_network_inventory",
                    {
                        "hosts": target_text,
                        "view": "summary",
                        "include_dependencies": False,
                        "limit": bounded_limit,
                        "offset": bounded_offset,
                    },
                )
                inventory = inventory_outcome.get("result")
                if not isinstance(inventory, dict) or inventory.get("error"):
                    return {
                        "error": "fleet_inventory_unavailable",
                        "source": inventory_outcome,
                    }
                inventory_hosts = inventory.get("hosts")
                if (
                    isinstance(inventory_hosts, dict)
                    and inventory_hosts.get("format") == "table-v1"
                ):
                    columns = [str(item) for item in inventory_hosts.get("columns", [])]
                    inventory_hosts = [
                        dict(zip(columns, row, strict=False))
                        for row in inventory_hosts.get("rows", [])
                        if isinstance(row, list)
                    ]
                if not isinstance(inventory_hosts, list):
                    inventory_hosts = []
                requested_targets = sorted(
                    {
                        str(item.get("canonical_host") or "").strip()
                        for item in inventory_hosts
                        if isinstance(item, dict)
                        and item.get("monitoring") == "checkmk"
                        and str(item.get("canonical_host") or "").strip()
                    }
                )
                try:
                    result = (
                        await evidence_resolver.resolve(
                            requested_paths,
                            requested_targets,
                        )
                    ).as_dict()
                except ValueError as exc:
                    return {
                        "error": "invalid_evidence_request",
                        "detail": str(exc),
                        "registry_version": registry.VERSION,
                        "supported_paths": registry.describe(),
                    }
                result["fleet_coverage"] = {
                    "inventory_complete": bool(
                        isinstance(inventory.get("coverage"), dict)
                        and inventory["coverage"].get("complete")
                    ),
                    "inventory_hosts": int(inventory.get("available_hosts", 0)),
                    "monitored_hosts": len(requested_targets),
                    "returned_hosts": len(result.get("records", {})),
                    "offset": bounded_offset,
                    "limit": bounded_limit,
                }
                return result
            if operation in {"evidence", "compare"}:
                requested_paths = [
                    item.strip() for item in str(fields).split(",") if item.strip()
                ]
                use_projection = operation == "evidence" or any(
                    path.startswith("checkmk.") for path in requested_paths
                )
                if use_projection:
                    requested_targets = [
                        item.strip() for item in target_text.split(",") if item.strip()
                    ]
                    try:
                        projection = await evidence_resolver.resolve(
                            requested_paths,
                            requested_targets,
                        )
                    except ValueError as exc:
                        return {
                            "error": "invalid_evidence_request",
                            "detail": str(exc),
                            "registry_version": registry.VERSION,
                            "supported_paths": registry.describe(),
                        }
                    return projection.as_dict()
            if operation == "list":
                return await _invoke_internal(
                    "get_network_inventory",
                    {
                        "hosts": target_text,
                        "view": view,
                        "include_dependencies": include_dependencies,
                        "limit": bounded_limit,
                        "offset": bounded_offset,
                    },
                )
            if operation == "search":
                if not str(query).strip():
                    return {"error": "search_query_required"}
                return await _invoke_internal(
                    "search_infrastructure_inventory",
                    {
                        "query": query,
                        "host": target_text,
                        "include_hardware": True,
                        "include_topology": True,
                        "limit": bounded_limit,
                    },
                )
            if operation in {"fields", "compare"}:
                if not str(fields).strip():
                    return {"error": "field_paths_required"}
                return await _invoke_internal(
                    "query_hardware_inventory",
                    {
                        "paths": fields,
                        "hosts": target_text,
                        "limit": bounded_limit,
                        "offset": bounded_offset,
                    },
                )
            if operation == "changes":
                return await _invoke_internal("get_topology_changes", {})
            if operation == "monitoring_overview":
                return await _invoke_internal("get_monitoring_summary", {})
            if operation == "group":
                return await topology.group_hosts_by_monitoring_selector(query)
            return {"error": "unsupported_query_operation"}

        return await _execute_tool(
            "query_infrastructure",
            arguments,
            operation_impl,
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def explore_topology(
        operation: Literal[
            "resolve", "search", "neighborhood", "impact", "unaccounted"
        ],
        target: str = "",
        query: str = "",
        relations: str = "",
        depth: int = 1,
        limit: int = 100,
    ) -> str:
        """Resolve identities and explore canonical topology without source-specific tools.

        Resolve accepts a name, DNS alias, IP or MAC and returns the canonical host.
        Search finds assets, neighborhood follows bounded relations, impact follows
        only causal dependencies, and unaccounted lists observations without a
        verified canonical owner.
        """
        bounded_depth = max(1, min(int(depth), 3))
        bounded_limit = max(1, min(int(limit), 500))
        arguments = {
            "operation": operation,
            "target": target,
            "query": query,
            "relations": relations,
            "depth": bounded_depth,
            "limit": bounded_limit,
        }

        async def operation_impl() -> object:
            if operation == "resolve":
                value = target or query
                if not value:
                    return {"error": "target_required"}
                return await _invoke_internal("resolve_host_identity", {"query": value})
            if operation == "search":
                if not query:
                    return {"error": "search_query_required"}
                return await _invoke_internal(
                    "search_topology_assets",
                    {"query": query, "limit": bounded_limit},
                )
            if operation == "neighborhood":
                if not target:
                    return {"error": "target_required"}
                return await _invoke_internal(
                    "get_topology_subgraph",
                    {
                        "asset": target,
                        "depth": bounded_depth,
                        "relations": relations,
                    },
                )
            if operation == "impact":
                if not target:
                    return {"error": "target_required"}
                return await _invoke_internal(
                    "get_topology_blast_radius",
                    {"asset": target, "depth": bounded_depth},
                )
            if operation == "unaccounted":
                return await _invoke_internal(
                    "get_unaccounted_hosts", {"limit": bounded_limit}
                )
            return {"error": "unsupported_topology_operation"}

        return await _execute_tool(
            "explore_topology",
            arguments,
            operation_impl,
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def run_network_diagnostics(
        operation: Literal["probe", "discover"],
        target: str = "",
        probe: Literal[
            "ping", "mtr", "tracepath", "tcp", "http", "tls", "dns"
        ] = "ping",
        source: str = "monitoring",
        network_id: str = "",
        port: int = 0,
        path: str = "/",
        force_refresh: bool = False,
    ) -> str:
        """Run a bounded read-only network probe or discovery operation.

        Probe uses allow-listed ping, path, TCP, HTTP, TLS or DNS checks. Discover
        runs only in configured allow-listed networks. No arbitrary command,
        address range, port, credential or configuration change is accepted.
        """
        arguments = {
            "operation": operation,
            "target": target,
            "probe": probe,
            "source": source,
            "network_id": network_id,
            "port": port,
            "path": path,
        }

        async def operation_impl() -> object:
            if operation == "discover":
                return await _invoke_internal(
                    "discover_network_hosts",
                    {"network_id": network_id},
                    force_refresh=force_refresh,
                )
            if operation == "probe":
                if not target:
                    return {"error": "target_required"}
                return await _invoke_internal(
                    "run_network_probe",
                    {
                        "target": target,
                        "probe": probe,
                        "source": source,
                        "port": port,
                        "path": path,
                    },
                    force_refresh=force_refresh,
                )
            return {"error": "unsupported_network_operation"}

        return await _execute_tool(
            "run_network_diagnostics",
            arguments,
            operation_impl,
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=tool_cache.live_freshness_seconds,
            force_refresh=force_refresh,
        )

    @tool
    async def search_web(
        query: str,
        *,
        max_results: int = 5,
        search_depth: Literal["basic", "advanced"] = "basic",
        topic: Literal["general", "news", "finance"] = "general",
        include_answer: bool = False,
    ) -> str:
        """Search the public web for information outside this system's own inventory.

        Use this for anything the infrastructure tools cannot answer: vendor
        advisories, CVEs, release notes, documentation, or general knowledge.
        Do not use it as a substitute for live Check_MK/topology evidence
        about this environment's own hosts and services -- those questions
        go through inspect_infrastructure/query_infrastructure instead.
        search_depth="advanced" costs more and is slower; reserve it for
        queries basic search clearly failed to answer well.
        """
        if web_search is None:
            return _json({"error": "web_search_unavailable"})
        bounded_results = max(1, min(int(max_results), 10))

        async def operation_impl() -> object:
            try:
                return await web_search.search(
                    query,
                    max_results=bounded_results,
                    search_depth=search_depth,
                    topic=topic,
                    include_answer=include_answer,
                )
            except TavilyConfigurationError as exc:
                return {"error": "web_search_not_configured", "detail": str(exc)}
            except TavilySearchError as exc:
                return {"error": "web_search_failed", "detail": str(exc)}

        return await _execute_tool(
            "search_web",
            {
                "query": query,
                "max_results": bounded_results,
                "search_depth": search_depth,
            },
            operation_impl,
            tool_logging,
            tool_result_encoding,
            cache_enabled=tool_cache.enabled,
            cache_freshness_seconds=web_search.settings.cache_freshness_seconds
            if web_search is not None
            else None,
        )

    @tool
    async def search_operational_knowledge(
        query: str,
        target: str = "",
        service: str = "",
        limit: int = 5,
    ) -> str:
        """Search confirmed incident knowledge, optionally scoped to one target or service.

        This is historical supporting evidence only. It never substitutes for
        current live monitoring or infrastructure evidence.
        """
        bounded_limit = max(1, min(int(limit), 10))
        arguments = {
            "query": query,
            "target": target,
            "service": service,
            "limit": bounded_limit,
        }

        async def operation_impl() -> object:
            return await _invoke_internal(
                "search_confirmed_incidents",
                {
                    "query": query,
                    "host": target,
                    "service": service,
                    "limit": bounded_limit,
                },
            )

        return await _execute_tool(
            "search_operational_knowledge",
            arguments,
            operation_impl,
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def read_evidence_parts(
        evidence_refs: str,
        max_parts: int = 4,
    ) -> str:
        """Load named parts from the current request's evidence manifest.

        Use this when CONTEXT COVERAGE lists pending references. Pass comma-separated
        references exactly as shown, for example request-id:E7:part:2. A bare E7 or
        request-id:E7 selects its next parts. Only evidence already approved as model
        visible can be read; this tool cannot expose runtime-only collector output.
        """

        bounded_parts = max(1, min(int(max_parts), 16))
        arguments = {
            "evidence_refs": evidence_refs,
            "max_parts": bounded_parts,
        }

        async def operation_impl() -> object:
            state = current_tool_state()
            if state is None:
                return {"error": "evidence_registry_unavailable"}
            requested = [
                item.strip()
                for item in re.split(r"[,\n]+", str(evidence_refs))
                if item.strip()
            ]
            if not requested:
                return {"error": "evidence_refs_required"}
            entries = [
                entry
                for entry in state.entries.values()
                if entry.visible_to_model
                and entry.status == "ok"
                and entry.name not in {"consult_model", "read_evidence_parts"}
            ]
            by_id = {entry.evidence_id.upper(): entry for entry in entries}
            by_ref = {entry.evidence_ref: entry for entry in entries}
            loaded: list[dict[str, object]] = []
            pending: list[str] = []
            unknown: list[str] = []
            for requested_ref in requested:
                match = re.fullmatch(r"(.+?):part:(\d+)", requested_ref)
                base_ref = match.group(1) if match else requested_ref
                requested_part = int(match.group(2)) if match else None
                entry = by_ref.get(base_ref) or by_id.get(base_ref.upper())
                if entry is None:
                    unknown.append(requested_ref)
                    continue
                parts = split_evidence_payload(entry.payload, 4_096, 3.0)
                indexes = (
                    [requested_part]
                    if requested_part is not None
                    else list(range(1, len(parts) + 1))
                )
                for index in indexes:
                    ref = f"{entry.evidence_ref}:part:{index}"
                    if not 1 <= index <= len(parts):
                        unknown.append(ref)
                    elif len(loaded) < bounded_parts:
                        loaded.append(
                            {
                                "evidence_id": entry.evidence_id,
                                "evidence_ref": ref,
                                "part": index,
                                "part_count": len(parts),
                                "source": entry.source,
                                "tool": entry.name,
                                "target": entry.target,
                                "observed_at": entry.fetched_at,
                                "payload_hash": entry.payload_hash,
                                "result": parts[index - 1],
                            }
                        )
                    else:
                        pending.append(ref)
            mark_evidence_parts_loaded(
                str(item["evidence_ref"]) for item in loaded
            )
            return {
                "loaded": loaded,
                "pending": pending,
                "unknown": unknown,
                "coverage": {
                    "requested": len(requested),
                    "loaded_parts": len(loaded),
                    "pending_parts": len(pending),
                    "complete": not pending and not unknown,
                },
            }

        return await _execute_tool(
            "read_evidence_parts",
            arguments,
            operation_impl,
            tool_logging,
            tool_result_encoding,
            cache_enabled=False,
        )

    result.extend(
        [
            inspect_infrastructure,
            query_infrastructure,
            explore_topology,
            run_network_diagnostics,
            read_evidence_parts,
            search_operational_knowledge,
            search_web,
        ]
    )
    return result


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for block in content:
            if isinstance(block, str):
                chunks.append(block)
            elif isinstance(block, dict) and block.get("text"):
                chunks.append(str(block["text"]))
        return "\n".join(chunks)
    return str(content)
