"""Adaptive request understanding and loss-aware evidence packing.

The broker does not decide what the model is allowed to think.  It translates
free-form requests into a typed information need, keeps an inventory of all
available evidence, and delivers that evidence within the selected model's
actual context budget.  Evidence that does not fit remains named in the
manifest so a later model pass can request it instead of silently losing it.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError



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
    reason: str = Field(default="", max_length=2_000)
    target: str = Field(
        default="",
        max_length=512,
        description="Exact host, service, interface, or asset identifier when known.",
    )
    parameters: dict[str, Any] = Field(default_factory=dict)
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


def understanding_prompt(
    user_text: str,
    *,
    language: str = "xx",
    route_hint: Mapping[str, Any] | None = None,
    conversation_tail: Sequence[str] = (),
) -> str:
    """Build the small, tool-free prompt used to understand a free-form request."""

    schema = RequestUnderstanding.model_json_schema()
    return (
        "You are the request-understanding stage of an infrastructure assistant. "
        "Interpret the user's objective; do not answer it and do not claim that any "
        "infrastructure fact is true. For an investigation, name every category of "
        "information that would help, even when it may require several context passes. "
        "The runtime will map information needs to available read-only collectors. "
        "For dynamic evidence, populate data_paths with stable names from these "
        "families: system.summary, hardware.live, storage.summary, "
        "network.interfaces, logs.system.*, diagnostics.*, zfs.*, "
        "topology.subgraph, network.path_probe, junos.diagnostics.*, "
        "junos.configuration.*, and pfsense.configuration.*. "
        "Request every relevant path; the runtime validates it against the target "
        "passport and executes it mandatorily. "
        "Return one JSON object matching the supplied schema, without markdown.\n\n"
        f"Detected language: {language}\n"
        "Deterministic routing hint (advisory only):\n"
        f"{json.dumps(dict(route_hint or {}), ensure_ascii=False, default=str)}\n\n"
        "Recent conversation tail:\n"
        f"{json.dumps(list(conversation_tail)[-4:], ensure_ascii=False)}\n\n"
        f"Current user request:\n{user_text}\n\n"
        "JSON schema:\n"
        f"{json.dumps(schema, ensure_ascii=False, default=str)}"
    )


_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.I)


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


def explicit_dynamic_data_paths(user_text: str) -> tuple[str, ...]:
    """Return mandatory live-data paths for unambiguous user wording.

    This compatibility layer covers explicit data names. Semantic request
    understanding may add more paths, but it cannot remove these requirements.
    """

    text = str(user_text or "").casefold()
    paths: list[str] = []

    zfs_terms = (
        "zfs",
        "zpool",
        "dataset",
        "snapshot",
        "arc",
        "l2arc",
        "датасет",
        "снимк",
    )
    if any(term in text for term in zfs_terms):
        zfs_views = (
            (("dataset", "датасет"), "zfs.datasets"),
            (("snapshot", "снимк"), "zfs.snapshots"),
            (
                (
                    "pool option",
                    "pool setting",
                    "zpool option",
                    "параметр пула",
                    "настройк пула",
                ),
                "zfs.pool_properties",
            ),
            (
                (
                    "compression",
                    "recordsize",
                    "dedup",
                    "сжат",
                    "компресс",
                ),
                "zfs.properties",
            ),
            (
                (
                    "performance",
                    "iostat",
                    "arc",
                    "l2arc",
                    "производител",
                ),
                "zfs.performance",
            ),
        )
        for terms, path in zfs_views:
            if any(term in text for term in terms):
                paths.append(path)
        if not paths:
            paths.append("zfs.summary")

    log_terms = (
        "syslog",
        "journal",
        "journalctl",
        "dmesg",
        "log line",
        "лог",
        "журнал",
    )
    if any(term in text for term in log_terms):
        line_terms = (
            "all",
            "line",
            "event",
            "все",
            "строк",
            "событ",
        )
        paths.append(
            "logs.system.lines"
            if any(term in text for term in line_terms)
            else "logs.system.anomalies"
        )

    explicit_groups = (
        (
            ("network interface", "interfaces", "interface", "интерфейс"),
            "network.interfaces",
        ),
        (
            (
                "diskspace",
                "filesystem",
                "mount",
                "raid",
                "lvm",
                "smart",
                "storage",
                "диск",
                "файлов",
                "раздел",
            ),
            "storage.summary",
        ),
        (
            (
                "kernel",
                "operating system",
                "uptime",
                "версия ядра",
                "аптайм",
            ),
            "system.summary",
        ),
        (
            (
                "virtualization",
                "hypervisor",
                "kvm",
                "vmware",
                "виртуализац",
            ),
            "diagnostics.virtualization",
        ),
    )
    for terms, path in explicit_groups:
        if any(term in text for term in terms):
            paths.append(path)

    path_terms = (
        "packet loss",
        "mtr",
        "tracepath",
        "traceroute",
        "сетевой путь",
        "потер",
    )
    if any(term in text for term in path_terms):
        paths.extend(("topology.subgraph", "network.path_probe"))

    return tuple(dict.fromkeys(paths))


def with_explicit_dynamic_requirements(
    understanding: RequestUnderstanding,
    user_text: str,
    *,
    target: str = "",
) -> RequestUnderstanding:
    """Merge code-enforced dynamic paths into model-produced understanding."""

    paths = explicit_dynamic_data_paths(user_text)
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
            reason="Explicit dynamic data requested by the user",
            data_paths=missing,
            priority=100,
        )
    )
    return merged


def understanding_destination(understanding: RequestUnderstanding) -> str:
    """Map model understanding to existing graph destinations."""

    if understanding.request_type == "conversation":
        return "conversation"
    if understanding.request_type == "infrastructure_query":
        return "infra_evidence" if len(understanding.seed_entities) == 1 else "tool_agent"
    if understanding.is_investigation:
        return "tool_agent"
    return "fallback_conversation"


@dataclass(frozen=True, slots=True)
class CollectorCall:
    name: str
    arguments: dict[str, Any]
    information_kind: str
    reason: str
    data_path: str = ""
    required: bool = True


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
            targets = self._targets(request, understanding.seed_entities)
            for target in targets:
                card = cards.get(target)
                if card is None and len(targets) == 1:
                    card = host_card
                card_calls = self._card_calls(request, card, target)
                candidates = card_calls or self._default_calls(request, target)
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
        if request.target:
            return [request.target]
        seeds = list(dict.fromkeys(item for item in seed_entities if item))
        if request.subject and request.subject in seeds:
            return [request.subject]
        if seeds:
            return seeds
        return [request.subject] if request.subject else [""]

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

        result: list[CollectorCall] = []
        for node in nodes:
            data_path = str(node.get("data_path") or "")
            for candidate in node.get("candidates") or []:
                if not isinstance(candidate, Mapping) or not candidate.get("tool"):
                    continue
                arguments = dict(candidate.get("arguments") or {})
                if target and not any(
                    key in arguments for key in ("host", "asset", "target", "device")
                ):
                    arguments["host"] = target
                result.append(
                    CollectorCall(
                        name=str(candidate["tool"]),
                        arguments=arguments,
                        information_kind=request.information_kind,
                        reason=request.reason,
                        data_path=data_path,
                        required=(
                            node.get("collection_policy")
                            == "mandatory_when_requested"
                        ),
                    )
                )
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
                if any(cls._data_path_matches(item, actual) for item in requested_paths):
                    nodes.append(node)
                return
            for value in node.values():
                walk(value)

        walk(card)
        return nodes

    @staticmethod
    def _data_path_matches(requested: str, actual: str) -> bool:
        expected = str(requested).strip()
        if expected.endswith(".*"):
            return actual.startswith(expected[:-1])
        return actual == expected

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
            if not any(cls._data_path_matches(path, actual) for actual in planned)
        ]

    def _default_calls(
        self, request: InformationRequest, target: str
    ) -> list[CollectorCall]:
        result: list[CollectorCall] = []
        for name in self._DEFAULTS.get(request.information_kind, ()):
            arguments = dict(request.parameters)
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
    loaded_parts: list[int] = Field(default_factory=list)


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


def split_evidence_payload(
    payload: str, max_tokens: int, chars_per_token: float
) -> list[str]:
    """Split at structural boundaries; never truncate a JSON document mid-token."""

    if estimate_tokens(payload, chars_per_token=chars_per_token) <= max_tokens:
        return [payload]
    try:
        value = json.loads(payload)
    except (json.JSONDecodeError, TypeError, ValueError):
        value = None

    units: list[str]
    if isinstance(value, list):
        units = [json.dumps([item], ensure_ascii=False, default=str) for item in value]
    elif isinstance(value, dict):
        units = [
            json.dumps({str(key): item}, ensure_ascii=False, default=str)
            for key, item in value.items()
        ]
    else:
        units = payload.splitlines(keepends=True) or [payload]

    parts: list[str] = []
    current = ""
    for unit in units:
        if estimate_tokens(unit, chars_per_token=chars_per_token) > max_tokens:
            # One indivisible value is represented as bounded text slices.  Each
            # slice is labelled as a part by the outer envelope, so omission is
            # explicit and the original evidence remains available by reference.
            max_chars = max(1, int(max_tokens * chars_per_token))
            slices = [unit[index : index + max_chars] for index in range(0, len(unit), max_chars)]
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
    return parts or [payload]


class ContextPacker:
    """Package visible evidence into one pass while naming every pending part."""

    def __init__(self, *, chars_per_token: float = 3.0, part_tokens: int = 4_096) -> None:
        self.chars_per_token = chars_per_token
        self.part_tokens = max(128, part_tokens)

    def pack(
        self,
        entries: Iterable[object],
        *,
        budget_tokens: int,
        already_loaded: Iterable[str] = (),
    ) -> ContextPackage:
        budget_tokens = max(1, int(budget_tokens))
        loaded_before = set(already_loaded)
        prepared: list[tuple[ContextItem, list[str]]] = []
        for entry in entries:
            if (
                str(_entry_value(entry, "name")) == "consult_model"
                or not bool(_entry_value(entry, "visible_to_model", False))
                or str(_entry_value(entry, "status")) != "ok"
            ):
                continue
            payload = str(_entry_value(entry, "payload"))
            parts = split_evidence_payload(
                payload, self.part_tokens, self.chars_per_token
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
                payload_tokens=estimate_tokens(payload, chars_per_token=self.chars_per_token),
                part_count=len(parts),
            )
            prepared.append((item, parts))

        inventory = [
            {
                "evidence_id": item.evidence_id,
                "source": item.source,
                "tool": item.tool,
                "target": item.target,
                "tokens": item.payload_tokens,
                "parts": item.part_count,
            }
            for item, _ in prepared
        ]
        header = (
            "CONTEXT MANIFEST\n"
            "All evidence remains authoritative in the registry. Loaded parts follow; "
            "pending parts were not silently discarded and may be requested in a later pass.\n"
            + json.dumps(inventory, ensure_ascii=False, separators=(",", ":"))
        )
        all_refs = [
            f"{item.evidence_ref}:part:{index}"
            for item, parts in prepared
            for index in range(1, len(parts) + 1)
            if f"{item.evidence_ref}:part:{index}" not in loaded_before
        ]
        initial_status = (
            "CONTEXT COVERAGE\n"
            f"loaded_parts={len(loaded_before)} pending_parts={len(all_refs)} "
            "loaded_payload_tokens=0 "
            f"total_payload_tokens={sum(item.payload_tokens for item, _ in prepared)}\n"
            "Pending references:\n"
            + json.dumps(all_refs, ensure_ascii=False)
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
                items=[item for item, _ in prepared],
                total_payload_tokens=sum(item.payload_tokens for item, _ in prepared),
                loaded_payload_tokens=0,
                budget_tokens=budget_tokens,
                overflow=bool(all_refs),
            )
            compact = (
                "CONTEXT MANIFEST\n"
                f"No evidence payload fits this pass: items={len(prepared)} "
                f"pending_parts={len(all_refs)} budget_tokens={budget_tokens}. "
                "The complete manifest remains in the evidence registry; use "
                "read_evidence_parts in later passes."
            )
            if estimate_tokens(
                compact, chars_per_token=self.chars_per_token
            ) > budget_tokens:
                compact = ""
            return ContextPackage(
                text=compact,
                manifest=manifest,
                loaded_refs=(),
                pending_refs=tuple(all_refs),
            )

        for item, parts in prepared:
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
                    loaded_tokens += estimate_tokens(
                        payload_part, chars_per_token=self.chars_per_token
                    )
                else:
                    pending_refs.append(part_ref)

        manifest = ContextManifest(
            items=[item for item, _ in prepared],
            total_payload_tokens=sum(item.payload_tokens for item, _ in prepared),
            loaded_payload_tokens=loaded_tokens,
            budget_tokens=budget_tokens,
            overflow=bool(pending_refs),
        )
        status = (
            "CONTEXT COVERAGE\n"
            f"loaded_parts={len(loaded_refs)} pending_parts={len(pending_refs)} "
            f"loaded_payload_tokens={loaded_tokens} "
            f"total_payload_tokens={manifest.total_payload_tokens}\n"
            "Pending references:\n"
            + json.dumps(pending_refs, ensure_ascii=False)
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
