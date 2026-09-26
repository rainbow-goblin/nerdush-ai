"""Adaptive request understanding and loss-aware evidence packing.

The broker does not decide what the model is allowed to think.  It translates
free-form requests into a typed information need, keeps an inventory of all
available evidence, and delivers that evidence within the selected model's
actual context budget.  Evidence that does not fit remains named in the
manifest so a later model pass can request it instead of silently losing it.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, ValidationError

from nerdush.agent.static_model_view import project_static_model_view
from nerdush.agent.static_topology import StaticTopologySnapshot
from nerdush.data_integrity import assert_lossless_parts, assert_payload_hash

logger = logging.getLogger(__name__)

_COMPLETE_EVIDENCE_RE = re.compile(
    r"(?is)(?:read_evidence_parts.{0,500}(?:all|every|each|вс[её]|всех|кажд)"
    r"|(?:не\s+делай\s+вывод|do\s+not\s+(?:draw|make)\s+(?:a\s+)?conclusion)"
    r".{0,500}(?:неполным|incomplete).{0,500}(?:evidence|данн|reference|ref))"
)

_TODAY_WINDOW_RE = re.compile(
    r"(?:\btoday\b|\bсегодня\b|за\s+сегодня|היום|\bhoy\b|\bhoje\b)",
    re.IGNORECASE | re.UNICODE,
)


def is_today_window(value: object) -> bool:
    """Return whether an understanding time expression means local today."""

    return bool(_TODAY_WINDOW_RE.search(str(value or "")))


def today_window_minutes(
    timezone_name: str = "Asia/Jerusalem",
    *,
    now: datetime | None = None,
) -> tuple[int, str]:
    """Return elapsed minutes since midnight in the configured local timezone."""

    selected = str(timezone_name or "Asia/Jerusalem")
    try:
        zone = ZoneInfo(selected)
    except Exception:  # noqa: BLE001 - invalid operator timezone fallback
        selected = "UTC"
        zone = UTC
    local_now = now.astimezone(zone) if now is not None else datetime.now(zone)
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    minutes = math.ceil((local_now - midnight).total_seconds() / 60)
    return max(1, min(minutes, 10_080)), selected


def requires_complete_evidence(user_text: str) -> bool:
    """Return whether the user explicitly requires all evidence parts to be read."""

    return bool(_COMPLETE_EVIDENCE_RE.search(str(user_text)))


def estimate_tokens(text: str, *, chars_per_token: float = 3.0) -> int:
    """Conservative provider-neutral estimate used before model selection."""

    if not text:
        return 0
    return max(1, math.ceil(len(text) / chars_per_token))


RequestType = Literal[
    "conversation",
    "infrastructure_query",
    "network_diagnostics",
    "incident_investigation",
    "root_cause_analysis",
    "unknown",
]
Complexity = Literal["simple", "investigation", "deep"]
InformationKind = Literal[
    "current_state",
    "state_history",
    "service_health",
    "service_dependencies",
    "network_path",
    "interface_health",
    "logs",
    "configuration",
    "topology_neighborhood",
    "comparison_group",
    "hardware",
    "downtime",
    "dynamic_data",
]


class InformationRequest(BaseModel):
    """A model-owned information need, independent of concrete tool names."""

    subject: str = Field(
        default="",
        max_length=512,
        description="What must be learned; this may be descriptive text.",
    )
    information_kind: InformationKind
    target_kind: Literal["auto", "host", "service", "network", "group", "software"] = "auto"
    scope: Literal["auto", "single", "set", "fleet"] = "auto"
    search_query: str = Field(default="", max_length=256)
    reason: str = Field(default="", max_length=2_000)
    target: str = Field(
        default="",
        max_length=512,
        description="Exact host, service, interface, or asset identifier when known.",
    )
    parameters: dict[str, Any] = Field(default_factory=dict)
    requested_fields: list[str] = Field(
        default_factory=list,
        max_length=32,
        description="Semantic fields needed, such as vcpu, ram, storage, ip, or status; not collectors or data paths.",
    )
    data_paths: list[str] = Field(
        default_factory=list,
        max_length=32,
        description=(
            "Stable passport data paths required by this information need. "
            "The runtime, not the model, executes their collection contracts."
        ),
    )
    priority: int = Field(default=50, ge=0, le=100)


class RequestUnderstanding(BaseModel):
    """Structured interpretation produced by the broker's LLM call."""

    request_type: RequestType = "unknown"
    objective: str = Field(default="", max_length=4_000)
    seed_entities: list[str] = Field(default_factory=list, max_length=32)
    primary_entity_kind: Literal[
        "auto", "host", "service", "network", "group", "software"
    ] = "auto"
    time_window: str = Field(default="", max_length=512)
    symptoms: list[str] = Field(default_factory=list, max_length=32)
    assumptions: list[str] = Field(default_factory=list, max_length=32)
    information_needed: list[InformationRequest] = Field(
        default_factory=list, max_length=64
    )
    complexity: Complexity = "simple"
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    explanation: str = Field(default="", max_length=2_000)

    @property
    def is_investigation(self) -> bool:
        return self.request_type in {
            "network_diagnostics",
            "incident_investigation",
            "root_cause_analysis",
        }


