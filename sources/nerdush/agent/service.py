# Bounded conversation graph and orchestration of one infrastructure question.
# Understanding and routing select a path; planning and collectors obtain evidence;
# response nodes verify and deliver an answer. The runtime, rather than the model, owns
# locks, state, budgets, and persistence.

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from fnmatch import fnmatchcase
from typing import Any, ClassVar

from langchain.agents import create_agent
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from nerdush.config import (
    AgentSettings,
    CollectorSourcesSettings,
    ContextBrokerSettings,
    ConversationSegmentSettings,
    ModelCandidate,
    ResilienceSettings,
)
from nerdush.context_budget import (
    calculate_input_budget,
    estimate_tokens,
    messages_tokens,
)
from nerdush.data_integrity import DataIntegrityError
from nerdush.memory import (
    ConversationSegmentManager,
    EvidenceReceiptRef,
    InvestigationWorkspaceRepository,
    OutboxJob,
    PersistenceOutbox,
    SessionRepository,
    TurnReceiptDraft,
)
from nerdush.memory.segment_manager import session_identity
from nerdush.models import ModelRegistry, ResolvedChatCandidate
from nerdush.observability import (
    RequestTimingRegistry,
    begin_model_call,
    current_llm_usage,
    current_orchestration_trace,
    current_request_id,
    emit_orchestration_baseline,
    llm_request_context,
    orchestration_trace_context,
    record_evidence_manifest,
    record_final_response,
    record_model_attempt,
    record_node_outcome,
    record_prefix,
    record_resilience_event,
    record_route_decision,
    record_understanding_provenance,
    record_understanding_usage,
)
from nerdush.routing import ActionExecutor, NlpRouter, RouteDecision
from nerdush.semantic_catalog import SemanticFieldCatalog
from nerdush.tool_runtime import (
    cache_source_enabled,
    collector_source,
    collector_source_enabled,
    current_tool_state,
    disable_model_collection,
    entry_is_fresh,
    evidence_manifest,
    lookup_compatible_entry,
    lookup_entry,
    mandatory_delegation_call,
    model_readable,
    remember_entry,
    remember_model_view,
    request_snapshot,
    set_tool_request_evidence_requirements,
    set_tool_request_language,
    tool_call_origin,
    tool_request_scope,
)

from .answer_verification import verify_numeric_answer
from .context import ConversationContext
from .context_broker import (
    CollectorRegistry,
    ContextPacker,
    InformationRequest,
    RequestUnderstanding,
    context_window_notice,
    normalize_evidence_dependencies,
    normalize_inventory_source_selection,
    normalize_service_discovery,
    parse_understanding,
    requires_complete_evidence,
    requires_target_set_resolution,
    understanding_destination,
    understanding_prompt_history,
    understanding_prompt_prefix,
    understanding_prompt_request,
    with_route_evidence_requirements,
)
from .delegation import (
    delegation_baseline_arguments,
    delegation_failure_answer,
    explicit_delegation_level,
    extract_host_candidate,
    operational_failure_answer,
)
from .evidence_correlation import correlate_switch_ports
from .model_pipeline import (
    ModelCallCandidate,
    ModelCallPipelineMiddleware,
    selected_model_candidate,
)
from .output_sanitization import sanitize_ai_message, sanitize_model_output
from .progress import (
    ProgressCallback,
    ProgressEvent,
    emit_graph_progress,
    progress_callback_scope,
    progress_phase_for_node,
    split_stream_part,
)
from .provenance import (
    build_execution_manifest,
    render_execution_manifest,
)
from .resilience import (
    RequestDeadlineExceeded,
    RetryableToolFailure,
    bounded_acquire,
    classify_failure,
    deadline_failure_answer,
    request_deadline_scope,
    retry_async,
)
from .runtime_context import AgentRuntimeContext
from .semantic_projection import Projection, project_explicit_path, project_semantic_payload
from .semantic_query import evaluate_semantic_query
from .state import AgentState
from .static_topology import StaticTopologyInvalid, build_static_topology
from .tools import INTERNAL_RUNTIME_TOOL_NAMES, _content_text
from .understanding_cache import UnderstandingSemanticCache

logger = logging.getLogger(__name__)


def _trace_leaf_paths(value: Any, prefix: str = "") -> list[str]:
    """Path names only; never retain or log the values in a diagnostic row."""
    if isinstance(value, Mapping):
        return [path for key, child in value.items()
                for path in _trace_leaf_paths(child, f"{prefix}.{key}" if prefix else str(key))]
    if isinstance(value, (list, tuple)):
        return [path for index, child in enumerate(value)
                for path in _trace_leaf_paths(child, f"{prefix}.{index}")]
    return [prefix] if prefix else []