def understanding_prompt_prefix(
    *,
    known_hosts: Sequence[Mapping[str, Any]] = (),
    known_networks: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Build the byte-stable, provider-cacheable request-understanding prefix."""

    schema = RequestUnderstanding.model_json_schema()
    host_catalog = []
    for host in known_hosts:
        if not isinstance(host, Mapping):
            continue
        name = str(host.get("name") or "").strip()
        if not name:
            continue
        aliases = sorted(
            {
                str(value).strip()
                for value in host.get("aliases", ())
                if str(value).strip()
                and str(value).strip().casefold() != name.casefold()
            },
            key=str.casefold,
        )
        ips = sorted(
            {str(value).strip() for value in host.get("ips", ()) if str(value).strip()}
        )
        host_catalog.append({"name": name, "aliases": aliases, "ips": ips})
    host_catalog.sort(key=lambda host: str(host["name"]).casefold())
    network_catalog = []
    for network in known_networks:
        if not isinstance(network, Mapping):
            continue
        network_id = str(network.get("id") or "").strip()
        cidr = str(network.get("cidr") or "").strip()
        if not network_id or not cidr:
            continue
        network_catalog.append(
            {
                "id": network_id,
                "name": str(network.get("name") or network_id),
                "cidr": cidr,
                "role_hint": network.get("role_hint"),
                "dns_servers": sorted(
                    {
                        str(value).strip()
                        for value in network.get("dns_servers") or []
                        if str(value).strip()
                    }
                ),
            }
        )
    network_catalog.sort(key=lambda network: str(network["id"]).casefold())
    return (
        "You are the request-understanding stage of an infrastructure assistant. "
        "Interpret the user's objective; do not answer it and do not claim that any "
        "infrastructure fact is true. For an investigation, name every category of "
        "information that would help, even when it may require several context passes. "
        "The runtime will map information needs to available read-only collectors. "
        "Describe needed fields in requested_fields (for example vcpu, ram, storage, ip, status) "
        "and whether the user needs current/live readings in parameters.requires_live_evidence. "
        "Split live status/health and retained inventory/capacity into separate information_needed "
        "items: status may require live evidence, while vcpu, ram, storage capacity, and IP must "
        "not inherit that requirement merely because they appear in the same user request. "
        "Do not choose collectors, protocols, or data_paths for ordinary inventory or status "
        "questions: the planner checks stored Redis evidence first, then Check_MK, then "
        "platform-appropriate SNMP/NETCONF, and SSH last, only for missing fields. "
        "For specialized diagnostics where the precise operation matters, data_paths may name "
        "a specific diagnostic from these "
        "families: system.summary, system.snmp, hardware.live, hardware.snmp, "
        "storage.summary, storage.snmp, network.interfaces, network.snmp_interfaces, "
        "network.snmp_neighbors, "
        "logs.system.*, diagnostics.*, zfs.*, "
        "topology.subgraph, network.path_probe, junos.diagnostics.*, "
        "junos.configuration.*, and pfsense.configuration.*. "
        "For SNMP-capable Junos, FreeBSD and Linux hosts, extra paged data "
        "is available at diagnostics.snmp_mib_interfaces, snmp_mib_interface_extensions, "
        "snmp_mib_ip, snmp_mib_routing, snmp_mib_ospf, snmp_mib_bgp, snmp_mib_tcp, snmp_mib_udp, "
        "snmp_mib_bridge, snmp_mib_host_system, snmp_mib_host_devices, "
        "snmp_mib_host_software, snmp_mib_unix, snmp_mib_juniper and "
        "snmp_mib_vendor. Use diagnostics.snmp_subtree with "
        "parameters.root only for a precise numeric MIB subtree. "
        "Continue partial results with parameters.cursor=next_cursor. "
        "For Junos read-only operational data beyond named diagnostics, use "
        "junos.diagnostics.operational_rpc with parameters.selector set to the "
        "exact get-*-information XML RPC tag; the runtime rejects unsafe or "
        "unbounded requests. Users need not know any protocol or RPC name. "
        "Request specialized paths only when the current request actually needs them, scoped to "
        "the platforms and hosts genuinely involved (for example, do not request "
        "junos.* or pfsense.* paths for Linux hosts); the runtime validates each one "
        "against the target passport and executes it mandatorily, so an inflated list "
        "means real collection work against real infrastructure, not a free preview. "
        "Use request_type unknown only when essential intent, target, operation, "
        "or data scope is too ambiguous to proceed safely; explain what is missing "
        "without inventing it. Such a result triggers clarification before any "
        "evidence collection. "
        "Return one JSON object matching the supplied schema, without markdown.\n\n"
        "Known infrastructure hosts with aliases and IPv4 addresses (this catalog "
        "is identity context, not live monitoring evidence):\n"
        f"{json.dumps(host_catalog, ensure_ascii=False, separators=(',', ':'))}\n"
        "When the request explicitly refers to a host by canonical name, alias, "
        "or IP address, use its canonical name in seed_entities and target. "
        "A software or service name such as HAProxy or NFS is not a host identity. "
        "For 'which hosts run service X' or 'search Check_MK for X', use "
        "primary_entity_kind=service, information_needed.target_kind=service, "
        "scope=fleet, search_query=X, and leave seed_entities and target empty "
        "unless the user also names a specific host. Do not use host-only "
        "passport paths such as system.summary for fleet-wide service searches. "
        "Configured infrastructure networks are separate topology assets:\n"
        f"{json.dumps(network_catalog, ensure_ascii=False, separators=(',', ':'))}\n"
        "When a request names one of these network IDs, never treat it as a host. "
        "Use request_type network_diagnostics, retain the network ID in "
        "seed_entities, and put it in information_needed.parameters.network_id; "
        "leave the host target empty unless the user separately names a host. "
        "The phrase 'monitoring system' means the overall monitored environment, "
        "not the host whose canonical name happens to be 'monitoring'. Treat it as "
        "that individual host only when the user explicitly says host/server named "
        "monitoring or supplies one of that host's other exact identifiers. "
        "Never use descriptive fleet scope such as 'monitored environment' or "
        "'all monitored services' as a target identifier; leave target empty for "
        "fleet-wide requests. "
        "The recent conversation tail exists only to resolve pronouns and references "
        'the current request makes explicitly ("it", "that host", "the same one") '
        "and to see whether the current request is a direct follow-up repeating the "
        "same ask. If the current request does not itself refer back to the tail -- "
        "a greeting, an acknowledgement, a change of subject, or anything else not "
        "asking about the tail's content -- then seed_entities and "
        "information_needed must be empty and request_type must be \"conversation\", "
        "regardless of which entities or hosts appear in the tail.\n\n"
        "JSON schema:\n"
        f"{json.dumps(schema, ensure_ascii=False, sort_keys=True, default=str)}"
    )


def understanding_prompt_request(
    user_text: str,
    *,
    language: str = "xx",
    route_hint: Mapping[str, Any] | None = None,
) -> str:
    """Build the request-local suffix that must remain outside cached prefixes."""

    return (
        f"Detected language: {language}\n"
        "Deterministic routing hint (advisory only):\n"
        f"{json.dumps(dict(route_hint or {}), ensure_ascii=False, default=str)}\n\n"
        f"Current user request:\n{user_text}"
    )


def understanding_prompt_context(
    entries: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Build append-only, evidence-free conversation context as canonical JSONL."""

    header = (
        "Prior request-understanding context (context only -- do not treat it "
        "as what the current request is about). Use it only to resolve an "
        "explicit follow-up or reference in the current request. Entries contain "
        "no collected evidence:\n"
    )
    lines = [
        json.dumps(
            dict(entry),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        for entry in entries
        if isinstance(entry, Mapping)
    ]
    return header + "\n".join(lines)


def understanding_prompt_history(
    entries: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, str]]:
    """Render prior understand calls as an exact append-only message transcript."""

    messages: list[dict[str, str]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        request_prompt = str(entry.get("request_prompt", ""))
        understanding_json = str(entry.get("understanding_json", ""))
        if not request_prompt.strip() or not understanding_json.strip():
            continue
        messages.extend(
            (
                {"role": "user", "content": request_prompt},
                {"role": "assistant", "content": understanding_json},
            )
        )
    return messages


def understanding_prompt(
    user_text: str,
    *,
    language: str = "xx",
    route_hint: Mapping[str, Any] | None = None,
    conversation_tail: Sequence[str] = (),
    known_hosts: Sequence[Mapping[str, Any]] = (),
    known_networks: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Build the complete tool-free prompt for compatibility and diagnostics."""

    return (
        understanding_prompt_prefix(
            known_hosts=known_hosts,
            known_networks=known_networks,
        )
        + "\n\n"
        + "Recent conversation tail (context only -- do not treat it as what "
        "the current request is about):\n"
        + json.dumps(list(conversation_tail)[-4:], ensure_ascii=False)
        + "\n\n"
        + understanding_prompt_request(
            user_text,
            language=language,
            route_hint=route_hint,
        )
    )


_FENCED_JSON_RE = re.compile(
    r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE
)


def parse_understanding(text: str) -> RequestUnderstanding:
    """Parse a provider response without accepting prose as a routing decision."""

    raw = str(text).strip()
    candidates = [raw]
    if fenced := _FENCED_JSON_RE.search(raw):
        candidates.append(fenced.group(1))
    first = raw.find("{")
    last = raw.rfind("}")
    if 0 <= first < last:
        candidates.append(raw[first : last + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
            if isinstance(value, dict):
                return RequestUnderstanding.model_validate(value)
        except (json.JSONDecodeError, ValidationError, TypeError, ValueError):
            continue
    raise ValueError("request understanding model returned no valid JSON object")


def with_route_evidence_requirements(
    understanding: RequestUnderstanding,
    data_paths: Sequence[str],
    *,
    target: str = "",
) -> RequestUnderstanding:
    """Merge route-owned mandatory paths into model-produced understanding.

    The caller receives these paths from RouteDecision.evidence_requirements,
    which is produced by the same UD parse and grammar matcher as the route.
    No text analysis happens in the Context Broker.
    """

    paths = tuple(
        dict.fromkeys(str(path).strip() for path in data_paths if str(path).strip())
    )
    if not paths:
        return understanding
    existing = {
        path
        for request in understanding.information_needed
        for path in request.data_paths
    }
    missing = [path for path in paths if path not in existing]
    if not missing:
        return understanding
    merged = understanding.model_copy(deep=True)
    merged.information_needed.append(
        InformationRequest(
            subject=target or merged.objective,
            target=target,
            information_kind="dynamic_data",
            reason="Mandatory evidence required by the routed UD frame",
            data_paths=missing,
            priority=100,
        )
    )
    return merged


def normalize_inventory_source_selection(
    understanding: RequestUnderstanding,
) -> RequestUnderstanding:
    """Discard model/legacy-cache protocol hints for ordinary inventory needs.

    Explicit route obligations are merged later by the runtime, so they are
    unaffected. Specialized diagnostic paths remain intact.
    """

    normalized = understanding.model_copy(deep=True)
    generic = {
        "system.summary", "hardware.live", "hardware.snmp",
        "storage.summary", "storage.snmp", "network.interfaces",
        "network.snmp_interfaces", "system.snmp",
    }
    split: list[InformationRequest] = []
    aliases = {
        "cpu": "vcpu", "cpu_count": "vcpu", "processor_vcpus": "vcpu",
        "memory": "ram", "memory_mb": "ram", "disk": "storage",
        "disks": "storage", "storage_capacity": "storage",
        "address": "ip", "primary_ip": "ip",
    }
    resource_names = {"vcpu", "ram", "storage", "ip"}
    for request in normalized.information_needed:
        if request.information_kind in {"hardware", "current_state"}:
            request.data_paths = [path for path in request.data_paths if path not in generic]
        canonical = [
            aliases.get(str(field).casefold(), str(field).casefold())
            for field in request.requested_fields
        ]
        resource_fields = list(dict.fromkeys(
            field for field in canonical if field in resource_names
        ))
        other_fields = list(dict.fromkeys(
            field for field in canonical if field not in resource_names
        ))
        if request.information_kind not in {"hardware", "current_state"} or not resource_fields:
            split.append(request)
            continue

        # Resource capacity and identity are retained facts. A request that also
        # asks for current status must not force those fields past Redis and into
        # expensive live collectors. Keep a separate live need for the remaining
        # fields and a retained hardware need for the resource fields.
        if other_fields:
            split.append(request.model_copy(update={"requested_fields": other_fields}))
        resource_parameters = dict(request.parameters)
        resource_parameters.pop("requires_live_evidence", None)
        if str(resource_parameters.get("freshness") or "").casefold() == "live":
            resource_parameters.pop("freshness", None)
        split.append(request.model_copy(update={
            "information_kind": "hardware",
            "requested_fields": resource_fields,
            "parameters": resource_parameters,
        }))
    normalized.information_needed = split
    return normalized


def normalize_evidence_dependencies(
    understanding: RequestUnderstanding,
) -> RequestUnderstanding:
    """Expand structured evidence paths required for reliable correlation.

    LLDP commonly reports a local SNMP port number rather than an interface
    name. A neighbor list without the SNMP interface table therefore cannot be
    joined to operational interfaces or VLAN membership. Junos port/topology
    requests carry the same dependency even when an older cached understanding
    omitted the explicit SNMP paths.
    """

    normalized = understanding.model_copy(deep=True)
    changed = False
    for request in normalized.information_needed:
        paths = list(dict.fromkeys(request.data_paths))
        path_set = set(paths)
        junos_port_correlation = (
            request.information_kind == "interface_health"
            and "topology.subgraph" in path_set
            and any(path.startswith("junos.") for path in path_set)
        )
        if "network.snmp_neighbors" in path_set or junos_port_correlation:
            for dependency in (
                "network.snmp_interfaces",
                "network.snmp_neighbors",
            ):
                if dependency not in path_set:
                    paths.append(dependency)
                    path_set.add(dependency)
                    changed = True
        request.data_paths = paths
    return normalized if changed else understanding


def understanding_destination(
    understanding: RequestUnderstanding,
    *,
    mandatory_data_paths: Sequence[str] = (),
    requires_live_evidence: bool = False,
) -> str:
    """Map model understanding to existing graph destinations.

    `mandatory_data_paths` carries the UD-owned requirements from the route
    decision. Those are a runtime obligation, so a resolved "conversation"
    reading cannot discard them: an obligated request is sent to the Context
    Broker. An `unknown` interpretation is different: missing intent or scope
    must be clarified before any evidence collection is attempted. The next
    user turn is then routed normally with the clarified request.
    """

    obligated = bool(requires_live_evidence) or any(
        str(path).strip() for path in mandatory_data_paths
    )
    if understanding.request_type == "unknown":
        # Clarification supplies missing intent or scope, not infrastructure
        # evidence. Never collect evidence for an unresolved interpretation.
        return "clarification"
    if understanding.request_type == "conversation":
        return "tool_agent" if obligated else "conversation"
    if understanding.request_type == "infrastructure_query":
        if understanding.primary_entity_kind in {
            "service", "group", "software", "network"
        }:
            return "tool_agent"
        if any(_is_set_or_service_request(item) for item in understanding.information_needed):
            return "tool_agent"
        if any(
            "rather than a host" in assumption.casefold()
            for assumption in understanding.assumptions
        ):
            return "tool_agent"
        return (
            "infra_evidence" if len(understanding.seed_entities) == 1 else "tool_agent"
        )
    if understanding.is_investigation:
        return "tool_agent"
    return "clarification"


def _is_set_or_service_request(request: InformationRequest) -> bool:
    """Avoid treating a service search term as a verified host identity."""

    if request.target_kind in {"service", "group", "software", "network"}:
        return True
    if request.scope in {"set", "fleet"}:
        return True
    scope = str(request.parameters.get("scope") or "").casefold()
    if scope in {"fleet", "fleet-wide", "all", "matching_hosts_only"}:
        return True
    return any(
        request.parameters.get(key)
        for key in ("service", "search_term", "search_terms", "service_search_terms")
    )


def normalize_service_discovery(
    understanding: RequestUnderstanding,
) -> RequestUnderstanding:
    """Keep a service name out of the host-identity and host-passport paths."""

    # Compatibility for older classifier output that named a service in prose
    # but left both the structured entity kind and search term empty.
    legacy_term = ""
    if not understanding.seed_entities:
        for item in understanding.information_needed:
            if item.information_kind != "service_health" or item.target:
                continue
            phrase = f"{item.subject} {understanding.objective}"
            match = re.search(
                r"\b(?:[A-Z]{2,}[A-Z0-9-]*|[A-Z][a-z]+[A-Z][A-Za-z0-9]*)\b",
                phrase,
            )
            if match:
                legacy_term = match.group(0)
                break

    service_scope = understanding.primary_entity_kind in {"service", "software"}
    service_scope = service_scope or bool(legacy_term)
    service_scope = service_scope or any(
        item.target_kind in {"service", "software"}
        or (
            item.information_kind in {"service_health", "topology_neighborhood"}
            and _is_set_or_service_request(item)
        )
        for item in understanding.information_needed
    )
    service_scope = service_scope or any(
        "rather than a host" in assumption.casefold()
        for assumption in understanding.assumptions
    )
    if not service_scope:
        return understanding

    seeds = list(understanding.seed_entities)
    normalized: list[InformationRequest] = []
    for item in understanding.information_needed:
        if item.information_kind not in {"service_health", "topology_neighborhood"}:
            if item.information_kind == "configuration" and not item.target:
                normalized.append(
                    item.model_copy(
                        update={
                            "parameters": {
                                **item.parameters,
                                "deferred_until_targets": True,
                            },
                            "data_paths": [],
                        }
                    )
                )
            else:
                normalized.append(item)
            continue
        terms = (
            item.search_query
            or item.parameters.get("search_term")
            or item.parameters.get("service_search_terms")
            or item.parameters.get("search_terms")
            or item.parameters.get("service")
        )
        if isinstance(terms, list):
            terms = next((str(value) for value in terms if str(value).strip()), "")
        if not terms and len(seeds) == 1:
            terms = seeds[0]
        if not terms:
            terms = legacy_term
        if not str(terms or "").strip():
            normalized.append(item)
            continue
        # The first wave discovers providers. Topology and host-specific paths
        # become meaningful only after the providers have been identified.
        normalized.append(
            item.model_copy(
                update={
                    "information_kind": "service_health",
                    "target_kind": "service",
                    "scope": "fleet",
                    "target": "",
                    "search_query": str(terms).strip(),
                    "data_paths": [],
                }
            )
        )
    return understanding.model_copy(
        update={
            "primary_entity_kind": "service",
            "seed_entities": [
                seed
                for seed in seeds
                if not any(
                    item.target_kind == "service"
                    and seed.casefold() == item.search_query.casefold()
                    for item in normalized
                )
            ],
            "information_needed": normalized,
        }
    )


@dataclass(frozen=True, slots=True)
class CollectorCall:
    name: str
    arguments: dict[str, Any]
    information_kind: str
    reason: str
    data_path: str = ""
    required: bool = True
    source_tier: str = ""
    expected_field: str = ""
    fallbacks: tuple[CollectorCall, ...] = ()


def collector_payload_covers_expected_field(call: CollectorCall, payload: str) -> bool:
    """Return whether an otherwise successful collector satisfied its field contract."""

    field = str(call.expected_field or "").casefold()
    if not field:
        return True
    try:
        decoded = json.loads(payload)
    except (TypeError, ValueError):
        return False

    aliases = {
        "vcpu": {"processor_vcpus", "vcpu", "vcpus", "logical_cpu_count", "logical_cpus"},
        "ram": {"memory_mb", "memtotal_mb", "memtotal", "memory_total", "total_memory"},
        "storage": {"size_total", "size_bytes", "total_bytes", "capacity_bytes"},
        "ip": {"primary_ip", "ip_address", "address"},
    }.get(field, {field})

    def meaningful(value: Any) -> bool:
        if value is None or value is False:
            return False
        if isinstance(value, str):
            return value.strip().casefold() not in {"", "unknown", "unavailable", "none", "null"}
        if isinstance(value, (Mapping, Sequence)) and not isinstance(value, (str, bytes)):
            return bool(value)
        return True

    def walk(value: Any) -> bool:
        if isinstance(value, Mapping):
            for key, child in value.items():
                normalized_key = re.sub(r"[^a-z0-9]+", "_", str(key).casefold()).strip("_")
                key_matches = normalized_key in aliases or any(
                    normalized_key.endswith(f"_{alias}") for alias in aliases
                )
                if key_matches and meaningful(child):
                    return True
                if walk(child):
                    return True
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return any(walk(child) for child in value)
        return False

    return walk(decoded)


class CollectorRegistry:
    """Translate information needs and host-card fetch branches into tool calls.

    The registry is intentionally descriptive. Runtime policy still verifies the
    generated calls against the installed read-only tool catalog before execution.
    """

    _DEFAULTS: Mapping[str, tuple[str, ...]] = {
        "current_state": ("get_host_context",),
        "state_history": ("get_recent_state_changes",),
        "service_health": ("get_problem_services",),
        "service_dependencies": ("get_topology_subgraph",),
        "network_path": ("get_topology_subgraph", "run_network_probe"),
        "interface_health": ("get_host_context",),
        "logs": ("search_linux_log_anomalies",),
        "configuration": (),
        "topology_neighborhood": ("get_topology_subgraph",),
        "comparison_group": ("get_problem_hosts",),
        "hardware": ("get_hardware_inventory",),
        "downtime": ("get_downtime_problems",),
        "dynamic_data": (),
    }

    _CARD_BRANCHES: Mapping[str, tuple[str, ...]] = {
        "current_state": ("volatile",),
        "service_health": ("services",),
        "service_dependencies": ("volatile", "topology"),
        "network_path": ("volatile", "path_probe"),
        "interface_health": ("volatile", "interface_traffic"),
        "logs": ("volatile", "logs"),
        "configuration": ("management",),
        "topology_neighborhood": ("volatile", "topology"),
        "hardware": ("facts",),
    }

    def __init__(
        self,
        *,
        timezone_name: str = "Asia/Jerusalem",
        source_priority: Sequence[str] = ("redis", "checkmk", "snmp_netconf", "ssh"),
    ) -> None:
        self.timezone_name = str(timezone_name or "Asia/Jerusalem")
        self.source_priority = tuple(source_priority)

    @staticmethod
    def _resource_fields(request: InformationRequest) -> set[str]:
        aliases = {
            "cpu": "vcpu", "cpu_count": "vcpu", "processor_vcpus": "vcpu",
            "memory": "ram", "memory_mb": "ram", "disk": "storage",
            "disks": "storage", "storage_capacity": "storage",
            "address": "ip", "primary_ip": "ip",
        }
        fields = {aliases.get(str(field).lower(), str(field).lower())
                  for field in request.requested_fields}
        return fields & {"vcpu", "ram", "storage", "ip"}

    @staticmethod
    def _stored_resource_field(card: Mapping[str, Any] | None, field: str) -> bool:
        if card is None:
            return False
        facts = card.get("facts") or {}
        if not isinstance(facts, Mapping):
            return False
        key = {"vcpu": "processor_vcpus", "ram": "memtotal_mb", "storage": "devices"}.get(field)
        if not key:
            # The inventory projection, not the Ansible facts, owns the canonical IP.
            return True
        branch = facts.get(key) or {}
        if not isinstance(branch, Mapping) or branch.get("state") != "value":
            return False
        value = branch.get("value")
        if field == "storage":
            return isinstance(value, Mapping) and any(
                isinstance(device, Mapping) and device.get("size")
                for device in value.values()
            )
        return value is not None and value != ""

    def _resource_fallback(
        self, request: InformationRequest, card: Mapping[str, Any], target: str,
        field: str,
    ) -> tuple[int, CollectorCall] | None:
        paths = {
            "vcpu": ("hardware.live", "hardware.snmp"),
            "ram": ("hardware.live", "hardware.snmp"),
            "storage": ("storage.summary", "storage.snmp", "junos.diagnostics.storage"),
            "ip": ("network.interfaces", "network.snmp_interfaces"),
        }[field]
        ranked: list[tuple[int, CollectorCall]] = []
        for node in self._fetch_nodes_for_paths(card, paths):
            for candidate in node.get("candidates") or ():
                if not isinstance(candidate, Mapping):
                    continue
                source = str(candidate.get("source") or "")
                tier = (
                    "checkmk" if source.startswith("checkmk") else
                    "snmp_netconf" if "snmp" in source or "netconf" in source else
                    "ssh" if "ssh" in source else ""
                )
                if not tier or tier not in self.source_priority:
                    continue
                selected = self._card_calls(
                    InformationRequest(
                        information_kind=request.information_kind,
                        reason=request.reason,
                        parameters=request.parameters,
                        data_paths=[str(node.get("data_path") or "")],
                    ),
                    {"selected": {**node, "candidates": [candidate]}},
                    target,
                )
                for call in selected:
                    ranked.append((self.source_priority.index(tier), call))
        if not ranked:
            return None
        ranked.sort(key=lambda item: item[0])
        unique: list[tuple[int, CollectorCall]] = []
        seen: set[str] = set()
        for rank, call in ranked:
            key = f"{call.name}:{json.dumps(call.arguments, sort_keys=True, default=str)}"
            if key not in seen:
                unique.append((rank, call))
                seen.add(key)
        primary_rank, primary = unique[0]
        return primary_rank, replace(primary, fallbacks=tuple(call for _, call in unique[1:]))

    def _resource_calls(
        self, request: InformationRequest, fields: set[str],
        targets: Sequence[str], cards: Mapping[str, Mapping[str, Any]],
    ) -> list[CollectorCall]:
        """Build one ordered source chain for every requested host field."""

        result: list[CollectorCall] = []
        live = bool(
            request.parameters.get("requires_live_evidence")
            or request.parameters.get("freshness") == "live"
        )
        for target in targets:
            card = cards.get(target)
            for field in sorted(fields):
                # Missing passport: try stored inventory, but never guess a
                # network protocol or SSH target from an unverified identity.
                fallback = (
                    self._resource_fallback(request, card, target, field)
                    if card and target
                    else None
                )
                choices = (
                    [fallback[1], *fallback[1].fallbacks]
                    if fallback is not None
                    else []
                )
                stored = not live and self._stored_resource_field(card, field)
                if stored or not choices:
                    choices.append(
                        self._one_host_resource_call(request, field, target)
                    )
                choices.sort(
                    key=lambda call: self.source_priority.index(call.source_tier)
                )
                data_path = f"inventory.resource.{field}"
                normalized = [
                    replace(
                        call,
                        information_kind=request.information_kind,
                        reason=request.reason,
                        data_path=data_path,
                        required=True,
                        expected_field=field,
                        fallbacks=(),
                    )
                    for call in choices
                ]
                result.append(
                    replace(normalized[0], fallbacks=tuple(normalized[1:]))
                )
        return result

    @staticmethod
    def _one_host_resource_call(
        request: InformationRequest, field: str, target: str,
    ) -> CollectorCall:
        if field == "storage":
            return CollectorCall(
                name="query_hardware_inventory",
                arguments={
                    "hosts": target,
                    "paths": "ansible_devices.*.size,ansible_mounts.*.size_total",
                    "offset": 0, "limit": 500,
                },
                information_kind=request.information_kind, reason=request.reason,
                data_path=f"inventory.resource.{field}", source_tier="redis",
            )
        return CollectorCall(
            name="get_network_inventory",
            arguments={
                "hosts": target, "offset": 0, "limit": 500,
                "fields": {"vcpu": "processor_vcpus", "ram": "memory_mb"}.get(field, ""),
            },
            information_kind=request.information_kind, reason=request.reason,
            data_path=f"inventory.resource.{field}", source_tier="redis",
        )

    def plan(
        self,
        understanding: RequestUnderstanding,
        *,
        host_card: Mapping[str, Any] | None = None,
        host_cards: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> list[CollectorCall]:
        calls: list[CollectorCall] = []
        seen: set[str] = set()
        cards = dict(host_cards or {})
        for request in sorted(
            understanding.information_needed,
            key=lambda item: item.priority,
            reverse=True,
        ):
            if request.parameters.get("deferred_until_targets"):
                continue
            network_id = str(request.parameters.get("network_id") or "").strip()
            if network_id:
                network_calls = (
                    CollectorCall(
                        name="get_topology_subgraph",
                        arguments={"asset": network_id},
                        information_kind=request.information_kind,
                        reason=request.reason,
                        data_path="topology.subgraph",
                    ),
                    CollectorCall(
                        name="discover_network_hosts",
                        arguments={"network_id": network_id},
                        information_kind=request.information_kind,
                        reason=request.reason,
                        data_path="network.discovery",
                    ),
                )
                for call in network_calls:
                    key = (
                        f"{call.data_path}:{call.name}:"
                        f"{json.dumps(call.arguments, sort_keys=True, default=str)}"
                    )
                    if key not in seen:
                        seen.add(key)
                        calls.append(call)
                continue
            if request.information_kind == "network_path":
                seeds = list(
                    dict.fromkeys(
                        str(item).strip()
                        for item in understanding.seed_entities
                        if str(item).strip()
                    )
                )
                source = str(
                    request.parameters.get("source")
                    or request.parameters.get("source_host")
                    or request.parameters.get("from")
                    or ""
                ).strip()
                destination = str(
                    request.parameters.get("destination")
                    or request.parameters.get("destination_host")
                    or request.parameters.get("to")
                    or ""
                ).strip()
                if not source and len(seeds) >= 2:
                    source = seeds[0]
                if not destination and len(seeds) >= 2:
                    destination = seeds[1]
                if source and destination:
                    path_calls = [
                        CollectorCall(
                            name="get_topology_subgraph",
                            arguments={"asset": endpoint, "depth": 2},
                            information_kind=request.information_kind,
                            reason=request.reason,
                            data_path="topology.subgraph",
                        )
                        for endpoint in (source, destination)
                    ]
                    probe_arguments = {
                        "source": source,
                        "target": destination,
                        "probe": str(request.parameters.get("probe") or "mtr"),
                    }
                    for key in ("port", "path", "scheme", "count"):
                        if key in request.parameters:
                            probe_arguments[key] = request.parameters[key]
                    path_calls.append(
                        CollectorCall(
                            name="run_network_probe",
                            arguments=probe_arguments,
                            information_kind=request.information_kind,
                            reason=request.reason,
                            data_path="network.path_probe",
                        )
                    )
                    for call in path_calls:
                        key = (
                            f"{call.data_path}:{call.name}:"
                            f"{json.dumps(call.arguments, sort_keys=True, default=str)}"
                        )
                        if key not in seen:
                            seen.add(key)
                            calls.append(call)
                    continue
            targets = self._targets(request, understanding.seed_entities)
            resource_fields = (
                self._resource_fields(request)
                if request.information_kind in {"hardware", "current_state"}
                and not request.data_paths else set()
            )
            if resource_fields:
                for call in self._resource_calls(request, resource_fields, targets, cards):
                    key = (
                        f"{call.data_path}:{call.name}:"
                        f"{json.dumps(call.arguments, sort_keys=True, default=str)}"
                    )
                    if key not in seen:
                        seen.add(key)
                        calls.append(call)
                aliases = {
                    "cpu", "cpu_count", "processor_vcpus", "vcpu",
                    "memory", "memory_mb", "ram", "disk", "disks",
                    "storage", "storage_capacity", "address", "primary_ip", "ip",
                }
                remaining = [
                    field for field in request.requested_fields
                    if str(field).casefold() not in aliases
                ]
                if not remaining:
                    continue
                # Be tolerant of old semantic-cache entries that still combine
                # status and capacity in one need. Plan the non-resource portion
                # as well instead of silently losing it.
                request = request.model_copy(update={"requested_fields": remaining})
            for target in targets:
                card = cards.get(target)
                if card is None and len(targets) == 1:
                    card = host_card
                card_calls = self._card_calls(request, card, target)
                # An explicit passport path is a concrete collection contract.
                # If the target passport does not declare it, report the path as
                # unresolved instead of silently substituting a generic collector
                # that may belong to another platform.
                candidates = (
                    card_calls
                    if card is not None and request.data_paths
                    else card_calls or self._default_calls(request, target)
                )
                for call in candidates:
                    key = (
                        f"{call.data_path}:{call.name}:"
                        f"{json.dumps(call.arguments, sort_keys=True, default=str)}"
                    )
                    if key not in seen:
                        seen.add(key)
                        calls.append(call)
        return calls

    @staticmethod
    def _targets(
        request: InformationRequest, seed_entities: Sequence[str]
    ) -> list[str]:
        if request.scope == "fleet" or str(request.parameters.get("scope") or "").casefold() in {
            "fleet", "fleet-wide", "all"
        }:
            return [""]
        if request.target_kind in {"service", "group", "software"}:
            return [""]
        if request.target:
            return [request.target]
        seeds = list(dict.fromkeys(item for item in seed_entities if item))
        if request.subject and request.subject in seeds:
            return [request.subject]
        if seeds:
            return seeds
        # A prose subject describes the requested information and is not a host
        # selector. Fleet-wide requests intentionally use an empty host here.
        return [""]

    def _card_calls(
        self,
        request: InformationRequest,
        card: Mapping[str, Any] | None,
        target: str,
    ) -> list[CollectorCall]:
        if not card:
            return []

        nodes: list[Mapping[str, Any]] = []
        if request.data_paths:
            nodes.extend(self._fetch_nodes_for_paths(card, request.data_paths))
        else:
            path = self._CARD_BRANCHES.get(request.information_kind)
            node: Any = card
            for part in path or ():
                node = node.get(part) if isinstance(node, Mapping) else None
            if isinstance(node, Mapping) and node.get("state") == "fetch":
                nodes.append(node)

        ranked: dict[str, list[tuple[int, CollectorCall]]] = {}
        for node in nodes:
            data_path = str(node.get("data_path") or "")
            for candidate in node.get("candidates") or []:
                if not isinstance(candidate, Mapping) or not candidate.get("tool"):
                    continue
                arguments = dict(candidate.get("arguments") or {})
                if candidate["tool"] == "search_linux_log_anomalies":
                    time_window = str(request.parameters.get("time_window") or "")
                    log_type = str(request.parameters.get("log_type") or "")
                    for key in ("since_minutes", "query", "max_events", "include_all"):
                        if key in request.parameters:
                            arguments[key] = request.parameters[key]
                    if is_today_window(time_window) and "since_minutes" not in request.parameters:
                        arguments["since_minutes"] = today_window_minutes(
                            self.timezone_name
                        )[0]
                    if log_type.casefold() in {"syslog", "journal", "journalctl"}:
                        arguments["include_all"] = True
                        arguments["max_events"] = 100
                elif candidate["tool"] == "get_topology_subgraph":
                    if "depth" in request.parameters:
                        arguments["depth"] = request.parameters["depth"]
                    if "relations" in request.parameters:
                        arguments["relations"] = request.parameters["relations"]
                elif candidate["tool"] == "run_network_probe":
                    for key in ("source", "probe", "port", "path"):
                        if key in request.parameters:
                            arguments[key] = request.parameters[key]
                elif candidate["tool"] in {
                    "get_junos_diagnostics", "get_junos_interfaces",
                    "get_linux_zfs", "get_pfsense_config", "get_snmp_subtree",
                }:
                    supported = {
                        "get_junos_diagnostics": ("selector", "table"),
                        "get_junos_interfaces": ("interface", "detail"),
                        "get_linux_zfs": ("pool", "offset", "limit"),
                        "get_pfsense_config": ("selector",),
                        "get_snmp_subtree": ("root", "cursor", "limit"),
                    }[candidate["tool"]]
                    for key in supported:
                        if key in request.parameters:
                            arguments[key] = request.parameters[key]
                if target and not any(
                    key in arguments for key in ("host", "asset", "target", "device")
                ):
                    arguments["host"] = target
                source = str(candidate.get("source") or "")
                tier = (
                    "redis" if source in {"redis", "graph"} else
                    "checkmk" if source.startswith("checkmk") else
                    "snmp_netconf" if "snmp" in source or "netconf" in source else
                    "ssh" if "ssh" in source else ""
                )
                rank = self.source_priority.index(tier) if tier in self.source_priority else len(self.source_priority)
                ranked.setdefault(data_path, []).append((
                    rank,
                    CollectorCall(
                        name=str(candidate["tool"]),
                        arguments=arguments,
                        information_kind=request.information_kind,
                        reason=request.reason,
                        data_path=data_path,
                        required=(
                            node.get("collection_policy") == "mandatory_when_requested"
                        ),
                        source_tier=tier,
                    ),
                ))
        result: list[CollectorCall] = []
        for choices in ranked.values():
            choices.sort(key=lambda item: item[0])
            primary = choices[0][1]
            result.append(replace(primary, fallbacks=tuple(call for _, call in choices[1:])))
        return result

    @classmethod
    def _fetch_nodes_for_paths(
        cls,
        card: Mapping[str, Any],
        requested_paths: Sequence[str],
    ) -> list[Mapping[str, Any]]:
        nodes: list[Mapping[str, Any]] = []

        def walk(node: Any) -> None:
            if not isinstance(node, Mapping):
                return
            if node.get("state") == "fetch" and node.get("data_path"):
                actual = str(node["data_path"])
                if any(cls.data_path_matches(item, actual) for item in requested_paths):
                    nodes.append(node)
                return
            for value in node.values():
                walk(value)

        walk(card)
        return nodes

    @staticmethod
    def data_path_matches(requested: str, actual: str) -> bool:
        expected = str(requested).strip()
        aliases = {
            "logs.system.syslog": "logs.system.lines",
            "logs.system.journal": "logs.system.lines",
        }
        expected = aliases.get(expected, expected)
        if expected.endswith(".*"):
            return actual.startswith(expected[:-1])
        return actual == expected

    # Compatibility for callers and tests written before the public helper was
    # needed by model-facing facades.
    _data_path_matches = data_path_matches

    @classmethod
    def unresolved_data_paths(
        cls,
        understanding: RequestUnderstanding,
        calls: Sequence[CollectorCall],
    ) -> list[str]:
        planned = [call.data_path for call in calls if call.data_path]
        requested = [
            path
            for request in understanding.information_needed
            for path in request.data_paths
        ]
        return [
            path
            for path in dict.fromkeys(requested)
            if not any(cls.data_path_matches(path, actual) for actual in planned)
        ]

    def _default_calls(
        self, request: InformationRequest, target: str
    ) -> list[CollectorCall]:
        if request.information_kind == "hardware" and not target:
            return [
                CollectorCall(
                    name="get_network_inventory",
                    arguments={
                        "fields": "vendor,model,memory_mb,processor_vcpus,storage_devices",
                        "offset": 0,
                        "limit": 500,
                        **(
                            {"selector": str(request.parameters["selector"])}
                            if request.parameters.get("selector")
                            else {}
                        ),
                    },
                    information_kind=request.information_kind,
                    reason=request.reason,
                    data_path="inventory.hardware",
                )
            ]
        if request.information_kind == "service_health" and not target:
            terms = (
                request.search_query
                or request.parameters.get("search_term")
                or request.parameters.get("service_search_terms")
                or request.parameters.get("search_terms")
            )
            if isinstance(terms, list):
                terms = next((str(item) for item in terms if str(item).strip()), "")
            if str(terms or "").strip():
                query = str(terms).strip()
                return [
                    CollectorCall(
                        name="find_monitored_objects",
                        arguments={"query": query, "limit": 50},
                        information_kind=request.information_kind,
                        reason=request.reason,
                        data_path="checkmk.service.search",
                    ),
                    CollectorCall(
                        name="search_infrastructure_inventory",
                        arguments={
                            "query": query,
                            "host": "",
                            "include_hardware": True,
                            "include_topology": True,
                            "limit": 100,
                        },
                        information_kind=request.information_kind,
                        reason=request.reason,
                        data_path="topology.search",
                    ),
                ]
        result: list[CollectorCall] = []
        for configured_name in self._DEFAULTS.get(request.information_kind, ()):
            name = configured_name
            arguments = dict(request.parameters)
            if name == "get_host_context":
                if target:
                    arguments = {"host": target}
                else:
                    # Fleet scope has no valid single-host selector. Use the
                    # live aggregate instead of forwarding model prose into a
                    # strict host tool schema.
                    name = "get_monitoring_summary"
                    arguments = {}
            elif name == "get_problem_services":
                state = arguments.pop("state", "")
                service_state = arguments.pop("service_state", "")
                states = arguments.get("states") or service_state or state
                arguments = {
                    key: value
                    for key, value in arguments.items()
                    if key
                    in {
                        "states",
                        "hard_state_only",
                        "unacknowledged_only",
                        "exclude_downtime",
                        "limit",
                    }
                }
                if states:
                    arguments["states"] = states
            elif name == "get_problem_hosts":
                arguments = {
                    key: value
                    for key, value in arguments.items()
                    if key
                    in {
                        "hard_state_only",
                        "unacknowledged_only",
                        "exclude_downtime",
                        "limit",
                    }
                }
            elif name == "get_recent_state_changes":
                window = str(
                    arguments.get("window")
                    or arguments.get("time_window")
                    or ""
                ).strip().lower()
                minutes = arguments.get("minutes")
                if minutes is None and is_today_window(window):
                    minutes = today_window_minutes(self.timezone_name)[0]
                if minutes is None and window:
                    match = re.fullmatch(r"(\d+)\s*([mhd])", window)
                    if match:
                        amount, unit = int(match.group(1)), match.group(2)
                        minutes = amount * {"m": 1, "h": 60, "d": 1440}[unit]
                arguments = {
                    key: value
                    for key, value in arguments.items()
                    if key in {"problems_only", "limit"}
                }
                if minutes is not None:
                    arguments["minutes"] = minutes
            elif name == "get_downtime_problems":
                arguments = {
                    key: value
                    for key, value in arguments.items()
                    if key == "limit"
                }
            elif name == "get_topology_subgraph":
                arguments = {
                    key: value
                    for key, value in arguments.items()
                    if key in {"depth", "relations"}
                }
            elif name == "run_network_probe":
                arguments = {
                    key: value
                    for key, value in arguments.items()
                    if key in {"source", "probe", "port", "path", "scheme", "count"}
                }
            if target:
                if name == "get_topology_subgraph":
                    arguments.setdefault("asset", target)
                    arguments.setdefault("depth", 2)
                elif name == "run_network_probe":
                    arguments.setdefault("source", "monitoring")
                    arguments.setdefault("target", target)
                    arguments.setdefault("probe", "ping")
                else:
                    arguments.setdefault("host", target)
            result.append(
                CollectorCall(
                    name=name,
                    arguments=arguments,
                    information_kind=request.information_kind,
                    reason=request.reason,
                )
            )
        return result


class ContextItem(BaseModel):
    evidence_id: str
    evidence_ref: str
    source: str
    tool: str
    target: str = ""
    status: str
    observed_at: float
    fresh_until: float
    payload_hash: str
    payload_tokens: int
    part_count: int
    source_chars: int = 0
    loaded_parts: list[int] = Field(default_factory=list)
    model_view_loaded: bool = False
    model_view_tokens: int = 0


class ContextManifest(BaseModel):
    items: list[ContextItem] = Field(default_factory=list)
    total_payload_tokens: int = 0
    loaded_payload_tokens: int = 0
    budget_tokens: int = 0
    overflow: bool = False


@dataclass(frozen=True, slots=True)
class ContextPackage:
    text: str
    manifest: ContextManifest
    loaded_refs: tuple[str, ...]
    pending_refs: tuple[str, ...]


def _entry_value(entry: object, name: str, default: Any = "") -> Any:
    if isinstance(entry, Mapping):
        return entry.get(name, default)
    return getattr(entry, name, default)


def _pending_part_overview(refs: Iterable[str]) -> str:
    """Name the next readable part per source without listing every part."""

    grouped: dict[str, dict[str, Any]] = {}
    for ref in refs:
        source, marker, suffix = ref.rpartition(":part:")
        if not marker or not suffix.isdigit():
            continue
        item = grouped.setdefault(source, {"evidence_ref": source, "remaining_parts": 0})
        item["remaining_parts"] += 1
        if "next_part" not in item or int(suffix) < item["next_part"]:
            item["next_part"] = int(suffix)
            item["next_ref"] = ref
    return json.dumps(list(grouped.values()), ensure_ascii=False, separators=(",", ":"))


def split_evidence_payload(
    payload: str, max_tokens: int, chars_per_token: float
) -> list[str]:
    """Page exact source text; joining all pages reconstructs the original."""

    if estimate_tokens(payload, chars_per_token=chars_per_token) <= max_tokens:
        return [payload]
    # Re-encoding JSON keys as separate objects changes the evidence bytes and
    # makes page boundaries ambiguous. Preserve the original text everywhere.
    units = payload.splitlines(keepends=True) or [payload]

    parts: list[str] = []
    current = ""
    for unit in units:
        if estimate_tokens(unit, chars_per_token=chars_per_token) > max_tokens:
            # A large line is sliced as text. Individual pages need not parse as
            # JSON; the evidence manifest gives their order and original hash.
            max_chars = max(1, int(max_tokens * chars_per_token))
            slices = [
                unit[index : index + max_chars]
                for index in range(0, len(unit), max_chars)
            ]
        else:
            slices = [unit]
        for item in slices:
            candidate = current + item
            if (
                current
                and estimate_tokens(candidate, chars_per_token=chars_per_token)
                > max_tokens
            ):
                parts.append(current)
                current = item
            else:
                current = candidate
    if current:
        parts.append(current)
    result = parts or [payload]
    assert_lossless_parts(payload, result)
    return result


class ContextPacker:
    """Package visible evidence into one pass while naming every pending part."""

    def __init__(
        self, *, chars_per_token: float = 3.0, part_tokens: int = 4_096
    ) -> None:
        self.chars_per_token = chars_per_token
        self.part_tokens = max(128, part_tokens)

    def pack(
        self,
        entries: Iterable[object],
        *,
        budget_tokens: int,
        already_loaded: Iterable[str] = (),
        static_snapshot: StaticTopologySnapshot | None = None,
        require_raw: bool = False,
    ) -> ContextPackage:
        budget_tokens = max(1, int(budget_tokens))
        loaded_before = set(already_loaded)
        prepared: list[tuple[ContextItem, list[str], str | None]] = []
        for entry in entries:
            if (
                str(_entry_value(entry, "name")) == "consult_model"
                or not bool(_entry_value(entry, "visible_to_model", False))
                or str(_entry_value(entry, "status")) != "ok"
            ):
                continue
            payload = str(_entry_value(entry, "payload"))
            assert_payload_hash(payload, str(_entry_value(entry, "payload_hash")))
            parts = split_evidence_payload(
                payload, self.part_tokens, self.chars_per_token
            )
            model_view = (
                project_static_model_view(
                    payload,
                    static_snapshot,
                    evidence_ref=str(_entry_value(entry, "evidence_ref")),
                )
                if static_snapshot is not None and not require_raw else None
            )
            item = ContextItem(
                evidence_id=str(_entry_value(entry, "evidence_id")),
                evidence_ref=str(_entry_value(entry, "evidence_ref")),
                source=str(_entry_value(entry, "source")),
                tool=str(_entry_value(entry, "name")),
                target=str(_entry_value(entry, "target")),
                status=str(_entry_value(entry, "status")),
                observed_at=float(_entry_value(entry, "fetched_at", 0.0)),
                fresh_until=float(_entry_value(entry, "fresh_until", 0.0)),
                payload_hash=str(_entry_value(entry, "payload_hash")),
                payload_tokens=estimate_tokens(
                    payload, chars_per_token=self.chars_per_token
                ),
                part_count=len(parts),
                source_chars=len(payload),
            )
            prepared.append((item, parts, model_view.text if model_view else None))

        # Smaller records, notably fresh health checks, must be visible before
        # multi-host graphs consume the pass. Sorting is stable among peers.
        prepared.sort(key=lambda item: item[0].payload_tokens)

        inventory = [
            {
                "evidence_id": item.evidence_id,
                "source": item.source,
                "tool": item.tool,
                "target": item.target,
                "tokens": item.payload_tokens,
                "parts": item.part_count,
            }
            for item, _, _ in prepared
        ]
        header = (
            "CONTEXT MANIFEST\n"
            "All evidence remains authoritative in the registry. Loaded parts follow; "
            "pending parts were not silently discarded and may be requested in a later pass.\n"
            + json.dumps(inventory, ensure_ascii=False, separators=(",", ":"))
        )
        all_refs = [
            f"{item.evidence_ref}:part:{index}"
            for item, parts, _ in prepared
            for index in range(1, len(parts) + 1)
            if f"{item.evidence_ref}:part:{index}" not in loaded_before
        ]
        initial_status = (
            "CONTEXT COVERAGE\n"
            f"loaded_parts={len(loaded_before)} pending_parts={len(all_refs)} "
            "loaded_payload_tokens=0 "
            f"total_payload_tokens={sum(item.payload_tokens for item, _, _ in prepared)}\n"
            "Next pending part per source:\n" + _pending_part_overview(all_refs)
        )
        used = estimate_tokens(
            f"{header}\n\n{initial_status}",
            chars_per_token=self.chars_per_token,
        )
        blocks: list[str] = []
        loaded_refs: list[str] = []
        pending_refs: list[str] = []
        loaded_tokens = 0

        if used > budget_tokens:
            manifest = ContextManifest(
                items=[item for item, _, _ in prepared],
                total_payload_tokens=sum(item.payload_tokens for item, _, _ in prepared),
                loaded_payload_tokens=0,
                budget_tokens=budget_tokens,
                overflow=bool(all_refs),
            )
            compact = (
                "CONTEXT MANIFEST\n"
                f"No evidence payload fits this pass: items={len(prepared)} "
                f"pending_parts={len(all_refs)} budget_tokens={budget_tokens}. "
                "The complete manifest remains in the evidence registry; use "
                "read_evidence_parts starting with the named next_ref.\n"
                + _pending_part_overview(all_refs)
            )
            if (
                estimate_tokens(compact, chars_per_token=self.chars_per_token)
                > budget_tokens
            ):
                compact = ""
            return ContextPackage(
                text=compact,
                manifest=manifest,
                loaded_refs=(),
                pending_refs=tuple(all_refs),
            )

        for item, parts, model_view in prepared:
            if model_view is not None:
                view_ref = f"{item.evidence_ref}:view"
                if view_ref in loaded_before:
                    item.model_view_loaded = True
                    loaded_refs.append(view_ref)
                    continue
                view_block = (
                    f"[{item.evidence_id}] model_view=static-model-view-v1 "
                    f"source={item.source} tool={item.tool} target={item.target or '-'} "
                    f"observed_at={item.observed_at:.3f} source_hash={item.payload_hash}\n"
                    f"result=\n{model_view}"
                )
                view_cost = estimate_tokens(
                    view_block, chars_per_token=self.chars_per_token
                )
                if used + view_cost <= budget_tokens:
                    blocks.append(view_block)
                    item.model_view_loaded = True
                    item.model_view_tokens = estimate_tokens(
                        model_view, chars_per_token=self.chars_per_token
                    )
                    loaded_refs.append(view_ref)
                    used += view_cost
                    loaded_tokens += item.model_view_tokens
                    logger.info(
                        "STATIC_TOPOLOGY_DEDUP %s",
                        json.dumps({
                            "status": "referenced_prefetch",
                            "tool": item.tool,
                            "evidence_ref": item.evidence_ref,
                            "original_chars": item.source_chars,
                            "delivered_chars": len(model_view),
                            "sha256": static_snapshot.sha256 if static_snapshot else "",
                            "source_hash": item.payload_hash,
                        }, sort_keys=True),
                    )
                    continue
            delivered_chars = 0
            pending_before = len(pending_refs)
            for index, payload_part in enumerate(parts, start=1):
                part_ref = f"{item.evidence_ref}:part:{index}"
                if part_ref in loaded_before:
                    item.loaded_parts.append(index)
                    loaded_refs.append(part_ref)
                    continue
                block = (
                    f"[{item.evidence_id}] part={index}/{len(parts)} "
                    f"source={item.source} tool={item.tool} target={item.target or '-'} "
                    f"observed_at={item.observed_at:.3f} hash={item.payload_hash}\n"
                    f"result=\n{payload_part}"
                )
                cost = estimate_tokens(block, chars_per_token=self.chars_per_token)
                if used + cost <= budget_tokens:
                    blocks.append(block)
                    item.loaded_parts.append(index)
                    loaded_refs.append(part_ref)
                    used += cost
                    delivered_chars += len(payload_part)
                    loaded_tokens += estimate_tokens(
                        payload_part, chars_per_token=self.chars_per_token
                    )
                else:
                    pending_refs.append(part_ref)
            if static_snapshot is not None:
                logger.info(
                    "STATIC_TOPOLOGY_DEDUP %s",
                    json.dumps({
                        "status": "partial_prefetch" if len(pending_refs) > pending_before
                                  else "original_prefetch",
                        "reason": "raw_required" if require_raw else
                                  "no_verified_saving" if model_view is None else
                                  "view_exceeds_budget",
                        "tool": item.tool,
                        "evidence_ref": item.evidence_ref,
                        "original_chars": item.source_chars,
                        "delivered_chars": delivered_chars,
                        "sha256": static_snapshot.sha256,
                        "source_hash": item.payload_hash,
                    }, sort_keys=True),
                )

        manifest = ContextManifest(
            items=[item for item, _, _ in prepared],
            total_payload_tokens=sum(item.payload_tokens for item, _, _ in prepared),
            loaded_payload_tokens=loaded_tokens,
            budget_tokens=budget_tokens,
            overflow=bool(pending_refs),
        )
        status = (
            "CONTEXT COVERAGE\n"
            f"loaded_parts={len(loaded_refs)} pending_parts={len(pending_refs)} "
            f"loaded_payload_tokens={loaded_tokens} "
            f"total_payload_tokens={manifest.total_payload_tokens} "
            f"reference_views={sum(item.model_view_loaded for item, _, _ in prepared)}\n"
            "Next pending part per source:\n"
            + _pending_part_overview(pending_refs)
        )
        text = "\n\n".join([header, status, *blocks])
        return ContextPackage(
            text=text,
            manifest=manifest,
            loaded_refs=tuple(loaded_refs),
            pending_refs=tuple(pending_refs),
        )


def context_window_notice(package: ContextPackage, *, model_context_length: int) -> str:
    """Human-readable, factual notice when one simultaneous pass is insufficient."""

    if not package.pending_refs:
        return ""
    minimum = model_context_length + (
        package.manifest.total_payload_tokens - package.manifest.loaded_payload_tokens
    )
    return (
        "The current model window cannot hold all relevant evidence simultaneously. "
        f"The broker loaded {package.manifest.loaded_payload_tokens} of approximately "
        f"{package.manifest.total_payload_tokens} evidence tokens. Remaining evidence "
        "is retained for subsequent passes. A model profile with an effective window "
        f"of approximately {minimum} tokens would allow a single-pass comparison."
    )