def _resident_field_trace(
    *, host: str, field: str, paths: Sequence[str], snapshot: Any,
    row: Mapping[str, Any] | None, projected: bool, accepted: bool,
    raw_paths: Sequence[str] | None = None,
    selected_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Explain one resident requirement using the same in-process snapshot."""
    card = snapshot.cards.get(host) if snapshot is not None else None
    document = (snapshot.documents.get(str(card.get("id") or ""))
                if card is not None else None)
    facts = document.get("facts") if isinstance(document, Mapping) else None
    card_facts = card.get("facts") if isinstance(card, Mapping) else None
    fact_paths = [path for path in paths if path.startswith("facts.ansible_")]
    states = {}
    for path in fact_paths:
        root = path.split(".", 2)[1].removeprefix("ansible_")
        branch = card_facts.get(root) if isinstance(card_facts, Mapping) else None
        states[root] = (str(branch.get("state") or "unknown")
                        if isinstance(branch, Mapping) else "absent")
    if raw_paths is None:
        raw_paths = ([f"facts.{path}" for path in _trace_leaf_paths(facts)]
                     if isinstance(facts, Mapping) else [])
    if selected_paths is None:
        selected_values = row.get("values") if isinstance(row, Mapping) else None
        selected_paths = (_trace_leaf_paths(selected_values)
                          if isinstance(selected_values, Mapping) else [])
    raw_count = sum(any(fnmatchcase(path, pattern) for pattern in fact_paths)
                    for path in raw_paths)
    selected_count = sum(any(fnmatchcase(path, pattern) for pattern in paths)
                         for path in selected_paths)
    enumerations = row.get("enumerations") if isinstance(row, Mapping) else None
    known = enumerations.get("ansible_devices") if isinstance(enumerations, Mapping) else None
    sizes = {match.group(1) for path in selected_paths
             if (match := re.fullmatch(r"facts\.ansible_devices\.(.+)\.size", path))}
    missing_devices = (sorted(set(map(str, known)) - sizes)
                       if field == "host.storage.device.capacity" and isinstance(known, list)
                       else [])
    if accepted:
        reason = "covered_by_memory"
    elif projected:
        reason = "model_view_not_accepted"
    elif snapshot is None:
        reason = "resident_snapshot_unavailable"
    elif card is None:
        reason = "host_card_missing"
    elif row is None:
        reason = "resident_row_missing"
    elif missing_devices:
        reason = "enumerated_devices_without_size"
    elif selected_count:
        reason = "selected_value_not_covered_by_projector"
    elif raw_count:
        reason = "document_value_not_selected"
    elif any(state == "value" for state in states.values()):
        reason = "card_branch_value_but_field_path_absent"
    elif not isinstance(document, Mapping) and fact_paths:
        reason = "hardware_document_missing"
    else:
        reason = "field_not_present_in_resident_card"
    return {
        "host": host, "field": field, "card_present": card is not None,
        "hardware_document_present": isinstance(document, Mapping),
        "card_fact_states": states, "document_path_count": raw_count,
        "resident_path_count": selected_count,
        "known_devices": len(known) if field == "host.storage.device.capacity"
                         and isinstance(known, list) else None,
        "missing_device_names": missing_devices,
        "projected": projected, "accepted": accepted, "reason": reason,
    }


def _text_fingerprint(value: str) -> str:
    """Return a short, content-free request correlation fingerprint."""

    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _resident_answer_trace(
    entries: Sequence[Any], *, dynamic_context: str, model_prompt: str, static_prefix: str,
    answer: str, loaded_refs: Sequence[str], pending_refs: Sequence[str],
    later_loaded_refs: Sequence[str] = (), model_tool_context: str = "",
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Trace resident semantic facts through the packed prompt and final text.

    Exact string checks are diagnostic only: the model may convert units or
    paraphrase a value. Never interpret a missing literal as a missing fact.
    """
    observations: list[tuple[Any, Mapping[str, Any]]] = []
    for entry in entries:
        if entry.source != "resident_host_card" or not model_readable(entry):
            continue
        try:
            document = json.loads(entry.payload)
        except (TypeError, ValueError):
            continue
        for observation in document.get("observations", ()):
            if isinstance(observation, Mapping) and observation.get("values"):
                observations.append((entry, observation))

    lines = answer.splitlines()
    later_loaded = set(later_loaded_refs)
    details: list[dict[str, Any]] = []
    for entry, observation in observations:
        host, field = str(observation.get("host") or ""), str(observation.get("field") or "")
        if not host or not field:
            continue
        host_pattern = re.compile(r"(?<![\w.\-])" + re.escape(host) + r"(?![\w.\-])", re.I)
        answer_lines = [line for line in lines if host_pattern.search(line)]
        if not answer_lines:
            continue
        serialized = json.dumps(observation, ensure_ascii=False, separators=(",", ":"), default=str)
        values = [item for item in observation["values"] if isinstance(item, Mapping)]
        initial_parts = [ref for ref in loaded_refs if ref.startswith(entry.evidence_ref + ":")]
        pending_parts = [ref for ref in pending_refs if ref.startswith(entry.evidence_ref + ":")]
        late_parts = [ref for ref in pending_parts if ref in later_loaded]
        details.append({
            "host": host,
            "field": field,
            "evidence_id": entry.evidence_id,
            "observation_in_dynamic_context": serialized in dynamic_context,
            "observation_in_model_prompt": serialized in model_prompt,
            "initial_loaded_parts": len(initial_parts),
            "initial_pending_parts": len(pending_parts),
            "later_loaded_parts": len(late_parts),
            "final_pending_parts": len(pending_parts) - len(late_parts),
            "entire_evidence_delivered": bool(initial_parts or late_parts)
                and len(pending_parts) == len(late_parts),
            "observation_in_tool_messages": serialized in model_tool_context,
            "values": [{
                "path": str(item.get("path") or ""),
                "sha256": hashlib.sha256(str(item.get("value")).encode("utf-8")).hexdigest()[:16],
                "literal_in_dynamic_context": str(item.get("value")) in dynamic_context,
                "literal_in_model_prompt": str(item.get("value")) in model_prompt,
                "literal_in_static_prefix": str(item.get("value")) in static_prefix,
                "literal_in_tool_messages": str(item.get("value")) in model_tool_context,
                "literal_in_answer": str(item.get("value")) in answer,
            } for item in values],
            "answer_lines": answer_lines,
        })
    summary = {
        "resident_observations": len(observations),
        "answer_fields_traced": len(details),
        "answer_hosts_traced": len({detail["host"] for detail in details}),
        "observations_in_dynamic_context": sum(detail["observation_in_dynamic_context"] for detail in details),
        "fields_with_entire_evidence_delivered": sum(detail["entire_evidence_delivered"] for detail in details),
        "fields_with_final_pending_parts": sum(detail["final_pending_parts"] > 0 for detail in details),
    }
    return summary, details


async def _reserve_host_probe(
    redis, *, prefix: str, host: str, request_id: str, interval_seconds: int
) -> bool:
    """Share one per-host live collection budget across requests and sources."""
    fingerprint = hashlib.sha256(host.casefold().encode()).hexdigest()[:24]
    key = f"{prefix}:host-probe-budget:v1:{fingerprint}"
    if await redis.set(key, request_id, nx=True, ex=interval_seconds):
        return True
    return await redis.get(key) == request_id


# Extract the stable message fields used to recognize an already-seen turn.
def _message_fingerprint(message) -> dict:
    return {
        "type": type(message).__name__,
        "role": getattr(message, "type", None),
        "content": _content_text(getattr(message, "content", "")),
        "tool_calls": getattr(message, "tool_calls", None),
        "tool_call_id": getattr(message, "tool_call_id", None),
    }


# Hash the serialized prompt prefix for cache and provenance comparisons.
def _prefix_hash(messages: list) -> str:
    payload = json.dumps(
        [_message_fingerprint(message) for message in messages],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _provider_turn_tail(
    result_messages: list,
    current_user: HumanMessage,
) -> list:
    """Return generated provider messages after the current user message."""

    current_index = -1
    current_id = getattr(current_user, "id", None)
    if current_id:
        for index, message in enumerate(result_messages):
            if (
                isinstance(message, HumanMessage)
                and getattr(message, "id", None) == current_id
            ):
                current_index = index

    if current_index < 0:
        for index in range(len(result_messages) - 1, -1, -1):
            message = result_messages[index]
            if (
                isinstance(message, HumanMessage)
                and message.content == current_user.content
            ):
                current_index = index
                break

    if current_index < 0:
        # Some wrappers return only newly generated messages instead of the
        # complete agent state. Preserve those messages rather than dropping
        # the tool exchange; the next checkpoint still remains valid.
        generated_only = [
            message
            for message in result_messages
            if isinstance(message, (AIMessage, ToolMessage))
        ]
        if generated_only:
            return generated_only
        raise RuntimeError("Cannot locate current user message in tool-agent result")

    return [
        message
        for message in result_messages[current_index + 1 :]
        if isinstance(message, (AIMessage, ToolMessage))
    ]


def _delegation_payload(messages: list) -> dict | None:
    """Return the latest success or failure envelope from consult_model."""

    for message in reversed(messages):
        if not isinstance(message, ToolMessage):
            continue
        try:
            payload = json.loads(_content_text(message.content))
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and "delegated_final" in payload:
            if payload.get("delegated_final") is True:
                answer = str(payload.get("answer", "")).strip()
                if not answer:
                    continue
                return {**payload, "answer": answer}
            return payload
    return None


def _delegated_final_payload(messages: list) -> dict | None:
    """Return a successful delegated-final envelope, if present."""

    payload = _delegation_payload(messages)
    if payload is not None and payload.get("delegated_final") is True:
        return payload
    return None


# Recognize messages produced by the delegated consultation path.
def _is_delegation_message(message) -> bool:
    if isinstance(message, ToolMessage):
        if getattr(message, "name", None) == "consult_model":
            return True
        try:
            payload = json.loads(_content_text(message.content))
        except (TypeError, ValueError):
            return False
        return isinstance(payload, dict) and "delegated_final" in payload
    if isinstance(message, AIMessage):
        return any(
            str(call.get("name", "")) == "consult_model"
            for call in (getattr(message, "tool_calls", None) or [])
        )
    return False


def _canonical_final_tail(messages: list, answer: str, **metadata: object) -> list:
    """Keep ordinary tool evidence but replace generated/delegation final text."""

    tail = [
        message
        for message in messages
        if not _is_delegation_message(message)
        and (
            isinstance(message, ToolMessage)
            or bool(getattr(message, "tool_calls", None))
        )
    ]
    tail.append(AIMessage(content=answer, additional_kwargs=dict(metadata)))
    return tail


def _canonical_transcript(messages: list) -> list:
    """Keep only user turns and final assistant answers in durable L1 state."""

    return [
        message
        for message in messages
        if isinstance(message, HumanMessage)
        or (
            isinstance(message, AIMessage)
            and bool(_content_text(message.content).strip())
            and not getattr(message, "tool_calls", None)
        )
    ]


class AgentService:
    """Conversation continuity, tool-capable model execution, and provider fallback.

    The main model receives one combined behavioral prompt and adapts directly
    to the current request while retaining direct access to the configured tools.
    """

    # Initialize AgentService from the supplied settings and collaborators.
    def __init__(
        self,
        *,
        settings: AgentSettings,
        models: ModelRegistry,
        sessions: SessionRepository,
        tools: list,
        understanding_cache: UnderstandingSemanticCache | None = None,
        request_timings: RequestTimingRegistry | None = None,
        segment_manager: ConversationSegmentManager | None = None,
        persistence_outbox: PersistenceOutbox | None = None,
        nlp_router: NlpRouter | None = None,
        investigation_workspaces: InvestigationWorkspaceRepository | None = None,
        topology_repository=None,
        semantic_catalog: SemanticFieldCatalog | None = None,
        shadow_router: NlpRouter | None = None,  # backward-compatible injection alias
        checkpointer=None,
    ) -> None:
        self.settings = settings
        self.resilience = getattr(settings, "resilience", ResilienceSettings())
        self.models = models
        self.sessions = sessions
        self._tools_by_name = {tool.name: tool for tool in tools}
        self.tools = [
            tool for tool in tools if tool.name not in INTERNAL_RUNTIME_TOOL_NAMES
        ]
        self.understanding_cache = understanding_cache
        self.segment_manager = segment_manager
        self.persistence_outbox = persistence_outbox
        self.nlp_router = nlp_router or shadow_router
        self.investigation_workspaces = investigation_workspaces
        self.topology_repository = topology_repository
        self.semantic_catalog = semantic_catalog or SemanticFieldCatalog.load_default()
        self.context_broker = getattr(
            settings, "context_broker", ContextBrokerSettings()
        )
        source_settings = getattr(
            self.context_broker, "collector_sources", CollectorSourcesSettings()
        )
        self.enabled_collector_sources = frozenset(
            name for name, enabled in source_settings.model_dump().items()
            if enabled
        )
        self.conversation_segments = getattr(
            settings, "conversation_segments", ConversationSegmentSettings()
        )
        topology_settings = getattr(topology_repository, "settings", None)
        self.collector_registry = CollectorRegistry(
            source_priority=self.context_broker.evidence_source_priority,
            semantic_catalog=self.semantic_catalog,
            timezone_name=str(
                getattr(
                    topology_settings,
                    "discovery_schedule_timezone",
                    "Asia/Jerusalem",
                )
            )
        )
        # A part must fit alongside its metadata inside the space reserved for
        # a tool exchange. The same chunk size is used for packing and reading.
        self.evidence_part_tokens = min(
            self.context_broker.evidence_part_tokens,
            max(128, self.conversation_segments.tool_result_reserve_tokens // 2),
        )
        self.context_packer = ContextPacker(
            chars_per_token=self.conversation_segments.chars_per_token,
            part_tokens=self.evidence_part_tokens,
        )
        self.action_executor: ActionExecutor | None = None
        self.checkpointer = checkpointer
        self.request_timings = request_timings or RequestTimingRegistry()
        self.system_prompt = models.defaults.system_prompt
        self._agents: dict[str, object] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_users: dict[str, int] = {}
        self._locks_guard = asyncio.Lock()
        self._request_semaphore = asyncio.Semaphore(
            getattr(settings, "max_concurrent_requests", 2)
        )

        builder = StateGraph(AgentState)
        builder.add_node(
            "load_context", self._observed_node("load_context", self._load_context)
        )
        builder.add_node(
            "detect_language",
            self._observed_node("detect_language", self._detect_language_node),
        )
        builder.add_node(
            "route_request",
            self._observed_node("route_request", self._route_request_node),
        )
        builder.add_node(
            "understand_request",
            self._observed_node("understand_request", self._understand_request_node),
        )
        builder.add_node(
            "clarify_request",
            self._observed_node("clarify_request", self._clarify_request_node),
        )
        builder.add_node(
            "execute_action",
            self._observed_node("execute_action", self._execute_action_node),
        )
        builder.add_node(
            "resolve_target",
            self._observed_node("resolve_target", self._resolve_target_node),
        )
        builder.add_node(
            "collect_evidence",
            self._observed_node("collect_evidence", self._collect_evidence_node),
        )
        builder.add_node(
            "plan_context",
            self._observed_node("plan_context", self._plan_context_node),
        )
        builder.add_node(
            "delegate", self._observed_node("delegate", self._delegate_node)
        )
        builder.add_node(
            "report_provenance",
            self._observed_node("report_provenance", self._report_provenance_node),
        )
        builder.add_node(
            "plan_response",
            self._observed_node("plan_response", self._plan_response_node),
        )
        builder.add_node(
            "prepare_prompt",
            self._observed_node("prepare_prompt", self._prepare_prompt_node),
        )
        builder.add_node("respond", self._observed_node("respond", self._respond_node))
        builder.add_node(
            "sanitize_output",
            self._observed_node("sanitize_output", self._sanitize_output_node),
        )
        builder.add_node("persist", self._observed_node("persist", self._persist))
        builder.add_edge(START, "load_context")
        builder.add_edge("load_context", "detect_language")
        builder.add_edge("detect_language", "route_request")
        builder.add_conditional_edges(
            "route_request",
            self._route_after_decision,
            {
                "conversation": "plan_response",
                "tools": "plan_response",
                "infra": "resolve_target",
                "delegation": "resolve_target",
                "provenance": "report_provenance",
                "clarification": "clarify_request",
                "action": "execute_action",
                "understand": "understand_request",
                "legacy": "plan_response",
            },
        )
        builder.add_conditional_edges(
            "understand_request",
            self._route_after_understanding,
            {
                "conversation": "plan_response",
                "tools": "plan_context",
                "infra": "resolve_target",
                "clarification": "clarify_request",
            },
        )
        builder.add_conditional_edges(
            "execute_action",
            self._route_after_action_execution,
            {"sanitize": "sanitize_output", "explain": "plan_response"},
        )
        builder.add_conditional_edges(
            "resolve_target",
            self._route_after_target_resolution,
            {
                "evidence": "collect_evidence",
                "context": "plan_context",
                "clarification": "clarify_request",
            },
        )
        builder.add_conditional_edges(
            "collect_evidence",
            self._route_after_evidence_collection,
            {
                "tool_agent": "plan_response",
                "delegate": "delegate",
            },
        )
        builder.add_edge("plan_context", "plan_response")
        builder.add_edge("plan_response", "prepare_prompt")
        builder.add_edge("prepare_prompt", "respond")
        builder.add_edge("respond", "sanitize_output")
        builder.add_edge("delegate", "sanitize_output")
        builder.add_edge("report_provenance", "sanitize_output")
        builder.add_edge("clarify_request", "sanitize_output")
        builder.add_edge("sanitize_output", "persist")
        builder.add_edge("persist", END)
        self.graph = builder.compile(checkpointer=checkpointer)

    # Wrap a graph node so progress and timing are recorded around its execution.
    def _observed_node(
        self,
        name: str,
        handler: Callable[[AgentState], Awaitable[dict]],
    ) -> Callable[[AgentState], Awaitable[dict]]:
        # Execute the wrapped graph node and record its progress and outcome.
        async def observed(state: AgentState) -> dict:
            started = time.perf_counter()
            phase = progress_phase_for_node(name)
            if phase is not None:
                emit_graph_progress(
                    ProgressEvent.create(
                        request_id=state["request_id"],
                        phase=phase,
                        status="started",
                        node=name,
                    )
                )
            try:
                deadlines = self.resilience.deadlines
                retries = self.resilience.retries
                if name == "persist":
                    # Once canonical persistence starts it is allowed to finish.
                    # Cancelling an unknown Redis transaction outcome and then
                    # retrying would risk a duplicate append.
                    result = await handler(state)
                    elapsed = time.perf_counter() - started
                    if (
                        deadlines.enabled
                        and elapsed > deadlines.persistence_warning_seconds
                    ):
                        record_resilience_event(
                            kind="persistence_overrun",
                            component="persistence",
                            operation="node.persist",
                            reason="warning_threshold_exceeded",
                        )
                        logger.warning(
                            "PERSISTENCE_OVERRUN request_id=%s seconds=%.3f",
                            state["request_id"],
                            elapsed,
                        )
                else:
                    retryable_node = name in set(retries.retryable_nodes)
                    result = await retry_async(
                        lambda: handler(state),
                        operation_name=f"node.{name}",
                        component="node",
                        max_attempts=(
                            retries.node_max_attempts
                            if retries.enabled and retryable_node
                            else 1
                        ),
                        initial_delay_seconds=retries.initial_delay_seconds,
                        max_delay_seconds=retries.max_delay_seconds,
                        timeout_seconds=(
                            deadlines.for_node(name) if deadlines.enabled else None
                        ),
                        jitter=retries.jitter,
                    )
            except Exception as exc:
                if phase is not None:
                    emit_graph_progress(
                        ProgressEvent.create(
                            request_id=state["request_id"],
                            phase=phase,
                            status="failed",
                            node=name,
                            detail=type(exc).__name__,
                        )
                    )
                record_node_outcome(
                    name=name,
                    outcome="failed",
                    error_type=type(exc).__name__,
                )
                raise
            else:
                record_node_outcome(name=name, outcome="success")
                if phase is not None:
                    emit_graph_progress(
                        ProgressEvent.create(
                            request_id=state["request_id"],
                            phase=phase,
                            status="completed",
                            node=name,
                        )
                    )
                return result
            finally:
                self.request_timings.add(
                    state["request_id"],
                    f"node.{name}",
                    time.perf_counter() - started,
                )

        return observed

    # Prepare route definitions, action executors, and the runtime tools before serving
    # turns.
    async def initialize(self) -> None:
        if self.checkpointer is not None:
            await self.checkpointer.asetup()
        if self.nlp_router is not None:
            await self.nlp_router.initialize()
            self.action_executor = ActionExecutor(
                self.nlp_router.action_definitions(), self._tools_by_name
            )
            self.action_executor.validate_runtime_tools()

    @asynccontextmanager
    async def _thread_execution_lock(self, thread_id: str):
        """Serialize a thread and remove idle lock objects after the last waiter."""

        async with self._locks_guard:
            lock = self._locks.setdefault(thread_id, asyncio.Lock())
            self._lock_users[thread_id] = self._lock_users.get(thread_id, 0) + 1
        try:
            deadlines = self.resilience.deadlines
            async with bounded_acquire(
                lock,
                operation_name="thread_lock_wait",
                timeout_seconds=(
                    deadlines.thread_lock_timeout_seconds if deadlines.enabled else None
                ),
            ):
                yield
        finally:
            async with self._locks_guard:
                remaining = self._lock_users.get(thread_id, 1) - 1
                if remaining <= 0:
                    self._lock_users.pop(thread_id, None)
                    if self._locks.get(thread_id) is lock and not lock.locked():
                        self._locks.pop(thread_id, None)
                else:
                    self._lock_users[thread_id] = remaining

    async def _detect_language_node(self, state: AgentState) -> dict:
        """Detect the input language before evaluating compiled NLP rules."""

        routing_text = self._verified_routing_text(state)

        if self.nlp_router is None:
            set_tool_request_language("xx")
            return {"detected_language": "xx", "language_confidence": None}
        try:
            language, confidence = self.nlp_router.detect_language(routing_text)
        except Exception as exc:  # noqa: BLE001 - fallback remains deterministic
            logger.warning(
                "NLP language detection unavailable error_type=%s",
                type(exc).__name__,
            )
            language, confidence = "xx", None
        if (
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,253}", routing_text)
            and any(
                character.isdigit() or character in ".:-"
                for character in routing_text
            )
        ):
            for message in reversed(state.get("messages", [])[:-1]):
                if not isinstance(message, HumanMessage):
                    continue
                previous = _content_text(message.content).strip()
                if len(previous.split()) < 3:
                    continue
                try:
                    inherited, inherited_confidence = self.nlp_router.detect_language(
                        previous
                    )
                except Exception:  # noqa: BLE001,S112 - keep current detection
                    continue
                if inherited != "xx":
                    language, confidence = inherited, inherited_confidence
                    break
        set_tool_request_language(language)
        logger.info(
            "NLP_LANGUAGE %s",
            json.dumps(
                {
                    "request_id": state["request_id"],
                    "language": language,
                    "confidence": confidence,
                    "backend": "stanza",
                },
                sort_keys=True,
            ),
        )
        return {
            "detected_language": language,
            "language_confidence": confidence,
        }

    async def _route_request_node(self, state: AgentState) -> dict:
        """Use the compiled catalog as a deterministic fast path."""

        routing_text = self._verified_routing_text(state)
        language = str(state.get("detected_language", "")).strip().lower() or None
        confidence = state.get("language_confidence")
        if self.nlp_router is None:
            decision = RouteDecision(
                path_map_version=getattr(
                    getattr(self.settings, "nlp_routing", None), "rules_version", ""
                ),
                reason="nlp_router_not_configured",
                language=language or "xx",
                language_confidence=confidence,
            )
        else:
            decision = await self.nlp_router.route(
                routing_text,
                list(state.get("messages", [])),
                language=language,
                language_confidence=confidence,
            )
        observation = decision.as_dict()
        policy = dict(observation.get("policy", {}))
        configured_level = str(policy.get("delegation_level", "")).upper()
        explicit_level = explicit_delegation_level(routing_text)
        requested_level = explicit_level or configured_level
        if explicit_level:
            # A user-level E2/E3/E4 directive is a contract, not an NLP hint.
            # Preserve the router plan but make the mandatory consultation level
            # deterministic before any model call can select a lower profile.
            policy["delegation_level"] = explicit_level
            policy["delegation_source"] = "explicit_request"
            observation["policy"] = policy
        set_tool_request_evidence_requirements(
            observation.get("evidence_requirements")
            if observation.get("decision_status") == "selected"
            and isinstance(observation.get("evidence_requirements"), Mapping)
            else None
        )
        record_route_decision(observation)
        logger.info(
            "ROUTE_DECISION request_id=%s decision=%s",
            state["request_id"],
            json.dumps(observation, sort_keys=True),
        )
        logger.info(
            "NLP_ROUTE %s",
            json.dumps(
                {
                    "request_id": state["request_id"],
                    "language": observation["language"],
                    "decision_status": observation["decision_status"],
                    "path_id": observation["path_id"],
                    "destination": observation["destination"],
                    "matched_rule_ids": observation["matched_record_ids"],
                    "route_plan_size": len(observation["route_plan"]),
                    "policy_keys": sorted(policy),
                },
                sort_keys=True,
            ),
        )
        return {
            "route_decision": observation,
            "route_plan": observation["route_plan"],
            "requested_delegation_level": requested_level,
            "delegation_evidence_required": bool(
                policy.get("requires_live_evidence", False)
            ),
        }

    def _classifier_candidates(
        self, broker: ContextBrokerSettings
    ) -> list[ResolvedChatCandidate]:
        """Resolve the request-understanding model list, or the chat defaults.

        Mirrors SegmentSummarizer._candidates(): resolve_chat_candidates()
        appends the defaults whenever the explicit request list is empty, so an
        unset classifier_models degrades to the previous behaviour exactly.
        """

        names = [str(name).strip() for name in broker.classifier_models if str(name).strip()]
        return self.models.resolve_chat_candidates(
            [ModelCandidate(model=name) for name in names],
            append_defaults=not names,
        )

    async def _understanding_host_catalog(
        self,
    ) -> tuple[dict[str, Any], ...]:
        """Return stable canonical identities for request understanding."""

        if self.topology_repository is None:
            return ()
        try:
            hosts = await self.topology_repository.host_identity_catalog(
                limit=500,
            )
        except Exception as exc:  # noqa: BLE001 - classifier remains fail-open
            logger.warning(
                "REQUEST_UNDERSTANDING_HOST_CATALOG_FAILED error_type=%s",
                type(exc).__name__,
            )
            return ()

        return tuple(hosts)

    async def _understanding_network_catalog(
        self,
    ) -> tuple[dict[str, Any], ...]:
        """Return configured network assets for request understanding."""

        if self.topology_repository is None:
            return ()
        try:
            networks = await self.topology_repository.network_identity_catalog(
                limit=100,
            )
        except Exception as exc:  # noqa: BLE001 - classifier remains fail-open
            logger.warning(
                "REQUEST_UNDERSTANDING_NETWORK_CATALOG_FAILED error_type=%s",
                type(exc).__name__,
            )
            return ()
        return tuple(networks)

    async def _normalize_network_understanding(
        self, understanding: RequestUnderstanding
    ) -> RequestUnderstanding:
        """Keep configured network IDs out of the single-host resolver path."""

        networks = await self._understanding_network_catalog()
        by_key: dict[str, str] = {}
        for network in networks:
            network_id = str(network.get("id") or "").strip()
            name = str(network.get("name") or "").strip()
            if network_id:
                by_key[network_id.casefold()] = network_id
            if name and network_id:
                by_key[name.casefold()] = network_id
        if not by_key:
            return understanding

        scoped = understanding.model_copy(deep=True)
        matched = {
            canonical
            for value in scoped.seed_entities
            if (canonical := by_key.get(str(value).strip().casefold()))
        }
        for request in scoped.information_needed:
            for value in (request.target, request.subject):
                if canonical := by_key.get(str(value).strip().casefold()):
                    matched.add(canonical)
                    parameters = dict(request.parameters)
                    parameters["network_id"] = canonical
                    request.parameters = parameters
                    if str(request.target).strip().casefold() in by_key:
                        request.target = ""
        if not matched:
            return understanding
        network_is_only_a_host_selector = any(
            request.parameters.get("network_id")
            and (
                request.scope in {"set", "fleet"}
                or str(request.parameters.get("scope") or "").casefold()
                in {
                    "set", "fleet", "fleet-wide", "all",
                    "matching_hosts_only", "monitored_environment",
                    "all monitored hosts",
                }
            )
            for request in scoped.information_needed
        )
        if network_is_only_a_host_selector:
            scoped.request_type = "infrastructure_query"
        elif scoped.request_type == "infrastructure_query":
            scoped.request_type = "network_diagnostics"
        return scoped

    @staticmethod
    def _normalize_monitoring_system_scope(
        understanding: RequestUnderstanding, user_text: str
    ) -> RequestUnderstanding:
        """Disambiguate the ordinary fleet phrase from the host named monitoring."""

        text = " ".join(str(user_text).casefold().split())
        fleet_phrase = any(
            phrase in text
            for phrase in (
                "monitoring system",
                "monitored environment",
                "monitored infrastructure",
                "система мониторинга",
                "системы мониторинга",
                "мониторинговая система",
            )
        )
        explicit_host = any(
            phrase in text
            for phrase in (
                "monitoring host",
                "host monitoring",
                "monitoring server",
                "server monitoring",
                "хост monitoring",
                "сервер monitoring",
            )
        )
        if not fleet_phrase or explicit_host:
            return understanding

        scoped = understanding.model_copy(deep=True)
        scoped.seed_entities = [
            item
            for item in scoped.seed_entities
            if str(item).strip().casefold() != "monitoring"
        ]
        for request in scoped.information_needed:
            if str(request.target).strip().casefold() == "monitoring":
                request.target = ""
                parameters = dict(request.parameters)
                parameters.setdefault("scope", "monitored_environment")
                request.parameters = parameters
        return scoped

    async def _understanding_entity_bindings(
        self, query_text: str
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Resolve request-local hosts for semantic-template slot binding."""

        if self.topology_repository is None:
            return (), ()
        try:
            result = await self.topology_repository.find_host_references(query_text)
        except Exception as exc:  # noqa: BLE001 - cache path is fail-open
            logger.warning(
                "REQUEST_UNDERSTANDING_ENTITY_BINDING_FAILED error_type=%s",
                type(exc).__name__,
            )
            return (), ()

        entities: list[str] = []
        mentions: list[str] = []
        for reference in result.get("references", []):
            if not isinstance(reference, Mapping) or reference.get("status") != "unique":
                continue
            mention = str(reference.get("text", "")).strip()
            if mention:
                mentions.append(mention)
            entities.extend(
                str(name).strip()
                for name in reference.get("canonical_names", [])
                if str(name).strip()
            )
        return (
            tuple(dict.fromkeys(entities)),
            tuple(dict.fromkeys(mentions)),
        )

    @staticmethod
    def _understanding_context_entities(
        history: Sequence[Mapping[str, Any]],
    ) -> tuple[str, ...]:
        """Return only the immediately preceding turn's entity bindings."""

        if not history:
            return ()
        entities = history[-1].get("seed_entities", ())
        if not isinstance(entities, Sequence) or isinstance(entities, (str, bytes)):
            return ()
        return tuple(
            dict.fromkeys(str(item).strip() for item in entities if str(item).strip())
        )

    @staticmethod
    def _understanding_history_entry(
        user_text: str,
        language: str,
        understanding: RequestUnderstanding,
        request_prompt: str,
    ) -> dict[str, Any]:
        """Serialize an evidence-free, compact understand result for later turns."""

        return {
            "user_request": " ".join(str(user_text).split()),
            "language": language,
            "request_type": understanding.request_type,
            "objective": understanding.objective,
            "seed_entities": list(understanding.seed_entities),
            "information_needed": [
                {
                    "kind": item.information_kind,
                    "target": item.target,
                    "target_kind": item.target_kind,
                    "scope": item.scope,
                    "data_paths": list(item.data_paths),
                }
                for item in understanding.information_needed
            ],
            "request_prompt": request_prompt,
            "understanding_json": understanding.model_dump_json(),
        }

    async def _understand_request_node(self, state: AgentState) -> dict:
        """Use RedisVL first, then train it from a successful tool-free LLM call."""

        broker = self.context_broker
        route_hint = dict(state.get("route_decision", {}))
        understanding: RequestUnderstanding | None = None
        understanding_source = "runtime"
        understanding_cache_entry_id = ""
        cache_probe = None
        cache_similarity: float | None = None
        context = ConversationContext.from_dict(state["context"])
        full_history = list(context.understanding_history)
        history_limit = broker.classifier_history_messages
        history = full_history[-history_limit:] if history_limit > 0 else full_history
        prompt_request = understanding_prompt_request(
            state["user_text"],
            language=str(state.get("detected_language", "xx")),
            route_hint=route_hint,
        )

        if not broker.enabled or not broker.classifier_enabled:
            understanding = RequestUnderstanding(
                request_type="conversation",
                objective=state["user_text"],
                explanation="context broker classifier disabled",
            )
        else:
            understanding_source = "llm"
            if (
                self.understanding_cache is not None
                and broker.semantic_cache.enabled
            ):
                entities, entity_mentions = (
                    await self._understanding_entity_bindings(state["user_text"])
                )
                context_entities = self._understanding_context_entities(history)
                try:
                    cache_probe = await self.understanding_cache.lookup(
                        state["user_text"],
                        language=str(state.get("detected_language", "xx")),
                        route_hint=route_hint,
                        entities=entities,
                        entity_mentions=entity_mentions,
                        conversation_context=history,
                        context_entities=context_entities,
                    )
                    if cache_probe is not None and cache_probe.hit is not None:
                        understanding = normalize_inventory_source_selection(cache_probe.hit.understanding)
                        cache_similarity = cache_probe.hit.similarity
                        understanding_source = "semantic_cache"
                        understanding_cache_entry_id = cache_probe.hit.cache_id
                        logger.info(
                            "REQUEST_UNDERSTANDING_CACHE_HIT "
                            "request_id=%s cache_id=%s similarity=%.4f "
                            "request_type=%s entities=%s",
                            state["request_id"],
                            cache_probe.hit.cache_id,
                            cache_probe.hit.similarity,
                            understanding.request_type,
                            list(understanding.seed_entities),
                        )
                    else:
                        logger.info(
                            "REQUEST_UNDERSTANDING_CACHE_MISS request_id=%s",
                            state["request_id"],
                        )
                except Exception as exc:  # noqa: BLE001 - LLM remains authoritative fallback
                    cache_probe = None
                    logger.warning(
                        "REQUEST_UNDERSTANDING_CACHE_UNAVAILABLE "
                        "request_id=%s error_type=%s",
                        state["request_id"],
                        type(exc).__name__,
                    )

            llm_succeeded = False
            if understanding is None:
                known_hosts, known_networks = await asyncio.gather(
                    self._understanding_host_catalog(),
                    self._understanding_network_catalog(),
                )
                prompt_prefix = understanding_prompt_prefix(
                    known_hosts=known_hosts,
                    known_networks=known_networks,
                    semantic_fields=self.semantic_catalog.prompt_contract(),
                )
                candidates = self._classifier_candidates(broker)
                model_call_index = begin_model_call()
                for index, candidate in enumerate(candidates):
                    try:
                        result = await self._invoke(
                            candidate,
                            [
                                self._understanding_prefix_message(
                                    candidate,
                                    prompt_prefix,
                                ),
                                *self._understanding_history_messages(
                                    candidate,
                                    history,
                                ),
                                HumanMessage(content=prompt_request),
                            ],
                            dynamic_context="",
                            catalog_context="",
                            retrieval_context="",
                            mode="plain_chat",
                            options={
                                "max_tokens": broker.classifier_max_output_tokens,
                                "temperature": broker.classifier_temperature,
                            },
                            log_profile=(
                                f"request-understanding:{candidate.label}"
                            ),
                            thread_id=state["thread_id"],
                            pipeline_candidates=[candidate],
                        )
                        understanding = normalize_inventory_source_selection(
                            parse_understanding(_content_text(result.content))
                        )
                        llm_succeeded = True
                        record_model_attempt(
                            label=f"request-understanding:{candidate.label}",
                            model=candidate.model_name,
                            connection=candidate.connection_name,
                            outcome="success",
                            model_call_index=model_call_index,
                            candidate_index=index,
                        )
                        break
                    except Exception as exc:  # noqa: BLE001 - try configured fallback
                        record_model_attempt(
                            label=f"request-understanding:{candidate.label}",
                            model=candidate.model_name,
                            connection=candidate.connection_name,
                            outcome="failed",
                            error_type=type(exc).__name__,
                            model_call_index=model_call_index,
                            candidate_index=index,
                        )
                        logger.warning(
                            "REQUEST_UNDERSTANDING_FAILED "
                            "request_id=%s candidate=%s error_type=%s",
                            state["request_id"],
                            candidate.label,
                            type(exc).__name__,
                        )
                if understanding is None:
                    understanding = RequestUnderstanding(
                        request_type="unknown",
                        objective=state["user_text"],
                        explanation="all request-understanding candidates failed",
                    )

                if (
                    llm_succeeded
                    and self.understanding_cache is not None
                    and cache_probe is not None
                ):
                    try:
                        await self.understanding_cache.store(
                            cache_probe,
                            understanding,
                        )
                    except Exception as exc:  # noqa: BLE001 - cache writes are fail-open
                        logger.warning(
                            "REQUEST_UNDERSTANDING_CACHE_STORE_FAILED "
                            "request_id=%s error_type=%s",
                            state["request_id"],
                            type(exc).__name__,
                        )

        understanding = normalize_service_discovery(understanding)
        understanding = normalize_evidence_dependencies(understanding)
        understanding = await self._normalize_network_understanding(understanding)
        understanding = self._normalize_monitoring_system_scope(
            understanding, state["user_text"]
        )
        context.understanding_history.append(
            self._understanding_history_entry(
                state["user_text"],
                str(state.get("detected_language", "xx")),
                understanding,
                prompt_request,
            )
        )

        route_requirements = (
            route_hint.get("evidence_requirements", {})
            if route_hint.get("decision_status") == "selected"
            and isinstance(route_hint.get("evidence_requirements"), Mapping)
            else {}
        )
        route_policy = (
            route_hint.get("policy", {})
            if isinstance(route_hint.get("policy"), Mapping)
            else {}
        )
        destination = understanding_destination(
            understanding,
            mandatory_data_paths=route_requirements.get("data_paths", ()),
            requires_live_evidence=bool(
                route_policy.get("requires_live_evidence", False)
            ),
        )
        policy = {
            "understanding_source": understanding_source,
            "context_profile": understanding.complexity,
            "investigation": understanding.is_investigation,
            "requires_live_evidence": understanding.request_type
            in {
                "infrastructure_query",
                "network_diagnostics",
                "incident_investigation",
                "root_cause_analysis",
            },
        }
        if cache_similarity is not None:
            policy["understanding_cache_similarity"] = round(cache_similarity, 6)

        # Deterministic route obligations are contracts the classifier/cache
        # cannot revoke.
        for key in ("delegation_level", "delegation_source"):
            value = route_policy.get(key)
            if value:
                policy[key] = value
        if route_policy.get("requires_live_evidence"):
            policy["requires_live_evidence"] = True
        delegation_policy = str(route_hint.get("delegation_policy", "") or "")
        path_prefix = {
            "semantic_cache": "cache",
            "runtime": "runtime",
        }.get(understanding_source, "llm")
        decision = {
            "decision_status": "selected",
            "path_id": f"{path_prefix}_{understanding.request_type}",
            "destination": destination,
            "reason": understanding.explanation or understanding.objective,
            "language": str(state.get("detected_language", "xx")),
            "language_confidence": state.get("language_confidence"),
            "matched_record_ids": list(route_hint.get("matched_record_ids", [])),
            "evidence_requirements": dict(route_requirements),
            "route_plan": [],
            "policy": policy,
        }
        if delegation_policy:
            decision["delegation_policy"] = delegation_policy
        workspace_payload: dict[str, Any] = {}
        if understanding.is_investigation and self.investigation_workspaces is not None:
            workspace = await self.investigation_workspaces.start_or_continue(
                state["thread_id"],
                request_type=understanding.request_type,
                objective=understanding.objective,
                original_request=state["user_text"],
                entities=understanding.seed_entities,
                symptoms=understanding.symptoms,
                assumptions=understanding.assumptions,
            )
            workspace_payload = workspace.model_dump(mode="json")
            context.active_investigation = {
                "investigation_id": workspace.investigation_id,
                "status": workspace.status,
                "request_type": workspace.request_type,
                "objective": workspace.objective,
            }

        runtime_state = current_tool_state()
        if runtime_state is not None and understanding.is_investigation:
            runtime_state.max_model_tool_calls = max(
                runtime_state.max_model_tool_calls,
                (
                    broker.deep_model_tool_calls
                    if understanding.complexity == "deep"
                    else broker.investigation_model_tool_calls
                ),
            )

        logger.info(
            "REQUEST_UNDERSTANDING request_id=%s source=%s understanding=%s",
            state["request_id"],
            understanding_source,
            understanding.model_dump_json(),
        )
        record_understanding_usage(understanding_source)
        fallback_catalog_version = (
            f"{broker.semantic_cache.catalog_version}+semantic:"
            f"{self.semantic_catalog.sha256[:16]}"
        )
        record_understanding_provenance(
            source=understanding_source,
            cache_entry_id=understanding_cache_entry_id,
            cache_similarity=cache_similarity,
            request_type=understanding.request_type,
            language=str(state.get("detected_language", "xx")),
            prompt_version=broker.semantic_cache.prompt_version,
            catalog_version=str(
                getattr(
                    self.understanding_cache,
                    "catalog_version",
                    fallback_catalog_version,
                )
                or fallback_catalog_version
            ),
            schema_version=broker.semantic_cache.schema_version,
        )
        record_route_decision(decision)
        return {
            "request_understanding": understanding.model_dump(mode="json"),
            "route_decision": decision,
            "route_plan": [],
            "context": context.as_dict(),
            "investigation_workspace": workspace_payload,
        }

    # Choose the next agent graph node after understanding.
    @staticmethod
    def _route_after_understanding(state: AgentState) -> str:
        destination = str(state.get("route_decision", {}).get("destination", ""))
        if destination == "infra_evidence" and AgentService._storage_scope_ambiguous(state):
            return "clarification"
        return {
            "conversation": "conversation",
            "fallback_conversation": "conversation",
            "tool_agent": "tools",
            "tools": "tools",
            "infra_evidence": "infra",
            "clarification": "clarification",
        }.get(destination, "conversation")

    @staticmethod
    def _storage_scope_ambiguous(state: AgentState) -> bool:
        """A filesystem total needs a mount/device or explicit all-filesystem scope."""
        payload = state.get("request_understanding", {})
        if not isinstance(payload, Mapping):
            return False
        for request in payload.get("information_needed", ()):
            if not isinstance(request, Mapping):
                continue
            if "host.filesystem.capacity" not in request.get("requested_fields", ()):
                continue
            parameters = request.get("parameters") or {}
            if not isinstance(parameters, Mapping):
                parameters = {}
            user_text = str(state.get("user_text") or "")
            if AgentService._explicit_storage_target(user_text, parameters):
                continue
            if (parameters.get("all_filesystems") or parameters.get("list_all_mounts")) and AgentService._explicit_all_filesystems(
                user_text
            ):
                continue
            return True
        return False

    @staticmethod
    def _explicit_storage_target(text: str, parameters: Mapping[str, Any]) -> bool:
        """A model-supplied mount or device must be present in the request."""

        normalized = text.casefold()
        for key in ("mount", "mountpoint", "device"):
            value = str(parameters.get(key) or "").strip().casefold()
            if not value:
                continue
            if value == "/":
                if re.search(r"(?:^|[\s(])/(?:$|[\s),.;])", normalized) or re.search(
                    r"\b(?:root|корнев\w*|שורש|raíz|raiz)\b", normalized
                ):
                    return True
            elif value in normalized:
                return True
        return False

    @staticmethod
    def _explicit_all_filesystems(text: str) -> bool:
        """Require the user's own words to authorize an itemized filesystem set.

        Understanding is a model output, so a guessed qualifier is not evidence
        of user intent. A bare request for ``disk space`` is not an explicit
        request for every local mount, even if the model sets that parameter.
        """

        normalized = " ".join(text.casefold().split())
        quantity = r"(?:all|every|each|все|всех|кажд\w*|כל|todos?|todas?|cada)"
        filesystem = (
            r"(?:file\s*systems?|mounts?|mount\s*points?|partitions?|"
            r"файлов\w*\s+систем\w*|раздел\w*|точк\w*\s+монтирован\w*|"
            r"מערכות?\s+ה?קבצים|מחיצות|נקודות?\s+עיגון|"
            r"sistemas?\s+de\s+archivos?|particiones?|montajes?|"
            r"sistemas?\s+de\s+arquivos?|partições?|montagens?)"
        )
        return bool(re.search(rf"\b{quantity}\b(?:\W+\w+){{0,3}}\W+{filesystem}\b", normalized))

    async def _plan_context_node(self, state: AgentState) -> dict:
        """Map information needs to installed collectors and run mandatory wave zero."""

        try:
            understanding = RequestUnderstanding.model_validate(
                state.get("request_understanding", {})
            )
        except (TypeError, ValueError):
            return {"context_plan": {"status": "unavailable", "calls": []}}

        # UD-owned requirements are a runtime obligation, not a model hint, and
        # this node is the single point both routes converge on: the graph node
        # reached from understand_request, and the direct call from
        # _collect_evidence_node. Merging here rather than in
        # _understand_request_node keeps the merge out of the way of that
        # caller's "no information_needed yet" default injection, which would
        # otherwise stop seeding the resolved target's current_state need.
        # The merge is idempotent, so the existing call in
        # _collect_evidence_node stays correct and simply finds nothing missing.
        #
        # No target is pinned: with an empty target CollectorRegistry._targets()
        # fans the requirement out over every seed entity, which is what a
        # multi-host request needs. _collect_evidence_node still passes its own
        # resolved target because there the scope really is one host.
        route_decision = state.get("route_decision", {})
        requirements = (
            route_decision.get("evidence_requirements", {})
            if isinstance(route_decision, Mapping)
            else {}
        )
        understanding = with_route_evidence_requirements(
            understanding,
            (
                requirements.get("data_paths", ())
                if isinstance(requirements, Mapping)
                else ()
            ),
        )

        resolved_targets = [
            str(item.get("canonical_name") or "").strip()
            for item in state.get("resolved_target", {}).get("targets", [])
            if isinstance(item, Mapping)
            and str(item.get("canonical_name") or "").strip()
        ]
        card_entities = resolved_targets or list(understanding.seed_entities)
        cards: dict[str, dict[str, Any]] = {}
        collector_limit = self.context_broker.max_concurrent_collectors
        card_semaphore = asyncio.Semaphore(collector_limit)
        # Load resident host cards for the requested entities within the collection
        # limit.
        async def load_cards(entities: Sequence[str], *, planning_only: bool = False) -> None:
            if self.topology_repository is None:
                return
            batch_loader = getattr(self.topology_repository, "planning_host_cards", None)
            if planning_only and callable(batch_loader):
                try:
                    cards.update(await batch_loader(entities))
                    return
                except Exception as exc:  # noqa: BLE001 - report uncovered fields
                    logger.warning(
                        "CONTEXT_PLANNING_CARDS_UNAVAILABLE request_id=%s "
                        "error_type=%s",
                        state["request_id"],
                        type(exc).__name__,
                    )
                    return

            # Fetch one host card and merge its verified fields into the request plan.
            async def load_card(entity: str) -> None:
                try:
                    async with card_semaphore:
                        card = await self.topology_repository.host_card(entity)
                    if card:
                        cards[entity] = card
                except Exception as exc:  # noqa: BLE001 - gap is reported below
                    logger.warning(
                        "CONTEXT_HOST_PASSPORT_UNAVAILABLE request_id=%s entity=%s "
                        "error_type=%s",
                        state["request_id"],
                        entity,
                        type(exc).__name__,
                    )

            await asyncio.gather(*(load_card(entity) for entity in entities))

        # Keep the capability-card fallback lazy. Retained values are read from
        # the resident snapshot below, without copying whole cards per host.
        defer_cards = bool(understanding.information_needed) and all(
            request.requested_fields
            and not request.data_paths
            and len(self.collector_registry._resource_fields(request))
            == len(request.requested_fields)
            for request in understanding.information_needed
            if not request.parameters.get("deferred_until_targets")
        )
        if not defer_cards:
            await load_cards(card_entities)

        for request in understanding.information_needed:
            for predicate in request.predicates:
                resolved = self.semantic_catalog.resolve(predicate.field)
                if resolved is not None and resolved[0] not in request.requested_fields:
                    request.requested_fields.append(resolved[0])
        planned = self.collector_registry.plan(
            understanding,
            host_cards=cards,
            resolved_targets=resolved_targets,
        )
        unresolved_paths = self.collector_registry.unresolved_data_paths(
            understanding,
            planned,
        )
        candidates = [
            (plan_index, candidate)
            for plan_index, item in enumerate(planned)
            for candidate in (item, *item.fallbacks)
        ]
        runnable = [
            item for item in planned
            if any(call.name in self._tools_by_name for call in (item, *item.fallbacks))
        ]
        unavailable = [item for item in planned if item not in runnable]

        semantic_requirements: set[tuple[str, str]] = set()
        query_predicates = [
            predicate
            for request in understanding.information_needed
            for predicate in request.predicates
        ]
        predicate_fields = {
            resolved[0]
            for predicate in query_predicates
            if (resolved := self.semantic_catalog.resolve(predicate.field)) is not None
        }
        for request in understanding.information_needed:
            if request.parameters.get("deferred_until_targets") or request.data_paths:
                continue
            targets = self.collector_registry._targets(
                request, understanding.seed_entities, resolved_targets=resolved_targets
            )
            semantic_requirements.update(
                (target, field)
                for field in self.collector_registry._resource_fields(request)
                for target in targets
            )
        for item in planned:
            item_targets = item.targets or ("",)
            semantic_requirements.update(
                (target, field)
                for field in item.semantic_fields
                for target in item_targets
            )
        resident_trace = getattr(
            getattr(getattr(self, "settings", None), "context_broker", None),
            "resident_trace", "off",
        )
        if resident_trace != "off":
            requested_fields = sorted({field for request in understanding.information_needed
                                       for field in request.requested_fields})
            logger.info("CONTEXT_FIELD_CONTRACT %s", json.dumps({
                "request_id": state["request_id"],
                "requested_fields": requested_fields,
                "unmapped_fields": [field for field in requested_fields
                                    if self.semantic_catalog.resolve(field) is None],
                "predicate_fields": sorted(predicate_fields),
                "search_query_present": any(bool(request.search_query)
                                            for request in understanding.information_needed),
                "search_queries": [str(request.search_query)
                                   for request in understanding.information_needed
                                   if request.search_query],
                "parameter_keys": sorted({str(key)
                                          for request in understanding.information_needed
                                          for key in request.parameters}),
                "predicate_count": len(query_predicates),
                "resolved_targets": len(resolved_targets),
                "semantic_requirements": len(semantic_requirements),
            }, sort_keys=True))
        covered_requirements: set[tuple[str, str]] = set()
        coverage_source: dict[tuple[str, str], str] = {}
        selection_status: dict[str, str] = {}
        query_observations: dict[tuple[str, str], dict[str, Any]] = {}
        query_enumerations: dict[str, dict[str, list[str]]] = {}
        conflicting_enumerations: set[tuple[str, str]] = set()

        def assess_query(projection: Projection, targets: Sequence[str]) -> Projection:
            """Join predicate facts by host and dimension across source waves."""

            if not predicate_fields:
                return projection
            document = json.loads(projection.payload)
            for row in document.get("observations", []):
                host, field = str(row.get("host")), str(row.get("field"))
                if field not in predicate_fields:
                    continue
                key = (host, field)
                previous = query_observations.get(key)
                if previous is None:
                    query_observations[key] = dict(row)
                elif isinstance(previous.get("devices"), list) and isinstance(row.get("devices"), list):
                    seen = {str(item.get("device")) for item in previous["devices"]}
                    previous["devices"].extend(
                        item for item in row["devices"]
                        if str(item.get("device")) not in seen
                    )
            for host, collections in (projection.enumerations or {}).items():
                existing = query_enumerations.setdefault(host, {})
                for collection, members in collections.items():
                    key = (host, collection)
                    if key in conflicting_enumerations:
                        continue
                    if collection in existing and existing[collection] != members:
                        existing.pop(collection)
                        conflicting_enumerations.add(key)
                    else:
                        existing[collection] = members
            combined = Projection(
                json.dumps({"observations": list(query_observations.values())},
                           ensure_ascii=False, separators=(",", ":"), default=str),
                projection.covered,
                projection.dimensional_gaps,
                query_enumerations,
            )
            assessed = evaluate_semantic_query(
                combined, catalog=self.semantic_catalog,
                predicates=query_predicates, targets=targets,
            )
            selection_status.update({
                host: outcome for host, outcome in assessed.status.items()
                if outcome != "unknown"
            })
            selected = json.loads(assessed.projection.payload)
            document["observations"] = selected["observations"] + [
                row for row in document.get("observations", [])
                if row.get("field") not in predicate_fields
                and selection_status.get(str(row.get("host"))) == "matched"
            ]
            document["selection"] = selected["selection"]
            return Projection(
                json.dumps(document, ensure_ascii=False, separators=(",", ":"), default=str),
                assessed.projection.covered,
                projection.dimensional_gaps,
                projection.enumerations,
            )

        # List field and target pairs that the current evidence has not covered.
        def outstanding() -> set[tuple[str, str]]:
            return {
                (target, field)
                for target, field in semantic_requirements - covered_requirements
                if selection_status.get(target) != "absent"
            }
        completed_plans: set[int] = set()
        outcomes: list[dict[str, Any]] = []
        source_waves: list[dict[str, Any]] = []
        invocation_results: dict[str, tuple[dict[str, Any], Any]] = {}
        semantic_dimensions = {
            field_id: request.parameters
            for request in understanding.information_needed
            for requested in request.requested_fields
            if (resolved := self.semantic_catalog.resolve(requested)) is not None
            for field_id in (resolved[0],)
        }

        # Check whether a planned collector can add missing coverage at this stage.
        def candidate_needed(plan_index: int, candidate) -> bool:
            fields = candidate.semantic_fields
            if not fields:
                return plan_index not in completed_plans
            targets = candidate.targets or ("",)
            return any(
                (target, field) not in covered_requirements
                and selection_status.get(target) != "absent"
                for field in fields
                for target in targets
            )

        def narrow_candidate(candidate):
            """Do not re-read a batch for hosts already settled by the plan."""

            if not candidate.semantic_fields or not candidate.targets:
                return candidate
            pending = tuple(
                target for target in candidate.targets
                if selection_status.get(target) != "absent"
                and any((target, field) not in covered_requirements
                        for field in candidate.semantic_fields)
            )
            if len(pending) == len(candidate.targets) or not pending:
                return candidate
            arguments = dict(candidate.arguments)
            if "hosts" in arguments and isinstance(arguments["hosts"], str):
                arguments["hosts"] = ",".join(pending)
            elif len(pending) != 1:
                return candidate
            else:
                for key in ("host", "device", "asset", "target"):
                    if key in arguments:
                        arguments[key] = pending[0]
                        break
                else:
                    return candidate
            return replace(candidate, arguments=arguments, targets=pending)

        # Select the collector lane used to limit concurrent probes by source.
        def lane_for(candidate) -> str:
            if candidate.name == "run_network_probe":
                return f"probe:{candidate.arguments.get('source', 'monitoring')}"
            resource = next(
                (
                    candidate.arguments.get(key)
                    for key in ("host", "device", "asset", "target")
                    if candidate.arguments.get(key)
                ),
                "",
            )
            return (
                f"resource:{resource}"
                if resource
                else f"batch:{candidate.source_tier or candidate.name}"
            )

        async def permit_host_probe(candidate) -> bool:
            """One shared cross-request host budget for direct live sources."""
            if candidate.source_tier not in {"snmp_netconf", "ssh"}:
                return True
            repository = self.topology_repository
            redis = getattr(repository, "redis", None)
            if redis is None:
                return True
            targets = candidate.targets or tuple(
                str(candidate.arguments.get(key))
                for key in ("host", "device", "target")
                if candidate.arguments.get(key)
            )
            targets = tuple(str(target).strip() for target in targets if str(target).strip())
            if not targets:
                logger.warning("HOST_PROBE_DEFERRED request_id=%s tier=%s reason=no_host",
                               state["request_id"], candidate.source_tier)
                return False
            interval = self.context_broker.min_expensive_host_interval_seconds
            for target in targets:
                if not await _reserve_host_probe(
                    redis, prefix=repository.prefix, host=str(target),
                    request_id=state["request_id"], interval_seconds=interval,
                ):
                    logger.info("HOST_PROBE_DEFERRED request_id=%s host=%s tier=%s",
                                state["request_id"], target, candidate.source_tier)
                    return False
            return True

        # Run one planned collector with cache reuse and host probe admission.
        async def invoke_candidate(plan_index: int, candidate):
            invocation_key = (
                f"{candidate.name}:"
                f"{json.dumps(candidate.arguments, sort_keys=True, default=str)}"
            )
            base = {
                "tool": candidate.name,
                "arguments": candidate.arguments,
                "information_kind": candidate.information_kind,
                "reason": candidate.reason,
                "data_path": candidate.data_path,
                "required": candidate.required,
                "source_tier": candidate.source_tier,
                "expected_fields": list(candidate.semantic_fields),
                "targets": list(candidate.targets),
            }
            if invocation_key in invocation_results:
                previous, entry = invocation_results[invocation_key]
                return plan_index, candidate, {**previous, **base, "deduplicated": True}, entry
            if not await permit_host_probe(candidate):
                return plan_index, candidate, {
                    **base, "status": "deferred", "error": "host_probe_budget_exhausted",
                    "evidence_id": "",
                }, None
            try:
                await self._invoke_retryable_tool(
                    candidate.name,
                    candidate.arguments,
                    cache_arguments=candidate.arguments,
                    origin="runtime-evidence",
                )
                entry = lookup_compatible_entry(candidate.name, candidate.arguments)
                result = {
                    **base,
                    "status": "ok" if entry is not None and entry.status == "ok" else "error",
                    "error": "" if entry is not None and entry.status == "ok" else "collector_error",
                    "evidence_id": entry.evidence_id if entry is not None else "",
                }
            except Exception as exc:  # noqa: BLE001 - lower tiers remain available
                entry = None
                result = {
                    **base,
                    "status": "error",
                    "error": type(exc).__name__,
                    "evidence_id": "",
                }
            invocation_results[invocation_key] = (result, entry)
            return plan_index, candidate, result, entry

        # Run one tier of the evidence plan, grouping calls by their collector lanes.
        # Coverage is reconsidered between waves to avoid unnecessary probes.
        async def execute_wave(tier: str) -> None:
            if tier != "unranked" and not collector_source_enabled(tier):
                logger.info(
                    "CONTEXT_SOURCE_DISABLED request_id=%s source_tier=%s",
                    state["request_id"], tier,
                )
                return
            selected = [
                (plan_index, narrow_candidate(candidate))
                for plan_index, candidate in candidates
                if (candidate.source_tier or "unranked") == tier
                and candidate.name in self._tools_by_name
                and collector_source_enabled(collector_source(candidate.name))
                and candidate_needed(plan_index, candidate)
            ]
            if not selected:
                return
            lanes: dict[str, list[tuple[int, Any]]] = {}
            for plan_index, candidate in selected:
                lanes.setdefault(lane_for(candidate), []).append(
                    (plan_index, candidate)
                )

            semaphore = asyncio.Semaphore(collector_limit)

            # Run the candidates in one source lane under its concurrency boundary.
            async def invoke_lane(items):
                async with semaphore:
                    needed = [
                        (plan_index, candidate)
                        for plan_index, candidate in items
                        if candidate_needed(plan_index, candidate)
                    ]
                    if tier == "ssh" and len(needed) > 1 and all(
                        candidate.name.startswith("get_linux_")
                        for _, candidate in needed
                    ):
                        # The Linux collector coalesces concurrent requests
                        # for one host into a single fixed-command SSH session.
                        return await asyncio.gather(*(
                            invoke_candidate(plan_index, candidate)
                            for plan_index, candidate in needed
                        ))
                    return [
                        await invoke_candidate(plan_index, candidate)
                        for plan_index, candidate in needed
                    ]

            before = len(covered_requirements)
            lane_results = await asyncio.gather(
                *(invoke_lane(items) for items in lanes.values())
            )
            invoked = 0
            for lane_result in lane_results:
                for plan_index, candidate, outcome, entry in lane_result:
                    invoked += 1
                    covered_now: set[tuple[str, str]] = set()
                    if entry is not None and entry.status == "ok":
                        provenance = {
                            "source": entry.source,
                            "source_tier": tier,
                            "source_tool": entry.name,
                            "observed_at": entry.fetched_at,
                            "source_hash": entry.payload_hash,
                        }
                        if candidate.semantic_fields:
                            targets = candidate.targets or ("",)
                            dimensions = next(
                                (semantic_dimensions[field] for field in candidate.semantic_fields
                                 if field in semantic_dimensions),
                                {},
                            )
                            projection = project_semantic_payload(
                                entry.payload,
                                catalog=self.semantic_catalog,
                                fields=candidate.semantic_fields,
                                targets=candidate.targets,
                                source_tier=tier,
                                dimensions=dimensions,
                                provenance=provenance,
                            )
                            projection = assess_query(projection, targets)
                            for field in candidate.semantic_fields:
                                resolved = self.semantic_catalog.resolve(field)
                                canonical = resolved[0] if resolved is not None else field
                                if targets == ("",):
                                    if any(observed_field == canonical for _, observed_field in projection.covered):
                                        covered_now.add(("", canonical))
                                else:
                                    covered_now.update(
                                        (target, canonical)
                                        for target, observed_field in projection.covered
                                        if observed_field == canonical and target in targets
                                    )
                            covered_now.update(
                                (target, field) for target in targets
                                if selection_status.get(target) in {"matched", "absent"}
                                for field in predicate_fields
                            )
                            fully_covered = (
                                len(covered_now)
                                == len(candidate.semantic_fields) * len(targets)
                            )
                            outcome["status"] = (
                                "ok" if fully_covered else "partial"
                            )
                            outcome["error"] = (
                                ""
                                if fully_covered
                                else (
                                    "partial_field_coverage"
                                    if covered_now
                                    else "field_unavailable"
                                )
                            )
                            if covered_now - covered_requirements:
                                view = remember_model_view(
                                    entry, payload=projection.payload,
                                    fields=tuple(candidate.semantic_fields),
                                )
                                if view is not None:
                                    outcome["model_evidence_id"] = view.evidence_id
                        else:
                            explicit = project_explicit_path(
                                entry.payload,
                                data_path=candidate.data_path,
                                provenance=provenance,
                            )
                            if explicit is not None:
                                view = remember_model_view(entry, payload=explicit)
                                if view is not None:
                                    completed_plans.add(plan_index)
                                    outcome["model_evidence_id"] = view.evidence_id
                    covered_requirements.update(covered_now)
                    for requirement in covered_now:
                        coverage_source.setdefault(requirement, tier)
                    outcome["covered"] = [
                        {"target": target, "field": field}
                        for target, field in sorted(covered_now)
                    ]
                    outcomes.append(outcome)
            wave = {
                "source_tier": tier,
                "invoked": invoked,
                "newly_covered": len(covered_requirements) - before,
                "remaining": len(outstanding()),
            }
            source_waves.append(wave)
            logger.info(
                "CONTEXT_SOURCE_WAVE request_id=%s source_tier=%s "
                "invoked=%s newly_covered=%s remaining=%s",
                state["request_id"],
                tier,
                wave["invoked"],
                wave["newly_covered"],
                wave["remaining"],
            )

        # One bounded, read-only pass over the resident cards precedes every
        # configured source tier. It marks coverage only when the same semantic
        # projector that handles Redis has made an addressable model view.
        # Missing values continue through the ordinary, finite source chain.
        resident_reader = getattr(self.topology_repository, "resident_semantic_rows", None)
        memory_targets = sorted({target for target, _ in semantic_requirements if target})
        memory_fields = sorted({
            field for _, field in semantic_requirements
            if field in self.semantic_catalog.document.fields
            and "redis" in self.semantic_catalog.document.fields[field].bindings
        })
        resident: dict[str, Any] = {}
        memory_projected: set[tuple[str, str]] = set()
        memory_accepted: set[tuple[str, str]] = set()
        memory_entry_created = False
        if cache_source_enabled() and callable(resident_reader) and memory_targets and memory_fields:
            try:
                paths = list(dict.fromkeys(
                    path
                    for field in memory_fields
                    for path in self.semantic_catalog.document.fields[field]
                    .bindings["redis"].result_paths
                    if path.startswith("facts.ansible_")
                ))
                resident = await resident_reader(memory_targets, fact_paths=paths)
                if resident.get("results"):
                    payload = json.dumps(resident, ensure_ascii=False, separators=(",", ":"), default=str)
                    entry = remember_entry(
                        name="resident_host_card_snapshot",
                        arguments={"generation": resident.get("generation", ""),
                                   "fields": memory_fields, "hosts": memory_targets},
                        payload=payload, payload_chars=len(payload),
                        baseline_chars=len(payload), encoding="json",
                        visible_to_model=False,
                    )
                    memory_entry_created = entry is not None
                    if entry is not None:
                        entry.source = "resident_host_card"
                        groups: dict[str, tuple[list[str], Mapping[str, Any]]] = {}
                        for field in memory_fields:
                            dimensions = semantic_dimensions.get(field, {})
                            group_key = json.dumps(dimensions, sort_keys=True, default=str)
                            if group_key not in groups:
                                groups[group_key] = ([], dimensions)
                            groups[group_key][0].append(field)
                        before_memory = len(covered_requirements)
                        for group_fields, dimensions in groups.values():
                            projection = project_semantic_payload(
                                resident, catalog=self.semantic_catalog,
                                fields=group_fields, targets=memory_targets,
                                source_tier="redis", dimensions=dimensions,
                                provenance={
                                    "source": "resident_host_card",
                                    "source_tier": "memory",
                                    "generation": resident.get("generation"),
                                    "revision": resident.get("revision"),
                                    "source_hash": entry.payload_hash,
                                },
                            )
                            projection = assess_query(projection, memory_targets)
                            memory_projected.update(projection.covered & semantic_requirements)
                            newly_covered = (projection.covered & semantic_requirements) - covered_requirements
                            if not newly_covered:
                                continue
                            view = remember_model_view(
                                entry, payload=projection.payload, fields=tuple(group_fields),
                            )
                            if view is None:
                                continue
                            covered_requirements.update(newly_covered)
                            memory_accepted.update(newly_covered)
                            for requirement in newly_covered:
                                coverage_source.setdefault(requirement, "memory")
                            outcomes.append({
                                "tool": "resident_host_card_snapshot",
                                "source_tier": "memory",
                                "status": "ok" if newly_covered else "partial",
                                "evidence_id": entry.evidence_id,
                                "model_evidence_id": view.evidence_id,
                                "expected_fields": group_fields,
                                "targets": memory_targets,
                                "covered": [
                                    {"target": target, "field": field}
                                    for target, field in sorted(newly_covered)
                                ],
                            })
                        source_waves.append({
                            "source_tier": "memory", "invoked": 0,
                            "newly_covered": len(covered_requirements) - before_memory,
                            "remaining": len(outstanding()),
                        })
            except Exception as exc:  # noqa: BLE001 - Redis remains the next tier
                logger.warning(
                    "CONTEXT_RESIDENT_SNAPSHOT_UNAVAILABLE request_id=%s error_type=%s",
                    state["request_id"], type(exc).__name__,
                )

        if resident_trace != "off":
            try:
                snapshot = getattr(self.topology_repository, "_host_card_snapshot", None)
                if snapshot is not None and resident and snapshot.generation != resident.get("generation"):
                    snapshot = None  # never compare rows against another generation
                resident_rows = {str(row.get("host")): row
                                 for row in resident.get("results", [])
                                 if isinstance(row, Mapping)}
                logger.info("RESIDENT_COVERAGE_SUMMARY %s", json.dumps({
                    "request_id": state["request_id"],
                    "mode": resident_trace,
                    "generation": resident.get("generation", ""),
                    "revision": resident.get("revision", ""),
                    "snapshot_matches": snapshot is not None,
                    "requested_hosts": len(memory_targets),
                    "resident_rows": len(resident_rows),
                    "requested_fields": memory_fields,
                    "requirements": len(semantic_requirements),
                    "projected": len(memory_projected),
                    "accepted": len(memory_accepted),
                    "uncovered": len(semantic_requirements - covered_requirements),
                    "evidence_entry_created": memory_entry_created,
                    "skip_reason": (
                        "source_disabled" if not cache_source_enabled() else
                    "reader_unavailable" if not callable(resident_reader) else
                        "no_targets" if not memory_targets else
                        "no_redis_bindings" if not memory_fields else
                        "no_resident_rows" if not resident_rows else ""
                    ),
                }, sort_keys=True))
                path_cache: dict[str, tuple[list[str], list[str]]] = {}
                for host, field in sorted(semantic_requirements):
                    accepted = (host, field) in memory_accepted
                    if resident_trace == "gaps" and accepted:
                        continue
                    definition = self.semantic_catalog.document.fields.get(field)
                    binding = definition.bindings.get("redis") if definition else None
                    if binding is None:
                        detail = {"host": host, "field": field,
                                  "reason": "no_redis_binding", "accepted": False}
                    else:
                        row = resident_rows.get(host)
                        if host not in path_cache:
                            card = snapshot.cards.get(host) if snapshot is not None else None
                            document = (snapshot.documents.get(str(card.get("id") or ""))
                                        if card is not None else None)
                            facts = document.get("facts") if isinstance(document, Mapping) else None
                            values = row.get("values") if isinstance(row, Mapping) else None
                            path_cache[host] = (
                                [f"facts.{path}" for path in _trace_leaf_paths(facts)]
                                if isinstance(facts, Mapping) else [],
                                _trace_leaf_paths(values) if isinstance(values, Mapping) else [],
                            )
                        raw_paths, selected_paths = path_cache[host]
                        detail = _resident_field_trace(
                            host=host, field=field, paths=binding.result_paths,
                            snapshot=snapshot, row=row,
                            projected=(host, field) in memory_projected,
                            accepted=accepted, raw_paths=raw_paths,
                            selected_paths=selected_paths,
                        )
                    logger.info("RESIDENT_COVERAGE_FIELD %s", json.dumps({
                        "request_id": state["request_id"], **detail,
                    }, ensure_ascii=False, sort_keys=True))

            except Exception as exc:  # diagnostics must never block the request
                logger.warning(
                    "RESIDENT_TRACE_FAILED request_id=%s error_type=%s",
                    state["request_id"], type(exc).__name__,
                )

        # A strict barrier separates every configured source tier.
        cards_loaded = not defer_cards
        for tier in self.collector_registry.source_priority:
            await execute_wave(tier)
            if not cards_loaded and tier != "redis":
                # A missing semantic field may need a platform-specific
                # Checkmk, SNMP/NETCONF or SSH path from the host passport.
                # Resolve passports only for hosts still missing data after
                # the retained source wave; honor a custom source order too.
                missing_hosts = sorted({
                    target for target, _ in outstanding()
                    if target
                })
                if missing_hosts:
                    await load_cards(missing_hosts, planning_only=True)
                    planned = self.collector_registry.plan(
                        understanding,
                        host_cards=cards,
                        resolved_targets=resolved_targets,
                    )
                    unresolved_paths = self.collector_registry.unresolved_data_paths(
                        understanding, planned
                    )
                    candidates = [
                        (plan_index, candidate)
                        for plan_index, item in enumerate(planned)
                        for candidate in (item, *item.fallbacks)
                    ]
                    runnable = [
                        item for item in planned
                        if any(call.name in self._tools_by_name for call in (item, *item.fallbacks))
                    ]
                    unavailable = [item for item in planned if item not in runnable]
                cards_loaded = True
                if missing_hosts:
                    await execute_wave(tier)
        await execute_wave("unranked")

        outcomes.extend(
            {
                "tool": call.name,
                "arguments": call.arguments,
                "data_path": call.data_path,
                "required": call.required,
                "status": "unavailable",
                "error": "collector_source_disabled",
                "source_tier": call.source_tier or collector_source(call.name),
                "expected_fields": list(call.semantic_fields),
                "targets": list(call.targets),
            }
            for item in planned
            for call in (item, *item.fallbacks)
            if (
                not collector_source_enabled(call.source_tier)
                or not collector_source_enabled(collector_source(call.name))
            )
        )
        outcomes.extend(
            {
                "tool": item.name,
                "arguments": item.arguments,
                "information_kind": item.information_kind,
                "reason": item.reason,
                "data_path": item.data_path,
                "required": item.required,
                "status": "unavailable",
                "error": "collector_not_installed",
                "source_tier": item.source_tier,
                "expected_fields": list(item.semantic_fields),
                "targets": list(item.targets),
            }
            for item in unavailable
        )

        # Produce collection target for the agent's evidence workflow.
        def collection_target(arguments: Mapping[str, Any]) -> str:
            return str(next(
                (
                    arguments.get(key)
                    for key in (
                        "host", "hosts", "device", "asset", "target", "query"
                    )
                    if arguments.get(key)
                ),
                "",
            ))

        uncovered_requirements = sorted(outstanding())
        failed_required_targets = [
            {
                "data_path": f"inventory.semantic.{field}",
                "tool": "semantic_source_chain",
                "target": target,
                "field": field,
            }
            for target, field in uncovered_requirements
        ]
        failed_required_targets.extend(
            {
                "data_path": item.data_path,
                "tool": item.name,
                "target": collection_target(item.arguments),
            }
            for index, item in enumerate(planned)
            if not item.semantic_fields
            and item.required
            and item.data_path
            and index not in completed_plans
        )
        failed_required_paths = list(dict.fromkeys(
            item["data_path"] for item in failed_required_targets
        ))
        failed_required_calls = [
            item.name
            for index, item in enumerate(planned)
            if not item.semantic_fields
            and item.required
            and not item.data_path
            and index not in completed_plans
        ]
        if unresolved_paths:
            status = "incomplete"
        elif failed_required_paths or failed_required_calls:
            status = "completed_with_terminal_failures"
        else:
            status = "completed"
        if planned and status == "completed":
            disable_model_collection()

        if resident_trace != "off" and (query_predicates or any(
            request.search_query for request in understanding.information_needed
        )):
            logger.info("CONTEXT_SELECTION_DECISION %s", json.dumps({
                "request_id": state["request_id"],
                "search_queries": [str(request.search_query)
                                   for request in understanding.information_needed
                                   if request.search_query],
                "predicate_count": len(query_predicates),
                "predicate_fields": sorted(predicate_fields),
                "matched_hosts": sorted(host for host, result in selection_status.items()
                                        if result == "matched"),
                "excluded_count": sum(result == "absent" for result in selection_status.values()),
                "unknown_count": sum(
                    1 for target, field in semantic_requirements
                    if field in predicate_fields and target not in selection_status
                ),
                "requirements": len(semantic_requirements),
                "covered": len(covered_requirements & semantic_requirements),
                "unresolved": len(uncovered_requirements),
                "source_calls": sum(wave["invoked"] for wave in source_waves),
            }, ensure_ascii=False, sort_keys=True))

        records = [
            record for record in evidence_manifest() if record["tool"] != "consult_model"
        ]
        record_evidence_manifest(records)
        runtime_state = current_tool_state()
        correlated_evidence = correlate_switch_ports(
            runtime_state.entries.values() if runtime_state is not None else (),
            host=next(iter(understanding.seed_entities), ""),
        )
        return {
            "context_plan": {
                "status": status,
                "complexity": understanding.complexity,
                "enabled_collector_sources": sorted(self.enabled_collector_sources),
                "requested": [
                    item.model_dump(mode="json")
                    for item in understanding.information_needed
                ],
                "calls": outcomes,
                "coverage": {
                    "requested": sum(selection_status.get(target) != "absent"
                                     for target, _ in semantic_requirements),
                    "covered": sum(
                        (target, field) in covered_requirements
                        for target, field in semantic_requirements
                        if selection_status.get(target) != "absent"
                    ),
                    "unresolved": len(uncovered_requirements),
                    "covered_by_source": {
                        tier: sum(
                            source == tier and selection_status.get(target) != "absent"
                            for (target, _), source in coverage_source.items()
                        )
                        for tier in (
                            ("memory", *self.collector_registry.source_priority)
                            if "memory" in coverage_source.values()
                            else self.collector_registry.source_priority
                        )
                    },
                    "waves": source_waves,
                },
                "selection": (
                    {
                        "predicates": [item.model_dump(mode="json") for item in query_predicates],
                        "matched_hosts": sorted(
                            host for host, outcome in selection_status.items()
                            if outcome == "matched"
                        ),
                        "excluded_count": sum(
                            outcome == "absent" for outcome in selection_status.values()
                        ),
                        "unknown_hosts": sorted({
                            target for target, field in semantic_requirements
                            if field in predicate_fields
                            and target not in selection_status
                        }),
                    }
                    if query_predicates else {}
                ),
                "unresolved_data_paths": unresolved_paths,
                "failed_required_data_paths": failed_required_paths,
                "failed_required_targets": failed_required_targets,
                "failed_required_calls": failed_required_calls,
                "unavailable_tools": [item.name for item in unavailable],
                "host_cards_used": sorted(cards),
                "mandatory_collection_attempted": not unresolved_paths,
                "mandatory_evidence_available": not (
                    unresolved_paths
                    or failed_required_paths
                    or failed_required_calls
                ),
            },
            "correlated_evidence": correlated_evidence,
            "evidence_records": records,
        }

    @staticmethod
    def _verified_routing_text(state: AgentState) -> str:
        """Fail closed if request-local graph channels were mixed or replaced."""

        routing_text = str(state.get("routing_text") or state.get("user_text") or "")
        expected = str(state.get("request_fingerprint") or "")
        actual = _text_fingerprint(routing_text)
        if expected and actual != expected:
            raise RuntimeError("request_routing_envelope_mismatch")
        return routing_text

    # Check routing is active for the agent's evidence workflow.
    def _routing_is_active(self) -> bool:
        settings = getattr(self.settings, "nlp_routing", None)
        return bool(settings is not None and settings.enabled)

    # Two separate namespaces that must not share one lookup table.
    #
    # `destination` is only meaningful on a SELECTED decision: it is copied
    # from the matched catalog rule (`primary.rule.destination`). On a
    # fallback decision no rule matched, so `destination` is whatever the
    # RouteDecision dataclass defaults to -- "conversation" -- which is not a
    # routing signal at all. Keeping both key spaces in one dict let that
    # default win `routes.get(destination)` and permanently shadow the
    # `fallback_*` entries, making `understand_request` unreachable for every
    # catalog miss.
    _SELECTED_ROUTES: ClassVar[dict[str, str]] = {
        "conversation": "conversation",
        "tool_agent": "tools",
        "tools": "tools",
        "infra_evidence": "infra",
        "explicit_escalation": "delegation",
        "delegation": "delegation",
        "clarification": "clarification",
        "execution_provenance": "provenance",
        "provenance": "provenance",
        "deterministic_action": "action",
    }
    _FALLBACK_ROUTES: ClassVar[dict[str, str]] = {
        "fallback_conversation": "understand",
        "fallback_investigation": "understand",
        "fallback_clarification": "clarification",
    }

    # Choose the next agent graph node after decision.
    def _route_after_decision(self, state: AgentState) -> str:
        decision = state.get("route_decision", {})
        path_id = str(decision.get("path_id", ""))
        destination = str(decision.get("destination", ""))
        if not self._routing_is_active():
            return "legacy"
        if decision.get("decision_status") != "selected":
            # Route by path_id only; see the note above on why `destination`
            # must be ignored here. An unknown fallback id goes to the
            # adaptive path rather than silently to plain conversation.
            return self._FALLBACK_ROUTES.get(path_id, "understand")
        return self._SELECTED_ROUTES.get(destination) or self._SELECTED_ROUTES.get(
            path_id, "conversation"
        )

    async def _execute_action_node(self, state: AgentState) -> dict:
        """Execute the reviewed multilingual Action DSL without model inference."""

        if self.action_executor is None:
            return {
                "action_execution": {
                    "status": "failed",
                    "error": "executor_unavailable",
                }
            }
        with tool_call_origin("action-dsl"):
            result = await self.action_executor.execute(
                list(state.get("route_plan", [])),
                language=str(state.get("detected_language", "xx")),
                context={
                    "request_id": state["request_id"],
                    "thread_id": state["thread_id"],
                },
            )
        execution = {
            "status": result.status,
            "action_ids": list(result.action_ids),
            "trace": list(result.trace),
            "error": result.error,
        }
        logger.info(
            "ACTION_EXECUTION %s",
            json.dumps(
                {
                    "request_id": state["request_id"],
                    "status": result.status,
                    "action_ids": list(result.action_ids),
                    "step_count": len(result.trace),
                    "error": result.error,
                },
                sort_keys=True,
            ),
        )
        if result.status == "failed":
            return {"action_execution": execution}
        answer = result.answer
        if result.status == "clarification" and not answer:
            answer = "Please provide the missing or ambiguous action parameters."
        record_final_response(
            model="runtime-action",
            connection="",
            response_chars=len(answer),
            delegated_final=False,
            delegation_level="",
            delegation_profile="",
            delegation_error=result.error,
            delegation_enforced=False,
            delegation_evidence_required=False,
        )
        return {
            **self._runtime_answer_update(
                state,
                answer,
                metadata={
                    "deterministic_action": True,
                    "action_ids": list(result.action_ids),
                    "action_status": result.status,
                },
            ),
            "action_execution": execution,
        }

    # Choose the next agent graph node after action execution.
    @staticmethod
    def _route_after_action_execution(state: AgentState) -> str:
        return (
            "sanitize"
            if state.get("action_execution", {}).get("status")
            in {"completed", "clarification"}
            else "explain"
        )

    async def _clarify_request_node(self, state: AgentState) -> dict:
        """Return a deterministic request for the missing routing scope."""

        language = str(state.get("route_decision", {}).get("language", ""))
        resolved = state.get("resolved_target", {})
        identity = resolved.get("identity", {})
        candidates = identity.get("candidates", []) if isinstance(identity, dict) else []
        candidates = [str(item) for item in candidates if str(item).strip()]
        reason = str(resolved.get("reason") or identity.get("error") or "")
        query = str(identity.get("query") or "").strip()
        if self._storage_scope_ambiguous(state):
            answer = {
                "he": "לאיזה נפח אחסון התכוונת: דיסקים פיזיים, מאגר אחסון, מערכת קבצים מסוימת או כל נקודות העיגון בנפרד?",
                "en": "Which storage capacity do you mean: physical devices, a storage pool, a specific filesystem, or all mounts listed separately?",
                "es": "¿Qué capacidad de almacenamiento desea: dispositivos físicos, un pool, un sistema de archivos concreto o todos los montajes por separado?",
                "pt": "Qual capacidade de armazenamento deseja: dispositivos físicos, um pool, um sistema de arquivos específico ou todos os pontos de montagem separados?",
            }.get(language, "Какую ёмкость показать: физических дисков, пула, конкретной файловой системы или все точки монтирования по отдельности?")
        elif candidates:
            listed = ", ".join(candidates)
            if language == "en":
                answer = f"Which host did you mean: {listed}?"
            elif language == "he":
                answer = f"לאיזה מארח התכוונת: {listed}?"
            elif language == "es":
                answer = f"¿A qué host se refiere: {listed}?"
            elif language == "pt":
                answer = f"A qual host você se refere: {listed}?"
            else:
                answer = f"Какой именно хост вы имеете в виду: {listed}?"
        elif reason in {
            "host_identity_not_found",
            "host_identity_not_authoritative",
            "target_not_identified",
        } and query:
            answers = {
                "he": f"לא מצאתי מארח בשם `{query}`. האם התכוונת למארח או לשירות, ומהו השם המדויק?",
                "en": (
                    f"I couldn't find a host named `{query}`. Did you mean a "
                    "host or a service, and what name should I search for?"
                ),
                "es": (
                    f"No encontré un host llamado `{query}`. ¿Se refiere a un "
                    "host o a un servicio, y qué nombre debo buscar?"
                ),
                "pt": (
                    f"Não encontrei um host chamado `{query}`. Você se refere a "
                    "um host ou a um serviço, e qual nome devo procurar?"
                ),
            }
            answer = answers.get(
                language,
                (
                    f"Не удалось найти хост `{query}`. Вы имеете в виду "
                    "хост или сервис и по какому имени его искать?"
                ),
            )
        else:
            answers = {
                "he": "נא פרט את היעד, הפעולה או טווח הנתונים הנדרש.",
                "en": "Please specify the target, requested operation, or data scope.",
                "es": "Indique el destino, la operación solicitada o el alcance de los datos.",
                "pt": "Especifique o alvo, a operação solicitada ou o escopo dos dados.",
            }
            answer = answers.get(
                language,
                "Пожалуйста, уточните целевой объект, требуемое действие или область данных.",
            )
        record_final_response(
            model="runtime",
            connection="",
            response_chars=len(answer),
            delegated_final=False,
            delegation_level="",
            delegation_profile="",
            delegation_error="clarification_required",
            delegation_enforced=False,
            delegation_evidence_required=False,
        )
        return self._runtime_answer_update(
            state, answer, metadata={"clarification_required": True}
        )

    async def _report_provenance_node(self, state: AgentState) -> dict:
        """Answer from durable execution metadata without model inference."""

        context = ConversationContext.from_dict(state.get("context", {}))
        answer = render_execution_manifest(
            context.last_execution_manifest,
            state["user_text"],
        )
        record_final_response(
            model="runtime",
            connection="",
            response_chars=len(answer),
            delegated_final=False,
            delegation_level="",
            delegation_profile="",
            delegation_error="",
            delegation_enforced=False,
            delegation_evidence_required=False,
        )
        return self._runtime_answer_update(
            state,
            answer,
            metadata={"execution_provenance": True},
        )

    # Choose the next agent graph node after target resolution.
    def _route_after_target_resolution(self, state: AgentState) -> str:
        resolved = state.get("resolved_target", {})
        if resolved.get("status") != "verified":
            return "clarification"
        return "context" if resolved.get("scope") == "set" else "evidence"

    # Choose the next agent graph node after evidence collection.
    def _route_after_evidence_collection(self, state: AgentState) -> str:
        decision = state.get("route_decision", {})
        policy = decision.get("policy", {})
        if str(decision.get("destination", "")) in {
            "explicit_escalation",
            "delegation",
        } or str(policy.get("delegation_level", "")):
            return "delegate"
        return "tool_agent"

    async def _sanitize_output_node(self, state: AgentState) -> dict:
        """Remove hidden reasoning without judging or replacing the model answer."""

        original = str(state.get("answer", ""))
        sanitized = sanitize_model_output(original)
        if sanitized == original:
            return {}

        original_message: AIMessage | None = None
        for message in reversed(state.get("messages", [])):
            if isinstance(message, AIMessage):
                original_message = message
                break
        if original_message is None:
            return {"answer": sanitized}

        sanitized_message = sanitize_ai_message(original_message)
        message_update: list = [sanitized_message]
        if not getattr(original_message, "id", None):
            message_update = [
                RemoveMessage(id=REMOVE_ALL_MESSAGES),
                *_canonical_transcript(state["messages"][:-1]),
                sanitized_message,
            ]
        return {"answer": sanitized, "messages": message_update}

    async def _resolve_target_node(self, state: AgentState) -> dict:
        """Resolve authoritative topology identities before evidence fan-out.

        Check_MK owns monitoring state, not asset identity.  A host declared by
        inventory or verified hardware facts remains a valid target even when it
        is intentionally absent from Check_MK. Host sets are resolved once and
        shared by every collector in the context plan.
        """

        understanding_payload = state.get("request_understanding", {})
        try:
            understanding = RequestUnderstanding.model_validate(understanding_payload)
        except (TypeError, ValueError):
            understanding = None
        set_scope = understanding is not None and requires_target_set_resolution(understanding)
        logger.info(
            "TARGET_RESOLUTION_START request_id=%s scope=%s request_type=%s "
            "seed_count=%s information_needs=%s",
            state.get("request_id", ""),
            "set" if set_scope else "single",
            understanding.request_type if understanding is not None else "unparsed",
            len(understanding.seed_entities) if understanding is not None else 0,
            len(understanding.information_needed) if understanding is not None else 0,
        )
        if set_scope:
            if self.topology_repository is None:
                logger.info(
                    "TARGET_RESOLUTION_RESULT request_id=%s scope=set "
                    "status=unavailable reason=target_set_resolution_unavailable",
                    state.get("request_id", ""),
                )
                return {
                    "resolved_target": {
                        "status": "unavailable",
                        "reason": "target_set_resolution_unavailable",
                        "scope": "set",
                    }
                }
            arguments = self._target_set_arguments(understanding)
            resolved = await self.topology_repository.resolve_target_set(**arguments)
            selection = resolved.get("selection", {})
            logger.info(
                "TARGET_SET_RESOLUTION %s",
                json.dumps(
                    {
                        "request_id": state.get("request_id", ""),
                        "status": resolved.get("status"),
                        "reason": resolved.get("error", ""),
                        "target_count": resolved.get("target_count", 0),
                        "source": (
                            selection.get("source")
                            if isinstance(selection, Mapping)
                            else ""
                        ),
                        "selector": arguments.get("selector", ""),
                        "pattern_count": len(
                            [
                                item
                                for item in arguments.get("name_patterns", "").split(",")
                                if item
                            ]
                        ),
                        "selection_error_count": len(
                            resolved.get("selection_errors", [])
                        ),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            )
            if resolved.get("status") != "verified":
                return {
                    "resolved_target": {
                        **resolved,
                        "reason": str(
                            resolved.get("error") or "target_set_not_identified"
                        ),
                    }
                }
            return {"resolved_target": resolved}

        identity_resolver = self._tools_by_name.get("resolve_host_identity")
        identity: dict = {}
        if identity_resolver is not None:
            seed_entities = (
                understanding_payload.get("seed_entities", [])
                if isinstance(understanding_payload, Mapping)
                else []
            )
            seeds = [str(item).strip() for item in seed_entities if str(item).strip()]
            identity_arguments = (
                {"query": seeds[0], "from_text": False}
                if len(seeds) == 1
                else {"query": state["user_text"], "from_text": True}
            )
            logger.info(
                "TARGET_RESOLUTION_LOOKUP request_id=%s source=topology "
                "query_origin=%s seed_count=%s",
                state.get("request_id", ""),
                "single_seed" if len(seeds) == 1 else "user_text",
                len(seeds),
            )
            try:
                await self._invoke_retryable_tool(
                    "resolve_host_identity",
                    identity_arguments,
                    origin="runtime-target-resolution",
                )
                identity_entry = lookup_entry(
                    "resolve_host_identity", identity_arguments
                )
                identity = (
                    json.loads(identity_entry.payload)
                    if identity_entry is not None
                    else {}
                )
            except (TypeError, ValueError, json.JSONDecodeError):
                identity = {}
            canonical_host = (
                str(identity.get("canonical_name") or "").strip()
                if identity.get("status") == "verified"
                else ""
            )
        else:
            # Compatibility for deployments that have not yet published a
            # canonical topology.  It retains the old live Check_MK gate; new
            # topology-enabled deployments always use the identity resolver.
            canonical_host = extract_host_candidate(state["user_text"]) or ""
        if not canonical_host:
            logger.info(
                "TARGET_RESOLUTION_RESULT request_id=%s scope=single "
                "status=%s reason=%s source=%s candidate_count=%s",
                state.get("request_id", ""),
                identity.get("status") or "not_identified",
                identity.get("error") or "target_not_identified",
                "topology" if identity_resolver is not None else "legacy",
                len(identity.get("candidates") or ()),
            )
            if isinstance(identity, dict) and not identity.get("query"):
                fallback_query = (
                    seeds[0]
                    if identity_resolver is not None and len(seeds) == 1
                    else extract_host_candidate(state["user_text"]) or ""
                )
                if fallback_query:
                    identity = {**identity, "query": fallback_query}
            return {
                "resolved_target": {
                    "status": str(identity.get("status") or "not_identified"),
                    "reason": str(identity.get("error") or "target_not_identified"),
                    "identity": identity,
                }
            }
        if identity_resolver is not None:
            logger.info(
                "TARGET_RESOLUTION_RESULT request_id=%s scope=single "
                "status=verified source=topology target=%s",
                state.get("request_id", ""),
                canonical_host,
            )
            return {
                "resolved_target": {
                    "status": "verified",
                    "target": canonical_host,
                    "source": "topology",
                    "identity": identity,
                }
            }

        # Compatibility for deployments without a published topology.  Only
        # this legacy path still uses live Check_MK as its identity source.
        resolver = self._tools_by_name.get("get_host_context")
        if resolver is None:
            logger.info(
                "TARGET_RESOLUTION_RESULT request_id=%s scope=single "
                "status=unavailable source=checkmk reason=target_resolution_tool_unavailable",
                state.get("request_id", ""),
            )
            return {
                "resolved_target": {
                    "status": "unavailable",
                    "reason": "target_resolution_tool_unavailable",
                }
            }
        arguments = {"host": canonical_host}
        try:
            await self._invoke_retryable_tool(
                "get_host_context",
                {**arguments, "force_refresh": True},
                cache_arguments=arguments,
                origin="runtime-evidence",
            )
            entry = lookup_entry("get_host_context", arguments)
            payload = json.loads(entry.payload) if entry is not None else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, dict) or payload.get("error"):
            logger.info(
                "TARGET_RESOLUTION_RESULT request_id=%s scope=single "
                "status=unavailable source=checkmk reason=target_resolution_unavailable",
                state.get("request_id", ""),
            )
            return {
                "resolved_target": {
                    "status": "unavailable",
                    "reason": "target_resolution_unavailable",
                }
            }
        if payload.get("found") is not True:
            logger.info(
                "TARGET_RESOLUTION_RESULT request_id=%s scope=single "
                "status=not_found source=checkmk reason=target_not_identified",
                state.get("request_id", ""),
            )
            return {
                "resolved_target": {
                    "status": "not_found",
                    "reason": "target_not_identified",
                }
            }
        host_data = payload.get("host")
        resolved_host = (
            str(host_data.get("name", "")).strip()
            if isinstance(host_data, dict)
            else ""
        ) or canonical_host
        logger.info(
            "TARGET_RESOLUTION_RESULT request_id=%s scope=single "
            "status=verified source=checkmk target=%s",
            state.get("request_id", ""),
            resolved_host,
        )
        return {
            "resolved_target": {
                "status": "verified",
                "target": resolved_host,
                "source": "checkmk",
                "identity": identity,
            }
        }

    @staticmethod
    def _target_set_arguments(understanding: RequestUnderstanding) -> dict[str, str]:
        """Compile abstract host-set criteria into the topology selector contract."""

        exact: list[str] = []
        patterns: list[str] = []
        selector_clauses: list[str] = []

        # Produce values for the agent's evidence workflow.
        def values(raw: object) -> list[str]:
            if isinstance(raw, str):
                return [item.strip() for item in raw.split(",") if item.strip()]
            if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                return [str(item).strip() for item in raw if str(item).strip()]
            return []

        # Produce append hosts for the agent's evidence workflow.
        def append_hosts(raw: object) -> None:
            for item in values(raw):
                (patterns if any(mark in item for mark in "*?[") else exact).append(item)

        # Produce append selector for the agent's evidence workflow.
        def append_selector(clause: str) -> None:
            kind, separator, value = clause.partition(":")
            placement = value.casefold().replace("-", " ").strip()
            if kind.casefold() == "exclude" and separator:
                exclusions = [item.strip() for item in value.split(",") if item.strip()]
                categories = {item.casefold() for item in exclusions}
                switch_kinds = {"switch", "switches", "network device", "network devices"}
                guest_kinds = {"virtual", "vm", "vms", "virtual machine", "virtual machines"}
                if categories & switch_kinds:
                    selector_clauses.append("asset_kind:compute")
                if categories & guest_kinds:
                    selector_clauses.append("virtualization:host")
                names = [
                    item for item in exclusions
                    if item.casefold() not in switch_kinds | guest_kinds
                ]
                if names:
                    selector_clauses.append(f"exclude:{','.join(names)}")
                return
            if kind.casefold() == "platform" and separator and placement in {
                "physical", "bare metal", "baremetal", "virtual", "vm",
            }:
                role = "host" if placement in {
                    "physical", "bare metal", "baremetal"
                } else "guest"
                selector_clauses.append(f"virtualization:{role}")
                if role == "host":
                    selector_clauses.append("asset_kind:compute")
            else:
                selector_clauses.append(clause)

        if understanding.primary_entity_kind in {"auto", "host"}:
            append_hosts(understanding.seed_entities)
        for request in understanding.information_needed:
            scope = str(request.parameters.get("scope") or "").casefold()
            has_set_selector = any(
                request.parameters.get(key)
                for key in (
                    "hosts", "host_names", "include_hosts", "include",
                    "name_patterns", "host_patterns", "patterns", "selector",
                    "network_id", "network", "group", "groups", "platform",
                    "platforms", "placement", "form_factor", "exclude", "exclude_hosts",
                )
            )
            if not has_set_selector and not (
                request.scope in {"set", "fleet"}
                or scope
                in {
                    "set", "fleet", "fleet-wide", "all",
                    "matching_hosts_only", "monitored_environment",
                    "all monitored hosts",
                }
            ):
                continue
            if request.target and request.target_kind in {"auto", "host"}:
                append_hosts(request.target)
            parameters = request.parameters
            for key in ("hosts", "host_names", "include_hosts", "include"):
                append_hosts(parameters.get(key))
            for key in ("name_patterns", "host_patterns", "patterns"):
                patterns.extend(values(parameters.get(key)))
            raw_selector = str(parameters.get("selector") or "").strip()
            if raw_selector:
                for clause in raw_selector.split(";"):
                    if clause.strip():
                        append_selector(clause.strip())
            for key, prefix in (
                ("network_id", "network"),
                ("network", "network"),
                ("group", "group"),
                ("groups", "group"),
                ("platform", "platform"),
                ("platforms", "platform"),
            ):
                for item in values(parameters.get(key)):
                    # ``platform`` selects an OS family. Some understand
                    # models put physical/virtual placement there instead;
                    # compile those values into the proper typed predicates.
                    append_selector(f"{prefix}:{item}")
            for key in ("placement", "form_factor"):
                for item in values(parameters.get(key)):
                    role = {"physical": "host", "virtual": "guest"}.get(item.casefold())
                    if role:
                        selector_clauses.append(f"virtualization:{role}")
                        if role == "host":
                            selector_clauses.append("asset_kind:compute")
            excluded = [
                item
                for key in ("exclude", "exclude_hosts")
                for item in values(parameters.get(key))
            ]
            if excluded:
                append_selector(f"exclude:{','.join(excluded)}")

        return {
            "hosts": ",".join(dict.fromkeys(exact)),
            "name_patterns": ",".join(dict.fromkeys(patterns)),
            "selector": ";".join(dict.fromkeys(selector_clauses)),
        }

    async def _invoke_retryable_tool(
        self,
        name: str,
        arguments: dict[str, object],
        *,
        cache_arguments: dict[str, object] | None = None,
        origin: str,
    ):
        """Retry only explicitly allow-listed read-only tool operations."""

        tool = self._tools_by_name[name]
        retries = self.resilience.retries
        retryable = retries.enabled and name in set(retries.retryable_tools)
        canonical_arguments = cache_arguments or arguments
        attempt_number = 0

        # Invoke the requested value.
        async def invoke():
            nonlocal attempt_number
            invoke_arguments = dict(arguments)
            if retryable and attempt_number:
                # The first error is retained as evidence. A retry must bypass
                # that request-local cache entry so the collector runs again.
                invoke_arguments["force_refresh"] = True
            attempt_number += 1
            with tool_call_origin(origin):
                result = await tool.ainvoke(invoke_arguments)
            try:
                envelope = json.loads(_content_text(result))
            except (TypeError, ValueError, json.JSONDecodeError):
                envelope = None
            if (
                isinstance(envelope, dict)
                and envelope.get("error")
                and (
                    envelope.get("retryable") is True
                    or envelope.get("retry_after_seconds") is not None
                    or str(envelope.get("error", "")).endswith("_rate_limited")
                )
            ):
                try:
                    retry_after = min(
                        max(0.0, float(envelope.get("retry_after_seconds") or 0.0)),
                        retries.rate_limit_max_delay_seconds,
                    )
                except (TypeError, ValueError):
                    retry_after = 0.0
                if retry_after:
                    await asyncio.sleep(retry_after)
                raise RetryableToolFailure(
                    str(
                        envelope.get("error_type")
                        or envelope.get("error")
                        or "transient_tool_failure"
                    )[:64]
                )
            return result

        return await retry_async(
            invoke,
            operation_name=f"tool.{name}",
            component="tool",
            max_attempts=retries.tool_max_attempts if retryable else 1,
            initial_delay_seconds=retries.initial_delay_seconds,
            max_delay_seconds=retries.max_delay_seconds,
            completion_check=lambda: bool(
                (
                    entry := lookup_compatible_entry(name, canonical_arguments)
                ) is not None
                and entry.status == "ok"
            ),
            jitter=retries.jitter,
        )

    async def _collect_evidence_node(self, state: AgentState) -> dict:
        """Collect mandatory dynamic evidence before the model/tool loop."""

        target = str(state["resolved_target"].get("target", ""))
        decision = state.get("route_decision", {})
        policy = decision.get("policy", {})
        explicit_delegation = str(decision.get("destination", "")) in {
            "explicit_escalation",
            "delegation",
        } or bool(policy.get("delegation_level"))
        requested_level = str(
            state.get("requested_delegation_level")
            or policy.get("delegation_level", "")
        ).upper()
        if explicit_delegation:
            preflight = self._delegation_preflight(requested_level)
            if preflight.get("ok") is not True:
                return {"evidence_bundle": preflight, "evidence_records": []}
        if state.get("request_understanding") and not explicit_delegation:
            understanding = RequestUnderstanding.model_validate(
                state["request_understanding"]
            ).model_copy(deep=True)
            understanding.seed_entities = [target]
            if not understanding.information_needed:
                understanding.information_needed = [
                    InformationRequest(
                        subject=target,
                        target=target,
                        information_kind="current_state",
                        reason=(
                            "Establish the current state of the resolved target"
                        ),
                        priority=100,
                    )
                ]
            requirements = decision.get("evidence_requirements", {})
            evidence_paths = (
                requirements.get("data_paths", ())
                if isinstance(requirements, Mapping)
                else ()
            )
            understanding = with_route_evidence_requirements(
                understanding,
                evidence_paths,
                target=target,
            )
            understanding_payload = understanding.model_dump(mode="json")
            context_update = await self._plan_context_node(
                {**state, "request_understanding": understanding_payload}
            )
            context_plan = dict(context_update.get("context_plan") or {})
            unresolved = list(context_plan.get("unresolved_data_paths") or [])
            return {
                **context_update,
                "request_understanding": understanding_payload,
                "evidence_bundle": {
                    "ok": not unresolved,
                    "host": target,
                    "profile": "adaptive_context",
                    "mandatory_collection_status": context_plan.get("status"),
                    "unresolved_data_paths": unresolved,
                    "failed_required_data_paths": list(
                        context_plan.get("failed_required_data_paths") or []
                    ),
                },
            }

        baseline = await self._ensure_delegation_baseline(
            state["user_text"],
            host=target,
        )
        records = [
            record
            for record in evidence_manifest()
            if record["tool"] != "consult_model"
        ]
        record_evidence_manifest(records)
        return {
            "evidence_bundle": baseline,
            "evidence_records": records,
        }

    # Produce runtime answer update for the agent's evidence workflow.
    def _runtime_answer_update(
        self,
        state: AgentState,
        answer: str,
        *,
        metadata: dict[str, object],
    ) -> dict:
        context = ConversationContext.from_dict(state["context"])
        context.guiding_question_in_last_reply = answer.rstrip().endswith("?")
        if context.guiding_question_in_last_reply:
            context.turns_since_guiding_question = 0
        records = [
            record
            for record in evidence_manifest()
            if record["tool"] != "consult_model"
        ]
        record_evidence_manifest(records)
        return {
            "answer": answer,
            "context": context.as_dict(),
            "messages": self._checkpoint_turn_update(
                state,
                answer,
                metadata=metadata,
            ),
            "evidence_records": records,
        }

    # Produce checkpoint turn update for the agent's evidence workflow.
    @staticmethod
    def _checkpoint_turn_update(
        state: AgentState,
        answer: str,
        *,
        metadata: dict[str, object],
        prepared_messages: list | None = None,
    ) -> list:
        current_user = HumanMessage(content=state["user_text"])
        final = AIMessage(content=answer, additional_kwargs=metadata)
        if state.get("segment_rolled_over"):
            frozen = prepared_messages or [current_user]
            return [
                RemoveMessage(id=REMOVE_ALL_MESSAGES),
                *_canonical_transcript(frozen),
                final,
            ]
        return [current_user, final]

    async def _delegate_node(self, state: AgentState) -> dict:
        """Consult the requested level after the complete evidence contract."""

        level = str(
            state.get("requested_delegation_level")
            or state.get("route_decision", {})
            .get("policy", {})
            .get("delegation_level", "")
        )
        preflight = state.get("evidence_bundle", {})
        if isinstance(preflight, Mapping) and preflight.get("ok") is False:
            outcome = {
                "delegated_final": False,
                "level": level,
                "error": str(preflight.get("error") or "delegation_unavailable"),
            }
        else:
            outcome = await self._mandatory_consultation(
                level=level,
                user_text=state["user_text"],
            )
        delegated = outcome.get("delegated_final") is True
        error = "" if delegated else str(outcome.get("error", "delegation_failed"))
        answer = (
            str(outcome.get("answer", "")).strip()
            if delegated
            else delegation_failure_answer(state["user_text"], level, error)
        )
        if not answer:
            answer = delegation_failure_answer(
                state["user_text"], level, "invalid_delegation_result"
            )
            delegated = False
            error = "invalid_delegation_result"
        record_final_response(
            model="delegation",
            connection="",
            response_chars=len(answer),
            delegated_final=delegated,
            delegation_level=level,
            delegation_profile=str(outcome.get("profile", "")) if delegated else "",
            delegation_error=error,
            delegation_enforced=True,
            delegation_evidence_required=True,
        )
        return self._runtime_answer_update(
            state,
            answer,
            metadata={
                "delegated_final": delegated,
                "delegation_level": level,
                "delegation_profile": str(outcome.get("profile", ""))
                if delegated
                else "",
                "delegation_error": error,
            },
        )

    def _delegation_preflight(self, level: str) -> dict[str, object]:
        """Verify delegation configuration before any evidence fan-out."""

        normalized = str(level or "").strip().upper()
        delegation = self.settings.delegation
        if not delegation.enabled:
            # Backward-compatible injected consultation tools remain usable in
            # tests and transitional deployments. Normal production bootstrap
            # does not register consult_model when delegation is disabled.
            if "consult_model" in self._tools_by_name:
                return {"ok": True, "level": normalized, "models": ["injected"]}
            return {
                "ok": False,
                "error": "delegation_not_enabled",
                "level": normalized,
            }
        if not normalized or not normalized.startswith("E") or not normalized[1:].isdigit():
            return {"ok": False, "error": "invalid_delegation_level", "level": normalized}
        if int(normalized[1:]) > delegation.max_level:
            return {"ok": False, "error": "delegation_level_not_allowed", "level": normalized}
        level_settings = delegation.levels.get(normalized)
        if level_settings is None:
            return {"ok": False, "error": "delegation_level_not_configured", "level": normalized}
        candidates = self.models.available_chat_profiles(list(level_settings.models))
        if not candidates:
            return {"ok": False, "error": "no_available_delegation_model", "level": normalized}
        return {"ok": True, "level": normalized, "models": candidates}

    # Produce agent for the agent's evidence workflow.
    def _agent(
        self,
        candidates: list[ResolvedChatCandidate],
        *,
        base_options: dict,
        thread_id: str,
        static_prefix: str = "",
    ):
        pipeline: list[ModelCallCandidate] = []
        options_by_candidate: dict[str, dict] = {}
        for candidate in candidates:
            profile = self.models.model(candidate.model_name)
            connection = self.models.connection(candidate.connection_name)
            options = dict(base_options)
            options.pop("default_headers", None)
            configured_output = (
                profile.max_output_tokens
                or self.settings.conversation_segments.max_output_tokens
            )
            requested_output = options.get("max_tokens")
            if isinstance(requested_output, int):
                configured_output = min(configured_output, requested_output)
            options["max_tokens"] = configured_output
            if connection.driver == "fireworks":
                headers = dict(options.get("default_headers", {}) or {})
                headers["x-session-affinity"] = self._fireworks_session_affinity(
                    thread_id
                )
                options["default_headers"] = headers
            options_by_candidate[candidate.label] = options
            context_length = profile.context_length
            if context_length is None:
                num_ctx = profile.options.get("num_ctx")
                context_length = (
                    num_ctx
                    if isinstance(num_ctx, int) and num_ctx > 0
                    else self.settings.conversation_segments.context_length
                )
            pipeline.append(
                ModelCallCandidate(
                    label=candidate.label,
                    model_name=candidate.model_name,
                    connection_name=candidate.connection_name,
                    model=self.models.chat(
                        candidate.model_name,
                        candidate.connection_name,
                        options=options,
                        log_profile=f"combined:{candidate.label}",
                    ),
                    static_system_message=self._static_system_message(
                        candidate, static_prefix=static_prefix
                    ),
                    context_length=context_length,
                    max_output_tokens=configured_output,
                )
            )

        options_key = json.dumps(options_by_candidate, sort_keys=True, default=str)
        labels_key = ",".join(candidate.label for candidate in candidates)
        static_hash = (
            hashlib.sha256(static_prefix.encode("utf-8")).hexdigest()
            if static_prefix else "none"
        )
        cache_key = f"pipeline:{labels_key}:{options_key}:{static_hash}"
        if cache_key not in self._agents:
            self._agents[cache_key] = create_agent(
                model=pipeline[0].model,
                tools=self.tools,
                name=f"nerdush-{candidates[0].model_name}-pipeline",
                context_schema=AgentRuntimeContext,
                middleware=[
                    ModelCallLimitMiddleware(
                        run_limit=self.settings.max_model_calls,
                        exit_behavior="error",
                    ),
                    ModelCallPipelineMiddleware(
                        pipeline,
                        budget_settings=self.settings.conversation_segments,
                        retry_settings=self.resilience.retries,
                        tools=self.tools,
                    ),
                ],
            )
        return self._agents[cache_key]

    # Load context.
    async def _load_context(self, state: AgentState) -> dict:
        started = time.perf_counter()
        current_messages = list(state.get("messages", []))
        history_task = None
        if not current_messages:
            history_task = (
                self.segment_manager.working_messages(state["thread_id"])
                if self.segment_manager is not None
                else self.sessions.load(state["thread_id"])
            )
        raw_context = await self.sessions.load_context(state["thread_id"])
        history = await history_task if history_task is not None else current_messages
        history = _canonical_transcript(list(history))
        context = ConversationContext.from_dict(raw_context)
        context.update(state["user_text"])
        self.request_timings.add(
            state["request_id"],
            "session_context",
            time.perf_counter() - started,
        )
        update = {
            # Remove legacy dynamic SystemMessages and raw ToolMessages from
            # existing checkpoints while preserving the canonical dialogue.
            "context": context.as_dict(),
            "detected_language": "",
            "language_confidence": None,
            "requested_delegation_level": "",
            "delegation_evidence_required": False,
            "route_decision": {},
            "route_plan": [],
            "request_understanding": {},
            "context_plan": {},
            "correlated_evidence": {},
            "context_manifest": {},
            "loaded_context_refs": [],
            "pending_context_refs": [],
            "complete_evidence_required": False,
            "context_window_notice": "",
            "investigation_workspace": {},
            "action_execution": {},
            "resolved_target": {},
            "evidence_bundle": {},
        }
        # Seed an empty checkpoint from L1, or repair legacy checkpoints once.
        # A canonical checkpoint is already append-only and does not need a
        # full REMOVE_ALL rewrite at the start of every request.
        canonical_current = _canonical_transcript(current_messages)
        if not current_messages or canonical_current != current_messages:
            update["messages"] = [RemoveMessage(id=REMOVE_ALL_MESSAGES), *history]
        return update

    # Produce delegation contract block for the agent's evidence workflow.
    @staticmethod
    def _delegation_contract_block(level: str, host: str | None) -> str:
        target = host or "the exact host named by the user"
        return (
            "MANDATORY DELEGATION EVIDENCE CONTRACT\n"
            f"The user explicitly requested {level} escalation for current "
            f"monitoring analysis of {target}. Before calling consult_model or "
            "producing a final answer, collect current Check_MK evidence with "
            "get_host_context, get_problem_services, get_recent_state_changes, "
            "and get_downtime_problems for the same exact host. Do not substitute "
            "conversation history, model recollection, or free-text retelling for "
            "tool evidence. If the exact host cannot be identified or evidence "
            "collection fails, do not invent current state."
        )

    def _evidence_context_for_target(self, target: str) -> str:
        """Compatibility adapter backed by the token-aware context packer."""

        state = current_tool_state()
        if state is None or not target:
            return ""
        entries = [
            entry
            for entry in state.entries.values()
            if entry.target == target
        ]
        package = self.context_packer.pack(
            entries,
            budget_tokens=self.conversation_segments.prefetch_model_budget_tokens,
            static_snapshot=state.static_topology_snapshot,
        )
        return package.text if package.manifest.items else ""

    # Produce host from visible evidence for the agent's evidence workflow.
    @staticmethod
    def _host_from_visible_evidence() -> str | None:
        state = current_tool_state()
        hosts = {
            str(entry.arguments.get("host") or entry.target or "").strip()
            for entry in (state.entries.values() if state is not None else [])
            if model_readable(entry)
            and entry.name != "consult_model"
            and str(entry.arguments.get("host") or entry.target or "").strip()
        }
        return next(iter(hosts)) if len(hosts) == 1 else None

    async def _ensure_delegation_baseline(
        self,
        user_text: str,
        *,
        host: str | None = None,
    ) -> dict:
        """Collect the canonical safe Check_MK baseline when the agent skipped it."""

        host = (
            host
            or extract_host_candidate(user_text)
            or self._host_from_visible_evidence()
        )
        if not host:
            return {
                "ok": False,
                "error": "insufficient_evidence_for_delegation",
                "reason": "host_not_identified",
                "missing_tools": list(delegation_baseline_arguments("").keys()),
            }

        baseline = delegation_baseline_arguments(host)

        # Produce missing tools for the agent's evidence workflow.
        def missing_tools() -> list[str]:
            runtime_state = current_tool_state()
            return [
                name
                for name, arguments in baseline.items()
                if (
                    (entry := lookup_entry(name, arguments)) is None
                    or not (
                        model_readable(entry)
                        or any(
                            model_readable(view) and entry.evidence_ref in view.source_refs
                            for view in (runtime_state.entries.values() if runtime_state is not None else ())
                        )
                    )
                    or not entry_is_fresh(
                        entry,
                        self.settings.tool_cache.live_freshness_seconds,
                    )
                )
            ]

        missing_before = missing_tools()
        unavailable = [
            name for name in missing_before if name not in self._tools_by_name
        ]
        failures: list[dict[str, str]] = []

        # Invoke one.
        async def invoke_one(name: str) -> None:
            try:
                await self._invoke_retryable_tool(
                    name,
                    {**baseline[name], "force_refresh": True},
                    cache_arguments=baseline[name],
                    origin="runtime-evidence",
                )
            except Exception as exc:  # noqa: BLE001 - report per-tool gaps
                failures.append({"tool": name, "error": type(exc).__name__})
                logger.warning(
                    "Runtime evidence tool failed request_id=%s host=%s "
                    "tool=%s error=%s",
                    current_request_id(),
                    host,
                    name,
                    type(exc).__name__,
                )

        runnable = [name for name in missing_before if name not in unavailable]
        if runnable:
            await asyncio.gather(*(invoke_one(name) for name in runnable))

        missing_after = missing_tools()
        result = {
            "ok": not missing_after,
            "host": host,
            "error": ""
            if not missing_after
            else "insufficient_evidence_for_delegation",
            "reason": "" if not missing_after else "baseline_incomplete",
            "required_tools": list(baseline),
            "runtime_tools": runnable,
            "missing_tools": missing_after,
            "unavailable_tools": unavailable,
            "failures": failures,
        }
        logger.info(
            "DELEGATION_EVIDENCE_BASELINE %s",
            json.dumps(
                {"request_id": current_request_id(), **result},
                ensure_ascii=False,
                sort_keys=True,
            ),
        )
        return result

    async def _mandatory_consultation(
        self,
        *,
        level: str,
        user_text: str,
    ) -> dict:
        """Execute an explicit user-requested escalation from runtime code."""

        consult = self._tools_by_name.get("consult_model")
        if consult is None:
            return {
                "delegated_final": False,
                "level": level,
                "error": "consult_model_not_available",
            }

        state = current_tool_state()
        evidence_ids = ",".join(
            entry.evidence_id
            for entry in (state.entries.values() if state is not None else [])
            if entry.name != "consult_model" and model_readable(entry)
        )
        try:
            with mandatory_delegation_call(), tool_call_origin("runtime-delegation"):
                raw = await consult.ainvoke(
                    {
                        "level": level,
                        "task": user_text,
                        "evidence": "",
                        "evidence_ids": evidence_ids,
                    }
                )
            payload = json.loads(_content_text(raw))
            if isinstance(payload, dict) and "delegated_final" in payload:
                return payload
            return {
                "delegated_final": False,
                "level": level,
                "error": "invalid_delegation_result",
            }
        except Exception as exc:
            logger.exception(
                "Runtime-enforced delegation failed request_id=%s level=%s",
                current_request_id(),
                level,
            )
            return {
                "delegated_final": False,
                "level": level,
                "error": f"delegation_runtime_error:{type(exc).__name__}",
            }

    # Produce candidate records for the agent's evidence workflow.
    @staticmethod
    def _candidate_records(
        candidates: list[ResolvedChatCandidate],
    ) -> list[dict[str, str]]:
        return [
            {
                "model_name": candidate.model_name,
                "connection_name": candidate.connection_name,
            }
            for candidate in candidates
        ]

    # Produce resolved candidates for the agent's evidence workflow.
    @staticmethod
    def _resolved_candidates(plan: dict) -> list[ResolvedChatCandidate]:
        return [
            ResolvedChatCandidate(
                str(item["model_name"]),
                str(item["connection_name"]),
            )
            for item in plan.get("candidates", [])
        ]

    async def _plan_response_node(self, state: AgentState) -> dict:
        """Resolve request policy and model order without invoking a model or tool."""

        candidates = self.models.resolve_chat_candidates([], append_defaults=True)
        understanding = state.get("request_understanding", {})
        complexity = str(understanding.get("complexity", "simple"))
        broker = self.context_broker
        required_context_tokens = (
            broker.deep_min_context_tokens
            if complexity == "deep"
            else (
                broker.investigation_min_context_tokens
                if complexity == "investigation"
                else 0
            )
        )
        if broker.enabled and broker.auto_select_larger_context and required_context_tokens:
            indexed = list(enumerate(candidates))

            # Produce context length for the agent's evidence workflow.
            def context_length(item: tuple[int, ResolvedChatCandidate]) -> int:
                profile = self.models.model(item[1].model_name)
                configured = getattr(profile, "context_length", None)
                if configured is None:
                    value = getattr(profile, "options", {}).get("num_ctx")
                    configured = value if isinstance(value, int) else 0
                return int(configured or self.settings.conversation_segments.context_length)

            if any(context_length(item) >= required_context_tokens for item in indexed):
                indexed.sort(
                    key=lambda item: (
                        context_length(item) < required_context_tokens,
                        item[0],
                    )
                )
            else:
                indexed.sort(key=lambda item: (-context_length(item), item[0]))
            candidates = [candidate for _, candidate in indexed]
        requested_level = str(state.get("requested_delegation_level", ""))
        evidence_required = bool(state.get("delegation_evidence_required", False))
        delegation_settings = getattr(self.settings, "delegation", None)
        request_max_output_tokens = (
            getattr(
                delegation_settings,
                "primary_max_output_tokens",
                self.settings.max_model_output_tokens,
            )
            if requested_level
            else self.settings.max_model_output_tokens
        )

        base_options: dict[str, Any] = dict(self.models.defaults.options)
        if self.models.defaults.temperature is not None:
            base_options["temperature"] = self.models.defaults.temperature
        if request_max_output_tokens is not None:
            if requested_level:
                base_options["max_tokens"] = request_max_output_tokens
            else:
                base_options.setdefault("max_tokens", request_max_output_tokens)

        return {
            "response_plan": {
                "candidates": self._candidate_records(candidates),
                "requested_delegation_level": requested_level,
                "delegation_evidence_required": evidence_required,
                "request_max_output_tokens": request_max_output_tokens,
                "base_options": base_options,
                "context_profile": complexity,
                "required_context_tokens": required_context_tokens,
            }
        }

    def _response_language_block(self, state: AgentState) -> str:
        """Bind the answer language to the language detected for this message.

        Placed in the request-local dynamic context, below the L1 history, so it
        never invalidates the static prompt prefix cache.
        """

        settings = getattr(self.settings, "response_language", None)
        if settings is None or not settings.enabled:
            return ""
        language = str(state.get("detected_language", "")).strip().lower()
        if not language or language == "xx":
            return ""
        confidence = state.get("language_confidence")
        if confidence is None or float(confidence) < settings.min_confidence:
            return ""
        name = settings.names.get(language)
        if not name:
            return ""
        return (
            "RESPONSE LANGUAGE\n"
            f"Write the entire answer in {name} ({language}). The current user "
            "message was detected as that language with confidence "
            f"{float(confidence):.3f}. Earlier turns in this conversation may use "
            "other languages; they do not govern this answer. Host names, service "
            "names, check names, metric names, field names and command output stay "
            "verbatim in their original form."
        )

    async def _static_topology_for_request(
        self,
        *,
        state: AgentState,
        context: ConversationContext,
        candidates: list[ResolvedChatCandidate],
    ) -> str:
        """Use the current complete graph, reusing the prefix if unchanged."""

        policy = getattr(self.settings, "static_topology_prefix", None)
        runtime_state = current_tool_state()
        if runtime_state is not None:
            runtime_state.static_topology_snapshot = None
        if policy is None or not policy.enabled or self.topology_repository is None:
            return ""
        previous_generation = context.static_topology_generation
        previous_sha256 = context.static_topology_sha256
        details: dict[str, Any] = {}
        try:
            generation = await self.topology_repository.current_generation()
            if not generation:
                raise StaticTopologyInvalid("generation_unavailable")
            # Explicit generation read bypasses the repository's short local
            # current-graph refresh interval after discovery publishes a graph.
            graph = await self.topology_repository.get_graph(generation)
            if graph is None:
                raise StaticTopologyInvalid("graph_unavailable")
            selected = str(graph.get("generation") or "")
            if selected != generation:
                raise StaticTopologyInvalid("generation_mismatch")
            snapshot = build_static_topology(graph)
            if not previous_sha256:
                reason = "initial_snapshot"
            elif previous_sha256 != snapshot.sha256:
                reason = "static_projection_changed"
            elif previous_generation != selected:
                reason = "generation_changed_projection_unchanged"
            else:
                reason = "unchanged"

            # The conservative estimate protects context headroom. The graph
            # cannot be sliced: either all rows are sent, or none are.
            estimated = estimate_tokens(snapshot.text, chars_per_token=2.0)
            details = {
                "generation": selected,
                "sha256": snapshot.sha256,
                "nodes": snapshot.node_count,
                "edges": snapshot.edge_count,
                "bytes": snapshot.bytes,
                "estimated_tokens": estimated,
            }
            candidate_windows: list[int] = []
            for candidate in candidates:
                model = self.models.model(candidate.model_name)
                configured = model.context_length or model.options.get("num_ctx")
                if isinstance(configured, int) and configured > 0:
                    candidate_windows.append(configured)
            smallest_window = min(
                candidate_windows,
                default=self.conversation_segments.context_length,
            )
            guard = calculate_input_budget(
                self.conversation_segments,
                system_prompt=self.system_prompt,
                tools=[tool for tool in self.tools if hasattr(tool, "args_schema")],
                model_context_length=smallest_window,
                max_output_tokens=self.conversation_segments.max_output_tokens,
            )
            if estimated > policy.max_estimated_tokens:
                raise StaticTopologyInvalid("prefix_exceeds_limit")
            if guard.effective_input_budget - estimated < policy.minimum_remaining_tokens:
                raise StaticTopologyInvalid("insufficient_context_headroom")

            context.static_topology_generation = selected
            context.static_topology_sha256 = snapshot.sha256
            if runtime_state is not None:
                runtime_state.static_topology_snapshot = snapshot
            logger.info(
                "STATIC_TOPOLOGY_PREFIX %s",
                json.dumps(
                    {
                        "request_id": state["request_id"],
                        "status": "included",
                        **details,
                        "previous_generation": previous_generation,
                        "previous_sha256": previous_sha256,
                        "refresh_reason": reason,
                    },
                    sort_keys=True,
                ),
            )
            return snapshot.text
        except Exception as exc:  # noqa: BLE001 - fail open without partial graph
            logger.warning(
                "STATIC_TOPOLOGY_PREFIX %s",
                json.dumps(
                    {
                        "request_id": state["request_id"],
                        "status": "omitted",
                        "generation": generation if "generation" in locals() else "",
                        **details,
                        "previous_generation": previous_generation,
                        "reason": str(exc)
                        if isinstance(exc, StaticTopologyInvalid)
                        else type(exc).__name__,
                    },
                    sort_keys=True,
                ),
            )
            return ""

    async def _prepare_prompt_node(self, state: AgentState) -> dict:
        """Prepare the bounded provider transcript and request-local prompt suffix."""

        plan = state["response_plan"]
        candidates = self._resolved_candidates(plan)
        messages = state["messages"]
        context = ConversationContext.from_dict(state["context"])
        static_prefix = await self._static_topology_for_request(
            state=state, context=context, candidates=candidates
        )
        requested_level = str(plan.get("requested_delegation_level", ""))
        evidence_required = bool(plan.get("delegation_evidence_required", False))
        complete_evidence_required = requires_complete_evidence(state["user_text"])
        request_max_output_tokens = plan.get("request_max_output_tokens")

        catalog_context = ""
        retrieval_context = ""
        prepared_messages = [*messages, HumanMessage(content=state["user_text"])]
        dynamic_blocks = [context.prompt_context()]
        if static_prefix:
            dynamic_blocks.append(
                "STATIC TOPOLOGY REFERENCE\n"
                f"generation={context.static_topology_generation} "
                f"sha256={context.static_topology_sha256}. "
                "Use the complete graph in the system prefix by node and edge "
                "index; do not resend its rows. Live evidence belongs below."
            )
        understanding = state.get("request_understanding", {})
        context_plan = state.get("context_plan", {})
        if understanding:
            dynamic_blocks.append(
                "REQUEST UNDERSTANDING\n"
                + json.dumps(understanding, ensure_ascii=False, default=str)
            )
        if context_plan:
            dynamic_blocks.append(
                "BROKER CONTEXT PLAN\n"
                + json.dumps(context_plan, ensure_ascii=False, default=str)
            )
            if context_plan.get("selection", {}).get("predicates"):
                dynamic_blocks.append(
                    "DETERMINISTIC FIELD SELECTION\n"
                    "The matched_hosts and unknown_hosts in the context plan are "
                    "the runtime-evaluated query result. List only matched hosts "
                    "as matches. State that unknown hosts are unverified; never "
                    "turn unknown into confirmed absence or add a host from an "
                    "unfiltered inventory row."
                )
            if context_plan.get("mandatory_evidence_available"):
                dynamic_blocks.append(
                    "COLLECTION BOUNDARY\n"
                    "The deterministic broker completed the configured source "
                    "plan. Answer from the supplied evidence and do not call "
                    "collection tools again. read_evidence_parts remains available "
                    "when the context notice reports pending evidence."
                )
        correlated_evidence = state.get("correlated_evidence", {})
        if correlated_evidence:
            dynamic_blocks.append(
                "DETERMINISTIC LIVE EVIDENCE CORRELATION\n"
                "This exact-key join is authoritative for the rows it contains. "
                "Do not recompute the port/VLAN/host mapping from the raw tables, "
                "do not add ports, and do not add VLANs to a row.\n"
                + json.dumps(
                    correlated_evidence, ensure_ascii=False, default=str
                )
            )
        resolved_target = state.get("resolved_target", {})
        if resolved_target:
            dynamic_blocks.append(
                "TARGET RESOLUTION\n"
                + json.dumps(resolved_target, ensure_ascii=False, default=str)
            )
        evidence_bundle = state.get("evidence_bundle", {})
        if evidence_bundle:
            dynamic_blocks.append(
                "EVIDENCE COLLECTION STATUS\n"
                + json.dumps(evidence_bundle, ensure_ascii=False, default=str)
            )
        action_execution = state.get("action_execution", {})
        if action_execution:
            dynamic_blocks.append(
                "ACTION EXECUTION STATUS\n"
                + json.dumps(action_execution, ensure_ascii=False, default=str)
            )
        workspace = state.get("investigation_workspace", {})
        if workspace:
            workspace_projection = {
                key: workspace.get(key)
                for key in (
                    "investigation_id",
                    "status",
                    "request_type",
                    "objective",
                    "entities",
                    "symptoms",
                    "assumptions",
                    "findings",
                    "hypotheses",
                    "assessments",
                    "context_passes",
                )
                if key in workspace
            }
            dynamic_blocks.append(
                "INVESTIGATION WORKSPACE\n"
                + json.dumps(workspace_projection, ensure_ascii=False, default=str)
            )
        dynamic_context = "\n\n".join(block for block in dynamic_blocks if block)
        if evidence_required:
            dynamic_context = "\n\n".join(
                block
                for block in (
                    dynamic_context,
                    self._delegation_contract_block(
                        requested_level,
                        extract_host_candidate(state["user_text"]),
                    ),
                )
                if block
            )
        language_block = self._response_language_block(state)
        if language_block:
            dynamic_context = "\n\n".join(
                block for block in (dynamic_context, language_block) if block
            )

        configured_context = None
        configured_output = request_max_output_tokens
        if candidates:
            profile = self.models.model(candidates[0].model_name)
            configured_context = getattr(profile, "context_length", None)
            if configured_context is None:
                value = getattr(profile, "options", {}).get("num_ctx")
                if isinstance(value, int) and value > 0:
                    configured_context = value
            profile_max_output = getattr(profile, "max_output_tokens", None)
            if profile_max_output is not None:
                configured_output = min(
                    profile_max_output,
                    configured_output or profile_max_output,
                )
        budget = calculate_input_budget(
            self.conversation_segments,
            system_prompt=self.system_prompt + static_prefix,
            tools=[tool for tool in self.tools if hasattr(tool, "args_schema")],
            model_context_length=configured_context,
            max_output_tokens=configured_output,
        )

        if self.segment_manager is not None:
            prepared = await self.segment_manager.prepare(
                state["thread_id"],
                state["user_text"],
                current_messages=messages,
                dynamic_context=dynamic_context,
                budget=budget,
            )
            prepared_messages = prepared.messages
            catalog_context = prepared.catalog_context
            retrieval_context = prepared.retrieval_context

        settings = self.conversation_segments
        fixed_tokens = messages_tokens(
            prepared_messages,
            chars_per_token=settings.chars_per_token,
            per_message_overhead_tokens=settings.per_message_overhead_tokens,
        ) + sum(
            estimate_tokens(block, chars_per_token=settings.chars_per_token)
            for block in (dynamic_context, catalog_context, retrieval_context)
            if block
        )
        evidence_budget = max(1, budget.effective_input_budget - fixed_tokens)
        if self.context_broker.notify_on_partial_context:
            # Reserve room for an explicit capacity warning. Evidence is never
            # allowed to crowd out the statement that more evidence is pending.
            evidence_budget = max(1, evidence_budget - 256)
        evidence_budget = min(
            evidence_budget, settings.prefetch_model_budget_tokens
        )
        runtime_state = current_tool_state()
        package = self.context_packer.pack(
            runtime_state.entries.values() if runtime_state is not None else [],
            budget_tokens=evidence_budget,
            already_loaded=state.get("loaded_context_refs", []),
            static_snapshot=(
                runtime_state.static_topology_snapshot if runtime_state is not None else None
            ),
            require_raw=complete_evidence_required,
        )
        if package.manifest.items:
            evidence_context = package.text
            if state.get("resolved_target", {}).get("status") == "verified":
                evidence_context = "VERIFIED LIVE EVIDENCE\n" + evidence_context
            dynamic_context = "\n\n".join(
                block for block in (dynamic_context, evidence_context) if block
            )

        notice = ""
        if package.pending_refs and self.context_broker.notify_on_partial_context:
            notice = context_window_notice(
                package,
                model_context_length=budget.model_context_length,
            )
            dynamic_context = "\n\n".join(
                (
                    dynamic_context,
                    "CONTEXT CAPACITY NOTICE\n"
                    + notice
                    + " Use read_evidence_parts for subsequent context passes. "
                    "You must state this limitation briefly in the answer and must "
                    "not imply that pending evidence was reviewed.",
                )
            )

        if package.pending_refs and complete_evidence_required:
            completeness_instruction = (
                "MANDATORY EVIDENCE COMPLETENESS\n"
                "The user explicitly requires every pending evidence part. "
                "Call read_evidence_parts with max_parts=16 and advance start_part "
                "to the returned next_part until all pending references are read. "
                "Do not produce an RCA or a final "
                "conclusion while any pending reference remains unread."
            )
            dynamic_context = (
                f"{dynamic_context}\n\n{completeness_instruction}"
                if dynamic_context
                else completeness_instruction
            )

        workspace_payload = workspace
        if (
            workspace
            and self.investigation_workspaces is not None
            and package.manifest.items
        ):
            updated_workspace = await self.investigation_workspaces.record_context_pass(
                state["thread_id"],
                evidence_manifest=[
                    item.model_dump(mode="json") for item in package.manifest.items
                ],
                loaded_refs=list(package.loaded_refs),
                pending_refs=list(package.pending_refs),
                evidence_tokens=package.manifest.total_payload_tokens,
                window_tokens=budget.model_context_length,
            )
            if updated_workspace is not None:
                workspace_payload = updated_workspace.model_dump(mode="json")

        return {
            "prepared_messages": prepared_messages,
            "context": context.as_dict(),
            "static_topology_prefix": static_prefix,
            "segment_rolled_over": (
                prepared.rolled_over if self.segment_manager is not None else False
            ),
            "dynamic_context": dynamic_context,
            "catalog_context": catalog_context,
            "retrieval_context": retrieval_context,
            "context_manifest": package.manifest.model_dump(mode="json"),
            "loaded_context_refs": list(package.loaded_refs),
            "pending_context_refs": list(package.pending_refs),
            "complete_evidence_required": complete_evidence_required,
            "context_window_notice": notice,
            "investigation_workspace": workspace_payload,
        }

    # Generate the user-facing answer from the evidence prepared by earlier graph nodes.
    # Model output passes the response and numeric verification boundaries before
    # delivery.
    async def _respond_node(self, state: AgentState) -> dict:
        if not state.get("response_plan"):
            state = {**state, **await self._plan_response_node(state)}
        if not state.get("prepared_messages"):
            state = {**state, **await self._prepare_prompt_node(state)}

        context = ConversationContext.from_dict(state["context"])
        failures: list[str] = []
        plan = state["response_plan"]
        candidates = self._resolved_candidates(plan)
        requested_level = str(plan.get("requested_delegation_level", ""))
        evidence_required = bool(plan.get("delegation_evidence_required", False))
        base_options = dict(plan.get("base_options", {}))
        catalog_context = state.get("catalog_context", "")
        retrieval_context = state.get("retrieval_context", "")
        prepared_messages = state["prepared_messages"]
        dynamic_context = state.get("dynamic_context", "")
        static_prefix = state.get("static_topology_prefix", "")

        for candidate_index, candidate in enumerate(candidates):
            model = self.models.model(candidate.model_name)
            connection = self.models.connection(candidate.connection_name)
            options = dict(base_options)
            if connection.driver == "fireworks":
                headers = dict(options.get("default_headers", {}) or {})
                headers.setdefault(
                    "x-session-affinity",
                    self._fireworks_session_affinity(state["thread_id"]),
                )
                options["default_headers"] = headers
            mode = model.mode or self.models.defaults.mode
            log_profile = f"combined:{candidate.label}"
            try:
                if mode == "plain_chat":
                    logger.info(
                        "MODEL_SELECTED request_id=%s model=%s connection=%s mode=%s",
                        state["request_id"],
                        candidate.model_name,
                        candidate.connection_name,
                        mode,
                    )
                model_started = time.perf_counter()
                result = await self._invoke(
                    candidate,
                    prepared_messages,
                    dynamic_context=dynamic_context,
                    catalog_context=catalog_context,
                    retrieval_context=retrieval_context,
                    mode=mode,
                    options=options,
                    log_profile=log_profile,
                    thread_id=state["thread_id"],
                    pipeline_candidates=(
                        candidates if mode == "tool_agent" else [candidate]
                    ),
                    static_prefix=static_prefix,
                )
                self.request_timings.add(
                    state["request_id"],
                    "model_invoke",
                    time.perf_counter() - model_started,
                )
                delegated_final = False
                delegation_level = ""
                delegation_profile = ""
                delegation_error = ""
                delegation_enforced = False
                if isinstance(result, AIMessage):
                    answer = _content_text(result.content).strip()
                    turn_tail = [result]
                    delegation_outcome = None
                else:
                    result_messages = result.get("messages", [])
                    turn_tail = _provider_turn_tail(
                        result_messages,
                        prepared_messages[-1],
                    )
                    delegation_outcome = _delegation_payload(turn_tail)
                    answer = self._last_answer(turn_tail)

                pipeline_selection = selected_model_candidate(turn_tail)
                if pipeline_selection is not None:
                    _, selected_model, selected_connection = pipeline_selection
                    candidate = ResolvedChatCandidate(
                        selected_model,
                        selected_connection,
                    )

                delegated = (
                    delegation_outcome
                    if delegation_outcome is not None
                    and delegation_outcome.get("delegated_final") is True
                    else None
                )
                consultation_called = any(
                    _is_delegation_message(message) for message in turn_tail
                )
                if requested_level and (
                    delegated is None
                    or str(delegated.get("level", "")) != requested_level
                ):
                    failed_requested_call = (
                        consultation_called
                        and delegation_outcome is not None
                        and delegation_outcome.get("delegated_final") is False
                        and str(delegation_outcome.get("level", requested_level))
                        == requested_level
                    )
                    retryable_evidence_failure = bool(
                        failed_requested_call
                        and delegation_outcome is not None
                        and delegation_outcome.get("error")
                        == "insufficient_evidence_for_delegation"
                    )
                    if failed_requested_call and not retryable_evidence_failure:
                        delegated = None
                    else:
                        delegation_enforced = True
                        baseline_result = {"ok": True}
                        if evidence_required:
                            baseline_result = await self._ensure_delegation_baseline(
                                state["user_text"]
                            )
                        if baseline_result.get("ok") is True:
                            delegation_outcome = await self._mandatory_consultation(
                                level=requested_level,
                                user_text=state["user_text"],
                            )
                        else:
                            delegation_outcome = {
                                "delegated_final": False,
                                "level": requested_level,
                                "error": "insufficient_evidence_for_delegation",
                                "reason": baseline_result.get(
                                    "reason", "baseline_incomplete"
                                ),
                                "host": baseline_result.get("host", ""),
                                "missing_tools": baseline_result.get(
                                    "missing_tools", []
                                ),
                            }
                        delegated = (
                            delegation_outcome
                            if delegation_outcome.get("delegated_final") is True
                            else None
                        )

                if delegated is not None:
                    delegated_final = True
                    delegation_level = str(delegated.get("level", ""))
                    delegation_profile = str(delegated.get("profile", ""))
                    answer = str(delegated["answer"]).strip()
                    # Delegation is request-local. Preserve ordinary live-tool
                    # evidence, replace any rejected primary final text, and
                    # checkpoint only the canonical delegated answer.
                    turn_tail = _canonical_final_tail(
                        turn_tail,
                        answer,
                        delegated_final=True,
                        delegation_level=delegation_level,
                        delegation_profile=delegation_profile,
                    )
                elif delegation_outcome is not None:
                    delegation_level = str(
                        delegation_outcome.get("level", requested_level or "")
                    )
                    delegation_error = str(
                        delegation_outcome.get("error", "delegation_failed")
                    )
                    answer = delegation_failure_answer(
                        state["user_text"],
                        delegation_level or requested_level or "requested",
                        delegation_error,
                    )
                    turn_tail = _canonical_final_tail(
                        turn_tail,
                        answer,
                        delegated_final=False,
                        delegation_level=delegation_level,
                        delegation_profile="",
                        delegation_error=delegation_error,
                    )
                answer = sanitize_model_output(answer)
                if not answer:
                    raise RuntimeError("model returned no final assistant text")

                runtime_evidence = current_tool_state()
                answer, numeric_mismatch = verify_numeric_answer(
                    state["user_text"],
                    answer,
                    runtime_evidence.entries.values() if runtime_evidence is not None else (),
                )
                if numeric_mismatch:
                    logger.warning(
                        "NUMERIC_ANSWER_MISMATCH request_id=%s: replaced model answer "
                        "with source-derived inventory",
                        state["request_id"],
                    )
                    turn_tail = _canonical_final_tail(turn_tail, answer)

                prompt_for_log = self._build_prompt_messages(
                    candidate,
                    prepared_messages,
                    dynamic_context=dynamic_context,
                    catalog_context=catalog_context,
                    retrieval_context=retrieval_context,
                    static_prefix=static_prefix,
                )
                resident_trace = getattr(self.context_broker, "resident_trace", "off")
                if resident_trace != "off":
                    try:
                        trace_state = current_tool_state()
                        summary, details = _resident_answer_trace(
                            tuple(trace_state.entries.values()) if trace_state else (),
                            dynamic_context=dynamic_context,
                            model_prompt="\n".join(
                                _content_text(message.content) for message in prompt_for_log
                            ),
                            static_prefix=static_prefix,
                            answer=answer,
                            loaded_refs=state.get("loaded_context_refs", ()),
                            pending_refs=state.get("pending_context_refs", ()),
                            later_loaded_refs=(
                                tuple(trace_state.loaded_evidence_part_refs)
                                if trace_state else ()
                            ),
                            model_tool_context="\n".join(
                                _content_text(message.content)
                                for message in turn_tail if isinstance(message, ToolMessage)
                            ),
                        )
                        logger.info("RESIDENT_ANSWER_SUMMARY %s", json.dumps({
                            "request_id": state["request_id"], "mode": resident_trace,
                            **summary,
                        }, ensure_ascii=False, sort_keys=True))
                        for detail in details:
                            if (resident_trace == "gaps"
                                    and detail["observation_in_model_prompt"]
                                    and detail["final_pending_parts"] == 0
                                    and all(value["literal_in_answer"]
                                            for value in detail["values"])):
                                continue
                            logger.info("RESIDENT_ANSWER_FIELD %s", json.dumps({
                                "request_id": state["request_id"], **detail,
                            }, ensure_ascii=False, sort_keys=True))
                    except Exception as exc:  # diagnostics must never block the answer
                        logger.warning(
                            "RESIDENT_ANSWER_TRACE_FAILED request_id=%s error_type=%s",
                            state["request_id"], type(exc).__name__,
                        )
                prefix_hash = _prefix_hash(prompt_for_log)
                record_prefix(
                    prefix_hash=prefix_hash,
                    message_count=len(prompt_for_log),
                )
                logger.info(
                    "LLM_PREFIX %s",
                    json.dumps(
                        {
                            "request_id": state["request_id"],
                            "thread_id": state["thread_id"],
                            "model": candidate.model_name,
                            "prefix_hash": prefix_hash,
                            "message_count": len(prompt_for_log),
                        },
                        sort_keys=True,
                    ),
                )
                logger.info(
                    "FINAL_RESPONSE %s",
                    json.dumps(
                        {
                            "request_id": state["request_id"],
                            "model": candidate.model_name,
                            "connection": candidate.connection_name,
                            "response_chars": len(answer),
                            "delegated_final": delegated_final,
                            "delegation_level": delegation_level,
                            "delegation_profile": delegation_profile,
                            "delegation_error": delegation_error,
                            "delegation_enforced": delegation_enforced,
                            "delegation_evidence_required": evidence_required,
                            "delegation_evidence_ids": [
                                entry.evidence_id
                                for entry in (
                                    current_tool_state().entries.values()
                                    if current_tool_state() is not None
                                    else []
                                )
                                if entry.name != "consult_model"
                                and model_readable(entry)
                            ],
                        },
                        sort_keys=True,
                    ),
                )
                record_final_response(
                    model=candidate.model_name,
                    connection=candidate.connection_name,
                    response_chars=len(answer),
                    delegated_final=delegated_final,
                    delegation_level=delegation_level,
                    delegation_profile=delegation_profile,
                    delegation_error=delegation_error,
                    delegation_enforced=delegation_enforced,
                    delegation_evidence_required=evidence_required,
                )
                if pipeline_selection is None:
                    # Compatibility for direct/plain invocations and unit fakes;
                    # the tool-agent model-call middleware records real attempts.
                    record_model_attempt(
                        label=candidate.label,
                        model=candidate.model_name,
                        connection=candidate.connection_name,
                        outcome="success",
                        model_call_index=1,
                        candidate_index=candidate_index,
                    )
                if failures:
                    logger.warning(
                        "Model fallback succeeded with %s after %s",
                        candidate.label,
                        failures,
                    )
                context.guiding_question_in_last_reply = answer.rstrip().endswith("?")
                if context.guiding_question_in_last_reply:
                    context.turns_since_guiding_question = 0
                evidence_records = [
                    record
                    for record in evidence_manifest()
                    if record["tool"] != "consult_model"
                ]
                record_evidence_manifest(evidence_records)
                answer_metadata: dict[str, object] = {}
                if requested_level or delegation_outcome is not None:
                    answer_metadata.update(
                        {
                            "delegated_final": delegated_final,
                            "delegation_level": delegation_level,
                            "delegation_profile": delegation_profile,
                            "delegation_error": delegation_error,
                        }
                    )
                if evidence_records:
                    answer_metadata["evidence_refs"] = evidence_records
                if (
                    state.get("investigation_workspace")
                    and self.investigation_workspaces is not None
                ):
                    updated_workspace = (
                        await self.investigation_workspaces.record_assessment(
                            state["thread_id"],
                            answer=answer,
                            evidence_refs=[
                                str(record.get("evidence_ref", ""))
                                for record in evidence_records
                                if record.get("evidence_ref")
                            ],
                            pending_refs=list(
                                state.get("pending_context_refs", [])
                            ),
                        )
                    )
                    if updated_workspace is not None:
                        context.active_investigation = {
                            "investigation_id": updated_workspace.investigation_id,
                            "status": updated_workspace.status,
                            "request_type": updated_workspace.request_type,
                            "objective": updated_workspace.objective,
                        }
                return {
                    "answer": answer,
                    "context": context.as_dict(),
                    "messages": self._checkpoint_turn_update(
                        state,
                        answer,
                        metadata=answer_metadata,
                        prepared_messages=prepared_messages,
                    ),
                    "evidence_records": evidence_records,
                    "catalog_context": catalog_context,
                    "retrieval_context": retrieval_context,
                }
            except Exception as exc:
                if "model_started" in locals():
                    self.request_timings.add(
                        state["request_id"],
                        "model_invoke",
                        time.perf_counter() - model_started,
                    )
                logger.exception("Model candidate %s failed", candidate.label)
                if mode != "tool_agent":
                    record_model_attempt(
                        label=candidate.label,
                        model=candidate.model_name,
                        connection=candidate.connection_name,
                        outcome="failed",
                        error_type=type(exc).__name__,
                        model_call_index=1,
                        candidate_index=candidate_index,
                    )
                failures.append(f"{candidate.label}: {type(exc).__name__}")
                if mode == "tool_agent":
                    # The complete ordered candidate list was already exhausted
                    # inside this model call. Re-entering the outer agent would
                    # repeat completed tools.
                    raise

        if not candidates:
            raise RuntimeError("No configured chat model connection is available")
        raise RuntimeError(
            "All configured chat model candidates failed: " + ", ".join(failures)
        )

    # Persist the requested value.
    async def _persist(self, state: AgentState) -> dict:
        started = time.perf_counter()
        context = ConversationContext.from_dict(state["context"])
        if str(state.get("route_decision", {}).get("destination", "")) != (
            "execution_provenance"
        ):
            context.last_execution_manifest = build_execution_manifest(
                snapshot=request_snapshot(),
                route_decision=dict(state.get("route_decision", {})),
                messages=list(state.get("messages", [])),
            )
        persisted_context = context.as_dict()
        outbox_jobs: list[OutboxJob] = []
        if self.persistence_outbox is not None:
            outbox_jobs.append(
                OutboxJob(
                    job_id=f"l2-profile:{state['request_id']}",
                    kind="l2_profile_update",
                    payload={"thread_id": state["thread_id"]},
                )
            )
        if hasattr(self.sessions, "persist_turn"):
            turn_receipt = None
            receipt_repository = getattr(self.sessions, "turn_receipts", None)
            trace = current_orchestration_trace()
            if receipt_repository is not None and trace is not None:
                origin = dict(state.get("request_origin", {}))
                route = {
                    key: trace.route_decision.get(key)
                    for key in (
                        "decision_status",
                        "path_id",
                        "destination",
                        "language",
                        "language_confidence",
                        "matched_record_ids",
                        "evidence_requirements",
                        "policy",
                        "delegation_policy",
                    )
                    if key in trace.route_decision
                }
                turn_receipt = TurnReceiptDraft(
                    request_id=state["request_id"],
                    semantic_catalog_hash=self.semantic_catalog.sha256,
                    route=route,
                    understanding=dict(trace.understanding),
                    model_attempts=[dict(item) for item in trace.model_attempts],
                    final_response=dict(trace.final_response),
                    evidence=[
                        EvidenceReceiptRef.model_validate(item)
                        for item in trace.evidence_records[
                            : receipt_repository.max_evidence_records
                        ]
                    ],
                    answer_sha256=hashlib.sha256(
                        state["answer"].encode("utf-8")
                    ).hexdigest(),
                    channel=str(origin.get("channel", "")),
                    input_chat_id=origin.get("chat_id"),
                    input_user_id=origin.get("user_id"),
                    input_message_id=origin.get("message_id"),
                )
            await self.sessions.persist_turn(
                state["thread_id"],
                state["user_text"],
                state["answer"],
                context_state=persisted_context,
                outbox=self.persistence_outbox,
                outbox_jobs=tuple(outbox_jobs),
                llm_usage=current_llm_usage(),
                user_created_at=state["user_received_at"],
                turn_receipt=turn_receipt,
            )
        else:
            await asyncio.gather(
                self.sessions.append_turn(
                    state["thread_id"],
                    state["user_text"],
                    state["answer"],
                    user_created_at=state["user_received_at"],
                ),
                self.sessions.save_context(state["thread_id"], persisted_context),
            )
        self.request_timings.add(
            state["request_id"], "persist", time.perf_counter() - started
        )
        # _respond_node already returned the canonical Human/AI transcript.
        # Request-local scratch and raw evidence use untracked channels.
        return {
            "context": persisted_context,
            "route_decision": {},
            "route_plan": [],
            "request_understanding": {},
            "context_plan": {},
            "correlated_evidence": {},
            "context_manifest": {},
            "loaded_context_refs": [],
            "pending_context_refs": [],
            "context_window_notice": "",
            "investigation_workspace": {},
            "action_execution": {},
            "detected_language": "",
            "language_confidence": None,
            "resolved_target": {},
            "evidence_bundle": {},
            "response_plan": {},
            "prepared_messages": [],
            "segment_rolled_over": False,
            "dynamic_context": "",
        }

    @staticmethod
    def _fireworks_session_affinity(thread_id: str) -> str:
        """Return a stable opaque routing key without exposing Telegram identity."""

        return hashlib.sha256(f"nerdushbridge:{thread_id}".encode()).hexdigest()

    # Produce static system message for the agent's evidence workflow.
    def _static_system_message(
        self, candidate: ResolvedChatCandidate, *, static_prefix: str = ""
    ) -> SystemMessage:
        connection = self.models.connection(candidate.connection_name)
        content = (
            self.system_prompt + "\n\n" + static_prefix
            if static_prefix
            else self.system_prompt
        )
        if connection.driver == "openai":
            # GPT-5.6+ explicit prompt caching: cache exactly the stable combined
            # behavioral prompt. Conversation state and user content follow in
            # later messages and therefore do not invalidate this prefix.
            return SystemMessage(
                content=[
                    {
                        "type": "text",
                        "text": content,
                        "prompt_cache_breakpoint": {"mode": "explicit"},
                    }
                ]
            )
        # Fireworks prompt caching is automatic for exact common prefixes.
        return SystemMessage(content=content)

    def _understanding_prefix_message(
        self,
        candidate: ResolvedChatCandidate,
        content: str,
    ) -> HumanMessage:
        """Mark a stable or append-only understand prefix as cacheable."""

        connection = self.models.connection(candidate.connection_name)
        if connection.driver == "openai":
            return HumanMessage(
                content=[
                    {
                        "type": "text",
                        "text": content,
                        "prompt_cache_breakpoint": {"mode": "explicit"},
                    }
                ]
            )
        return HumanMessage(content=content)

    def _understanding_history_messages(
        self,
        candidate: ResolvedChatCandidate,
        history: Sequence[Mapping[str, Any]],
    ) -> list[HumanMessage | AIMessage]:
        """Replay exact prior understand inputs and structured outputs."""

        connection = self.models.connection(candidate.connection_name)
        messages: list[HumanMessage | AIMessage] = []
        for item in understanding_prompt_history(history):
            content: Any = item["content"]
            if item["role"] == "assistant":
                if connection.driver == "openai":
                    content = [
                        {
                            "type": "text",
                            "text": content,
                            "prompt_cache_breakpoint": {"mode": "explicit"},
                        }
                    ]
                messages.append(AIMessage(content=content))
            else:
                messages.append(HumanMessage(content=content))
        return messages

    # Invoke the requested value.
    async def _invoke(
        self,
        candidate: ResolvedChatCandidate,
        messages: list,
        *,
        dynamic_context: str,
        catalog_context: str,
        retrieval_context: str,
        mode: str,
        options: dict,
        log_profile: str,
        thread_id: str,
        pipeline_candidates: list[ResolvedChatCandidate] | None = None,
        static_prefix: str = "",
    ):
        # Immutability hierarchy: static prefix -> frozen segment context ->
        # append-only provider transcript -> current turn -> request-local tail.
        # The tail may change on every request; it must never precede the first
        # user message of the append-only transcript.
        prompt_messages = self._build_prompt_messages(
            candidate,
            list(messages),
            dynamic_context=dynamic_context,
            catalog_context=catalog_context,
            retrieval_context=retrieval_context,
            static_prefix=static_prefix,
        )
        if static_prefix:
            logger.info(
                "STATIC_TOPOLOGY_PROMPT %s",
                json.dumps(
                    {
                        "request_id": current_request_id(),
                        "model": candidate.model_name,
                        "connection": candidate.connection_name,
                        "sha256": hashlib.sha256(
                            static_prefix.encode("utf-8")
                        ).hexdigest(),
                        "message_count": len(prompt_messages),
                    },
                    sort_keys=True,
                ),
            )

        if mode == "plain_chat":
            model = self.models.chat(
                candidate.model_name,
                candidate.connection_name,
                options=options,
                log_profile=log_profile,
            )
            retries = self.resilience.retries
            result = await retry_async(
                lambda: model.ainvoke(prompt_messages),
                operation_name=f"provider.{candidate.label}",
                component="provider",
                max_attempts=(retries.provider_max_attempts if retries.enabled else 1),
                initial_delay_seconds=retries.initial_delay_seconds,
                max_delay_seconds=retries.max_delay_seconds,
                retry_predicate=lambda exc: (
                    classify_failure(exc, component="provider").retryable
                ),
                jitter=retries.jitter,
            )
            return sanitize_ai_message(result) if isinstance(result, AIMessage) else result
        if mode == "tool_agent":
            agent = self._agent(
                pipeline_candidates or [candidate],
                base_options=options,
                thread_id=thread_id,
                static_prefix=static_prefix,
            )
            metadata = await self.sessions.metadata(thread_id)
            identity = session_identity(thread_id, metadata)
            runtime_state = current_tool_state()
            iteration_budget = max(
                self.settings.max_tool_iterations,
                (
                    runtime_state.max_model_tool_calls
                    if runtime_state is not None
                    else 0
                ),
            )
            return await agent.ainvoke(
                {"messages": prompt_messages},
                config={"recursion_limit": iteration_budget * 2 + 2},
                context=AgentRuntimeContext(
                    tenant_id=identity.tenant_id,
                    user_id=identity.user_id,
                    session_id=identity.session_id,
                    thread_id=thread_id,
                    allow_cross_session_memory=self.settings.conversation_segments.cross_session_retrieval_enabled,
                ),
            )
        raise RuntimeError(
            f"Unsupported chat mode for candidate {candidate.label}: {mode}"
        )

    def _build_prompt_messages(
        self,
        candidate: ResolvedChatCandidate,
        messages: list,
        *,
        dynamic_context: str,
        catalog_context: str,
        retrieval_context: str,
        static_prefix: str = "",
    ) -> list:
        """Build the provider prompt with all mutable data in the suffix."""

        transcript = list(messages)
        current_turn: list = []
        if transcript and isinstance(transcript[-1], HumanMessage):
            current_turn = [transcript.pop()]

        prompt_messages = [
            self._static_system_message(candidate, static_prefix=static_prefix)
        ]

        # Catalog is the frozen segment context. It may change only when a
        # segment rolls over, which intentionally starts a new cache chain.
        if catalog_context:
            prompt_messages.append(SystemMessage(content=catalog_context))

        prompt_messages.extend(transcript)
        prompt_messages.extend(current_turn)

        tail_message = self._dynamic_tail_message(
            dynamic_context=dynamic_context,
            retrieval_context=retrieval_context,
        )
        if tail_message is not None:
            prompt_messages.append(tail_message)

        return prompt_messages

    # Produce dynamic tail message for the agent's evidence workflow.
    @staticmethod
    def _dynamic_tail_message(
        *,
        dynamic_context: str,
        retrieval_context: str,
    ) -> SystemMessage | None:
        blocks = [
            block
            for block in (
                retrieval_context,
                dynamic_context,
            )
            if block
        ]
        if not blocks:
            return None
        return SystemMessage(content="\n\n".join(blocks))

    # Publish progress.
    @staticmethod
    def _publish_progress(
        callback: ProgressCallback | None,
        event: ProgressEvent,
    ) -> None:
        if callback is None:
            return
        try:
            callback(event)
        except Exception:
            logger.exception(
                "Progress callback failed request_id=%s phase=%s",
                event.request_id,
                event.phase,
            )

    async def _invoke_graph_with_progress(
        self,
        inputs: dict[str, object],
        *,
        config: dict[str, object],
        callback: ProgressCallback,
    ) -> dict[str, object]:
        """Drain LangGraph updates/custom streams and retain only final text."""

        answer = ""
        with progress_callback_scope(callback):
            async for part in self.graph.astream(
                inputs,
                config=config,
                stream_mode=["updates", "custom"],
            ):
                mode, payload = split_stream_part(part)
                if mode == "custom":
                    event = ProgressEvent.from_payload(payload)
                    if event is not None and event.request_id == inputs["request_id"]:
                        self._publish_progress(callback, event)
                    continue
                if mode != "updates" or not isinstance(payload, Mapping):
                    continue
                for update in payload.values():
                    if isinstance(update, Mapping) and update.get("answer"):
                        answer = str(update["answer"])
        if not answer:
            raise RuntimeError("graph stream completed without a final answer")
        return {"answer": answer}

    # Own one user turn, from session admission through graph execution and final
    # delivery.
    # The runtime owns the thread lock, evidence scope, progress events, and turn receipt
    # around model calls.
    async def respond(
        self,
        thread_id: str,
        user_text: str,
        *,
        routing_text: str | None = None,
        request_id: str | None = None,
        progress_callback: ProgressCallback | None = None,
        request_origin: Mapping[str, object] | None = None,
    ) -> str:
        request_id = request_id or str(uuid.uuid4())
        routing_text = user_text if routing_text is None else routing_text
        request_fingerprint = _text_fingerprint(routing_text)
        self.request_timings.start(request_id, thread_id)
        self._publish_progress(
            progress_callback,
            ProgressEvent.create(request_id=request_id, phase="queued"),
        )
        success = False
        failure_type = ""
        deadlines = self.resilience.deadlines
        request_timeout = (
            deadlines.request_timeout_seconds if deadlines.enabled else None
        )
        with (
            llm_request_context(request_id),
            orchestration_trace_context(request_id),
            request_deadline_scope(request_timeout),
        ):
            try:
                lock_started = time.perf_counter()
                async with self._thread_execution_lock(thread_id):
                    self.request_timings.add(
                        request_id,
                        "thread_lock_wait",
                        time.perf_counter() - lock_started,
                    )
                    logger.info(
                        "Agent request started request_id=%s thread_id=%s "
                        "routing_fingerprint=%s",
                        request_id,
                        thread_id,
                        request_fingerprint,
                    )
                    answer = await self._execute_request(
                        request_id=request_id,
                        thread_id=thread_id,
                        user_text=user_text,
                        routing_text=routing_text,
                        request_fingerprint=request_fingerprint,
                        progress_callback=progress_callback,
                        request_origin=request_origin,
                    )
                logger.info("Agent request completed request_id=%s", request_id)
                success = True
                self._publish_progress(
                    progress_callback,
                    ProgressEvent.create(
                        request_id=request_id,
                        phase="completed",
                        status="completed",
                    ),
                )
                return answer
            except RequestDeadlineExceeded as exc:
                failure_type = exc.code
                answer = deadline_failure_answer(user_text)
                record_final_response(
                    model="runtime",
                    connection="",
                    response_chars=len(answer),
                    delegated_final=False,
                    delegation_level="",
                    delegation_profile="",
                    delegation_error=exc.code,
                    deadline_operation=exc.operation,
                )
                self._publish_progress(
                    progress_callback,
                    ProgressEvent.create(
                        request_id=request_id,
                        phase="completed",
                        status="failed",
                        detail=exc.code,
                    ),
                )
                logger.warning(
                    "REQUEST_DEADLINE_EXCEEDED request_id=%s operation=%s",
                    request_id,
                    exc.operation,
                )
                return answer
            except DataIntegrityError:
                failure_type = "data_integrity_failed"
                answer = operational_failure_answer(
                    user_text,
                    "data_integrity_failed; evidence failed verification",
                )
                record_final_response(
                    model="runtime",
                    connection="",
                    response_chars=len(answer),
                    delegated_final=False,
                    delegation_level="",
                    delegation_profile="",
                    delegation_error=failure_type,
                )
                self._publish_progress(
                    progress_callback,
                    ProgressEvent.create(
                        request_id=request_id,
                        phase="completed",
                        status="failed",
                        detail=failure_type,
                    ),
                )
                logger.error(
                    "DATA_INTEGRITY_FAILED request_id=%s", request_id
                )
                return answer
            except GraphRecursionError:
                failure_type = "tool_iteration_limit"
                answer = operational_failure_answer(
                    user_text,
                    "tool_iteration_limit; partial evidence was retained",
                )
                record_final_response(
                    model="runtime",
                    connection="",
                    response_chars=len(answer),
                    delegated_final=False,
                    delegation_level="",
                    delegation_profile="",
                    delegation_error=failure_type,
                )
                self._publish_progress(
                    progress_callback,
                    ProgressEvent.create(
                        request_id=request_id,
                        phase="completed",
                        status="failed",
                        detail=failure_type,
                    ),
                )
                logger.warning(
                    "MODEL_TOOL_ITERATION_LIMIT request_id=%s",
                    request_id,
                )
                return answer
            except Exception as exc:
                failure_type = type(exc).__name__
                self._publish_progress(
                    progress_callback,
                    ProgressEvent.create(
                        request_id=request_id,
                        phase="completed",
                        status="failed",
                        detail=failure_type,
                    ),
                )
                logger.exception("Agent request failed request_id=%s", request_id)
                raise
            finally:
                timing = self.request_timings.finish(request_id, success=success)
                emit_orchestration_baseline(
                    timing=timing,
                    usage=current_llm_usage(),
                    success=success,
                    failure_type=failure_type,
                )

    # Run the prepared request inside its bounded graph and return the verified answer.
    # The graph controls routing, evidence collection, response generation, and
    # recoverable failures.
    async def _execute_request(
        self,
        *,
        request_id: str,
        thread_id: str,
        user_text: str,
        routing_text: str,
        request_fingerprint: str,
        progress_callback: ProgressCallback | None,
        request_origin: Mapping[str, object] | None,
    ) -> str:
        with tool_request_scope(
            request_id,
            user_text=user_text,
            evidence_ttl_seconds=getattr(
                getattr(self.settings, "tool_cache", None),
                "live_freshness_seconds",
                120.0,
            ),
            max_model_tool_calls=self.settings.max_model_tool_calls,
            max_identical_model_tool_calls=(
                self.settings.max_identical_model_tool_calls
            ),
            reserved_evidence_part_tool_calls=(
                self.context_broker.reserved_evidence_part_tool_calls
                if requires_complete_evidence(user_text)
                else 0
            ),
            evidence_part_tokens=self.evidence_part_tokens,
            chars_per_token=self.conversation_segments.chars_per_token,
            enabled_collector_sources=self.enabled_collector_sources,
        ):
            logger.info(
                "COLLECTOR_SOURCE_POLICY request_id=%s enabled=%s disabled=%s",
                request_id,
                sorted(self.enabled_collector_sources),
                sorted(
                    set(CollectorSourcesSettings.model_fields)
                    - self.enabled_collector_sources
                ),
            )
            semaphore_started = time.perf_counter()
            deadlines = self.resilience.deadlines
            async with bounded_acquire(
                self._request_semaphore,
                operation_name="agent_slot_wait",
                timeout_seconds=(
                    deadlines.request_slot_timeout_seconds
                    if deadlines.enabled
                    else None
                ),
            ):
                self.request_timings.add(
                    request_id,
                    "agent_slot_wait",
                    time.perf_counter() - semaphore_started,
                )
                graph_started = time.perf_counter()
                try:
                    graph_inputs = {
                        "request_id": request_id,
                        "thread_id": thread_id,
                        "user_text": user_text,
                        "routing_text": routing_text,
                        "request_fingerprint": request_fingerprint,
                        "user_received_at": time.time(),
                        "request_origin": dict(request_origin or {}),
                    }
                    graph_config = {"configurable": {"thread_id": thread_id}}
                    if progress_callback is None:
                        result = await self.graph.ainvoke(
                            graph_inputs,
                            config=graph_config,
                        )
                    else:
                        result = await self._invoke_graph_with_progress(
                            graph_inputs,
                            config=graph_config,
                            callback=progress_callback,
                        )
                finally:
                    self.request_timings.add(
                        request_id,
                        "graph_total",
                        time.perf_counter() - graph_started,
                    )

            snapshot = request_snapshot()
            snapshot["calls"] = [
                call
                for call in snapshot["calls"]
                if call.get("name") != "consult_model"
            ]
            snapshot["entries"] = [
                entry
                for entry in snapshot["entries"]
                if entry.get("name") != "consult_model"
            ]
            return str(result["answer"])

    # Clear thread.
    async def clear_thread(self, thread_id: str) -> None:
        await self.sessions.clear(thread_id)
        if self.investigation_workspaces is not None:
            workspace = await self.investigation_workspaces.load(thread_id)
            if workspace is not None:
                workspace.status = "complete"
                await self.investigation_workspaces.save(thread_id, workspace)

    # Produce last answer for the agent's evidence workflow.
    @staticmethod
    def _last_answer(messages: list) -> str:
        for message in reversed(messages):
            if isinstance(message, AIMessage) and not getattr(
                message, "tool_calls", None
            ):
                return _content_text(message.content).strip()
        return ""
