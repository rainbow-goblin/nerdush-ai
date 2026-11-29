"""Bounded E0 runtime: topology2 is the sole infrastructure source."""

from __future__ import annotations

from nerdush.organization import organization_request

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
)
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from nerdush.config import CollectorSourcesSettings
from nerdush.data_integrity import DataIntegrityError
from nerdush.memory import EvidenceReceiptRef, OutboxJob, TurnReceiptDraft
from nerdush.models import ResolvedChatCandidate
from nerdush.observability import (
    RequestTimingRegistry,
    current_llm_usage,
    current_orchestration_trace,
    emit_orchestration_baseline,
    llm_request_context,
    orchestration_trace_context,
    record_final_response,
    record_node_outcome,
    record_resilience_event,
)
from nerdush.tool_runtime import (
    request_snapshot,
    set_tool_request_language,
    tool_request_scope,
)

from .context import ConversationContext
from .e0_core import (
    E0Nodes,
)
from .e0_core import (
    canonical_transcript as _canonical_transcript,
)
from .e0_core import (
    content_text as _content_text,
)
from .failure_messages import operational_failure_answer, continuity_failure_answer
from .budget_middleware import ModelInputBudgetExceeded
from nerdush.memory.segment_manager import ConversationContinuityUnavailable
from .model_pipeline import ModelCallCandidate, ModelCallPipelineMiddleware
from .progress import (
    ProgressCallback,
    ProgressEvent,
    emit_graph_progress,
    progress_callback_scope,
    progress_phase_for_node,
    split_stream_part,
)
from .provenance import build_execution_manifest
from .resilience import (
    RequestDeadlineExceeded,
    bounded_acquire,
    deadline_failure_answer,
    request_deadline_scope,
    retry_async,
)
from .runtime_context import AgentRuntimeContext
from .state import AgentState
from .topology2_tool import graph_scope

from nerdush.images import image_metadata

logger = logging.getLogger(__name__)


def _text_fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _configured_infrastructure_sources(service) -> frozenset[str]:
    """Expose configured acquisition sources to the shared request policy."""
    if service is None:
        return frozenset()
    sources = {name for name in service.adapters if service.enabled(name)}
    diagnostics = getattr(service, "external_network", None)
    if getattr(diagnostics, "probes_configured", False) is True:
        sources.add("network_probe")
    return frozenset(sources)


class AgentService(E0Nodes):
    def __init__(
        self,
        *,
        settings,
        models,
        sessions,
        tools,
        topology2,
        query_service,
        infrastructure_service=None,
        request_timings=None,
        segment_manager=None,
        persistence_outbox=None,
        nlp_router=None,
        checkpointer=None,
        organization_settings=None,
        image_settings=None,
    ):
        from nerdush.images import ImageSettings
        self.image_settings = image_settings or ImageSettings()
        self.organization_settings = organization_settings
        tool_names = [tool.name for tool in tools]
        if ("query_infrastructure" not in tool_names
                or len(tool_names) != len(set(tool_names))
                or set(tool_names) - {"query_topology", "query_monitoring_problems", "query_livestatus",
                                      "query_infrastructure", "search_web", "resolve_dns",
                                      "search_conversation_segments", "get_conversation_segment"}):
            raise ValueError("Executor requires query_infrastructure and distinct registered tools")
        self.settings, self.models, self.sessions, self.tools = (
            settings,
            models,
            sessions,
            tools,
        )
        # Legacy registrations may remain for isolated compatibility consumers;
        # every active model and action uses the shared infrastructure boundary.
        self.model_tools = [tool for tool in tools if tool.name in {
            "query_infrastructure", "search_web", "resolve_dns", "search_conversation_segments", "get_conversation_segment"}]
        self._tools_by_name = {tool.name: tool for tool in self.tools}
        self.topology2, self.query_service = topology2, query_service
        self.infrastructure_service = infrastructure_service
        if infrastructure_service is not None:
            infrastructure_service.presentation = settings.e0.presentation
        from nerdush.models.reference_context import ResponseBaseRepository
        self.response_bases = ResponseBaseRepository(
            getattr(sessions, "redis", None), settings.reference_context,
            logging_enabled=getattr(getattr(models, "llm_logging", None), "enabled", True))
        self._reference_cache = None
        if settings.reference_context.enabled:
            # The reference is a normal message for every provider. Keeping the
            # same catalogue in tool metadata would count and send it twice.
            for tool in self.model_tools:
                if tool.name == "query_infrastructure":
                    # CLI discovery and execution retain the same registered
                    # tool object and therefore publish the same description.
                    tool.description = settings.reference_context.tool_description
        self.standard = settings.interface_standard
        from nerdush.memory.selections import SelectionArchive
        self.selection_archive = SelectionArchive(settings.topology2_query, getattr(sessions, "redis", None))
        self.schema_hash = hashlib.sha256(
            json.dumps([convert_to_openai_tool(tool) for tool in
                        [*self.model_tools, self.standard.answer_transport_model]],
                       ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        self.nlp_router = nlp_router
        self.request_timings = request_timings or RequestTimingRegistry()
        self.segment_manager, self.persistence_outbox = (
            segment_manager,
            persistence_outbox,
        )
        self.checkpointer = checkpointer
        self.resilience = settings.resilience
        self.context_broker = settings.context_broker
        self.conversation_segments = settings.conversation_segments
        self._enabled_collector_sources = _configured_infrastructure_sources(infrastructure_service) | (
            frozenset({"web_search"}) if "search_web" in tool_names
            and self.context_broker.collector_sources.web_search else frozenset()
        )
        self.evidence_part_tokens = min(
            self.context_broker.evidence_part_tokens,
            max(128, self.conversation_segments.tool_result_reserve_tokens // 2),
        )
        self.system_prompt = models.defaults.system_prompt
        self._agents, self._locks, self._lock_users = {}, {}, {}
        self._locks_guard = asyncio.Lock()
        self._request_semaphore = asyncio.Semaphore(settings.max_concurrent_requests)
        builder = StateGraph(AgentState)
        for name, handler in (
            ("load_context", self._load_context),
            ("detect_language", self._detect_language_node),
            ("route_request", self._route_request_node),
            ("prepare_prompt", self._prepare_prompt_node),
            ("respond", self._respond_node),
            ("present_answer", self._present_answer_node),
            ("persist", self._persist),
        ):
            builder.add_node(name, self._observed_node(name, handler))
        builder.add_edge(START, "load_context")
        builder.add_edge("load_context", "detect_language")
        builder.add_edge("detect_language", "route_request")
        builder.add_edge("route_request", "prepare_prompt")
        builder.add_edge("prepare_prompt", "respond")
        builder.add_edge("respond", "present_answer")
        builder.add_edge("present_answer", "persist")
        builder.add_edge("persist", END)
        self.graph = builder.compile(checkpointer=checkpointer)

    @property
    def enabled_collector_sources(self):
        from nerdush.organization import OrganizationService
        service = self.infrastructure_service
        if isinstance(service, OrganizationService):
            return _configured_infrastructure_sources(service) | (
                self._enabled_collector_sources & {"web_search"})
        return self._enabled_collector_sources

    @enabled_collector_sources.setter
    def enabled_collector_sources(self, value):
        self._enabled_collector_sources = value

    def _observed_node(
        self,
        name: str,
        handler: Callable[[AgentState], Awaitable[dict]],
    ) -> Callable[[AgentState], Awaitable[dict]]:
        # Execute the wrapped graph node and record its progress and outcome.
        async def observed(state: AgentState) -> dict:
            started = time.perf_counter()
            operation_id = uuid.uuid4().hex
            phase = progress_phase_for_node(name)
            if phase is not None:
                emit_graph_progress(
                    ProgressEvent.create(
                        request_id=state["request_id"],
                        phase=phase,
                        status="started",
                        node=name,
                        operation_id=operation_id,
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
                            operation_id=operation_id,
                            elapsed_seconds=time.perf_counter() - started,
                            metadata={"error": type(exc).__name__},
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
                            operation_id=operation_id,
                            elapsed_seconds=time.perf_counter() - started,
                            metadata=self._node_progress_metadata(name, state, result),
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

    @staticmethod
    def _node_progress_metadata(name: str, state: dict, result: dict) -> dict:
        """Expose measured node outcomes, without user text or conversation content."""
        if name == "load_context":
            messages = result.get("messages", state.get("messages", []))
            return {"messages": sum(not isinstance(message, RemoveMessage) for message in messages)}
        if name == "detect_language":
            return {"language": result.get("detected_language", "xx")}
        if name == "route_request":
            return {"route": result.get("route_decision", {}).get("destination", "")}
        if name == "prepare_prompt":
            return {"level": result.get("response_plan", {}).get("execution_level", "E0"),
                    "messages": len(result.get("prepared_messages", []))}
        return {}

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
                if self.segment_manager:
                    async with self.segment_manager.session_operation(thread_id):
                        yield
                else:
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
        """Detect input language without deciding conversational meaning."""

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
        reference = bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,253}", routing_text))
        nonlinguistic = reference and (bool(re.fullmatch(r"[A-Z0-9]+", routing_text)) or any(
            character.isdigit() or character in ".:-" for character in routing_text))
        nonlinguistic = nonlinguistic or (not routing_text.strip() and bool(state.get("images")))
        if self.settings.response_language.inherit_short_reference_language and nonlinguistic:
            for message in reversed(state.get("messages", [])):
                if not isinstance(message, HumanMessage):
                    continue
                previous = _content_text(message.content).strip()
                if len(previous.split()) < self.settings.response_language.history_language_min_words:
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

    @staticmethod
    def _verified_routing_text(state: AgentState) -> str:
        """Fail closed if request-local graph channels were mixed or replaced."""

        routing_text = str(state["routing_text"] if state.get("routing_text") is not None
                           else state.get("user_text") or "")
        expected = str(state.get("request_fingerprint") or "")
        actual = _text_fingerprint(routing_text)
        if expected and actual != expected:
            raise RuntimeError("request_routing_envelope_mismatch")
        return routing_text

    @staticmethod
    def _checkpoint_turn_update(
        state: AgentState,
        answer: str,
        *,
        metadata: dict[str, object],
        prepared_messages: list | None = None,
    ) -> list:
        from nerdush.memory.sessions import SessionRepository
        ids = SessionRepository.message_ids(state["thread_id"], state["request_id"])
        current_user = HumanMessage(content=state["user_text"], id=ids[0],
                                    additional_kwargs=image_metadata(state.get("images", [])))
        final = AIMessage(content=answer, id=ids[1], additional_kwargs=metadata)
        if state.get("segment_rolled_over"):
            frozen = prepared_messages or [current_user]
            return [
                RemoveMessage(id=REMOVE_ALL_MESSAGES),
                *_canonical_transcript(frozen),
                final,
            ]
        return [current_user, final]

    def _agent(
        self,
        candidates: list[ResolvedChatCandidate],
        *,
        base_options: dict,
        thread_id: str,
        static_prefix: str = "",
        tools: list | None = None,
        system_prompt: str | None = None,
    ):
        active_tools = list(self.model_tools) if tools is None else tools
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
                    api_model_name=profile.model,
                    connection_name=candidate.connection_name,
                    model=self.models.chat(
                        candidate.model_name,
                        candidate.connection_name,
                        options=options,
                        log_profile=f"combined:{candidate.label}",
                    ),
                    static_system_message=self._static_system_message(
                        candidate, static_prefix=static_prefix, system_prompt=system_prompt
                    ),
                    context_length=context_length,
                    max_output_tokens=configured_output,
                    supports_images=getattr(profile, "supports_images", False),
                )
            )

        options_key = json.dumps(options_by_candidate, sort_keys=True, default=str)
        labels_key = ",".join(candidate.label for candidate in candidates)
        stable_prompt = self.system_prompt if system_prompt is None else system_prompt
        static_hash = hashlib.sha256(
            (stable_prompt + "\n\n" + static_prefix).encode("utf-8")
        ).hexdigest()
        cache_key = (
            f"pipeline:{labels_key}:{options_key}:{static_hash}:{",".join(t.name for t in active_tools)}"
        )
        if cache_key not in self._agents:
            self._agents[cache_key] = create_agent(
                model=pipeline[0].model,
                tools=active_tools,
                response_format=ToolStrategy(self.settings.interface_standard.answer_transport_model,
                                             handle_errors=False),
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
                        tools=active_tools,
                        answer_schema=self.settings.interface_standard.answer_transport_model,
                        search_round_limit=min(self.settings.max_tool_iterations,
                                               max(0, self.settings.max_model_calls - 1)),
                        runtime_messages=self.settings.e0_declaration.runtime_messages,
                        sessions=self.sessions,
                        image_settings=self.image_settings,
                    ),
                ],
            )
        return self._agents[cache_key]

    def _reference_context(self):
        """Render catalogue and overview once per published graph/index bundle."""
        from nerdush.infrastructure_query.capabilities import compact_index
        from nerdush.models.reference_context import ReferenceContext, digest
        from nerdush.topology2.context_map import overview
        from nerdush.topology2.cypher_graph import GraphSchema
        policy = self.settings.reference_context
        if not policy.enabled:
            return None
        resident = (self.topology2.capture() if policy.mode == "catalogue_overview"
                    and getattr(self.topology2, "ready", False) else None)
        query_instructions = self.settings.e0_declaration.tools["query_infrastructure"].description
        creation_policy = (policy.creation_instructions, policy.creation_reasoning_effort, policy.creation_max_output_tokens)
        from nerdush.organization import organization_id
        key = (organization_id(), resident.generation if resident else None, resident.collected_at if resident else None,
               getattr(resident.snapshot.indexes, "build_id", None) if resident else None,
               policy.mode, policy.instructions, query_instructions, creation_policy)
        if self._reference_cache and self._reference_cache[0] == key:
            return self._reference_cache[1]
        service = self.infrastructure_service
        catalogue = (compact_index(service, GraphSchema(service.graph.schema))
                     if service is not None and getattr(service, "graph", None) is not None else "")
        topology = (overview(resident) if resident else {"metadata": {
            "format": "nerdush-topology-overview-v1", "status": "unavailable",
            "coverage": "unknown", "collected_at": None,
            "reason": "Resident graph is not published; use query_infrastructure for available sources and saved selections."}}
            if policy.mode == "catalogue_overview" else None)
        map_text = json.dumps(topology, ensure_ascii=False, sort_keys=True, separators=(",", ":")) if topology else ""
        content = policy.instructions + "\n" + json.dumps(
            {"catalogue": catalogue, "query_instructions": query_instructions,
             **({"overview": topology} if topology else {})},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        reference = ReferenceContext(content, digest(policy.instructions + "\n" + catalogue + "\n" + query_instructions
                                     + json.dumps(creation_policy)), digest(map_text),
                                     policy.creation_max_output_tokens + self.conversation_segments.per_message_overhead_tokens)
        self._reference_cache = key, reference
        return reference

    def _response_language_block(self, state: AgentState) -> str:
        """Render the configured default-language context for this message.

        Placed in the request-local dynamic context, below the L1 history, so it
        never invalidates the static prompt prefix cache.
        """

        settings = getattr(self.settings, "response_language", None)
        if settings is None or not settings.enabled or not settings.context_template:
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
        return settings.context_template.format(
            name=name, language=language, confidence=float(confidence)
        )

    async def _persist(self, state: AgentState) -> dict:
        started = time.perf_counter()
        context = ConversationContext.from_dict(state["context"])
        snapshot = request_snapshot()
        # Keep the last actual tool execution available across explanations and
        # clarification turns, without classifying their wording in code.
        if snapshot.get("calls") or not context.last_execution_manifest:
            context.last_execution_manifest = build_execution_manifest(
                snapshot=snapshot,
                route_decision=dict(state.get("route_decision", {})),
                messages=list(state.get("messages", [])),
            )
        persisted_context = context.as_dict()
        outbox_jobs: list[OutboxJob] = []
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
                    semantic_catalog_hash=self.schema_hash,
                    route=route,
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
            entity_references = {}
            entity_locators = {}
            for reference in getattr(state["answer"], "result_refs", ()):
                try:
                    selected = self.query_service.result(reference, scope=graph_scope())
                except ValueError:
                    continue
                entity_references.update(selected.get("entity_references", {}))
                entity_locators.update(selected.get("entity_locators", {}))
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
                request_id=state["request_id"],
                lock_token=(self.segment_manager.lock_token(state["thread_id"])
                            if self.segment_manager else None),
                entity_references=entity_references,
                entity_locators=entity_locators,
                images=state.get("images", []),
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
        if self.segment_manager:
            await self.segment_manager.queue_completed_turn(state["thread_id"])
        return {
            "context": persisted_context,
            "route_decision": {},
            "route_plan": [],
            "response_plan": {},
            "prepared_messages": [],
            "segment_rolled_over": False,
            "draft": {},
            "detected_language": "",
            "language_confidence": None,
        }

    @staticmethod
    def _fireworks_session_affinity(thread_id: str) -> str:
        """Return a stable opaque routing key without exposing Telegram identity."""

        return hashlib.sha256(f"nerdushbridge:{thread_id}".encode()).hexdigest()

    def _static_system_message(
        self, candidate: ResolvedChatCandidate, *, static_prefix: str = "",
        system_prompt: str | None = None,
    ) -> SystemMessage:
        connection = self.models.connection(candidate.connection_name)
        selected_prompt = self.system_prompt if system_prompt is None else system_prompt
        content = (
            selected_prompt + "\n\n" + static_prefix
            if static_prefix
            else selected_prompt
        )
        from nerdush import __version__
        # This prefix is rebuilt for each failover candidate, so self-identification
        # describes the actual responding model, never the configured primary.
        content += "\n\n" + self.settings.e0_declaration.runtime_messages["runtime_identity"].format(data=json.dumps({
            "assistant": "Nerdush AI", "version": __version__,
            "current_model": self.models.model(candidate.model_name).model,
            "available_tools": [tool.name for tool in self.model_tools],
            "enabled_infrastructure_sources": sorted(self.enabled_collector_sources),
            "capabilities": self.settings.e0_declaration.runtime_messages["runtime_capabilities"],
        }, ensure_ascii=False))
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
                        answer = update["answer"]
        if not answer:
            raise RuntimeError("graph stream completed without a final answer")
        return {"answer": answer}

    @organization_request
    async def respond(
        self,
        thread_id: str,
        user_text: str,
        *,
        routing_text: str | None = None,
        images: list | None = None,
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
            progress_callback_scope(progress_callback),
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
                        images=images or [],
                        request_fingerprint=request_fingerprint,
                        progress_callback=progress_callback,
                        request_origin=request_origin,
                    )
                logger.info("Agent request completed request_id=%s", request_id)
                success = self.request_timings.answer_status(request_id) != 'failed'
                if not success:
                    failure_type = 'answer_contract_failed'
                self._publish_progress(
                    progress_callback,
                    ProgressEvent.create(
                        request_id=request_id,
                        phase="completed",
                        status="completed" if success else "failed",
                    ),
                )
                return answer
            except ModelInputBudgetExceeded:
                failure_type = "model_input_budget_exceeded"
                self._publish_progress(progress_callback, ProgressEvent.create(
                    request_id=request_id, phase="completed", status="failed", detail=failure_type))
                logger.warning("MODEL_INPUT_BUDGET_EXCEEDED request_id=%s", request_id)
                return operational_failure_answer(user_text, failure_type)
            except ConversationContinuityUnavailable:
                failure_type = "conversation_continuity_unavailable"
                self._publish_progress(progress_callback, ProgressEvent.create(
                    request_id=request_id, phase="completed", status="failed", detail=failure_type))
                logger.warning("CONVERSATION_CONTINUITY_UNAVAILABLE request_id=%s", request_id)
                return continuity_failure_answer(user_text)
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
                        metadata={"error": exc.code},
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
                        metadata={"error": failure_type},
                    ),
                )
                logger.error("DATA_INTEGRITY_FAILED request_id=%s", request_id)
                return answer
            except GraphRecursionError:
                failure_type = "tool_iteration_limit"
                from nerdush.tool_runtime import current_tool_state
                runtime = current_tool_state()
                answer = self.settings.e0.presentation.message_formats.label(
                    'observations.search_limit', runtime.detected_language if runtime is not None else 'en')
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
                        metadata={"error": failure_type},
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
                        metadata={"error": failure_type},
                    ),
                )
                logger.exception("Agent request failed request_id=%s", request_id)
                raise
            finally:
                usage = current_llm_usage()
                # Committed turns already account for usage in their transaction.
                # A failed attempt uses the same session metadata counters.
                if not success and usage.get("calls"):
                    try:
                        if await self.sessions.completed_turn(thread_id, request_id, user_text,
                                                               **({"images": images} if images else {})) is None:
                            await self.sessions.record_llm_usage(thread_id, usage)
                    except Exception:
                        logger.exception("FAILED_REQUEST_USAGE_PERSIST_FAILED request_id=%s", request_id)
                timing = self.request_timings.finish(request_id, success=success, usage=usage)
                emit_orchestration_baseline(
                    timing=timing,
                    usage=current_llm_usage(),
                    success=success,
                    failure_type=failure_type,
                )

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
        images: list | None = None,
    ) -> str:
        if hasattr(self.sessions, "completed_turn"):
            committed = await self.sessions.completed_turn(thread_id, request_id, user_text,
                                                               **({"images": images} if images else {}))
            if committed is not None:
                return committed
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
                min(
                    self.context_broker.reserved_evidence_part_tool_calls,
                    self.settings.max_model_tool_calls - 1,
                )
            ),
            evidence_part_tokens=self.evidence_part_tokens,
            chars_per_token=self.conversation_segments.chars_per_token,
            enabled_collector_sources=self.enabled_collector_sources,
            interface_standard=self.standard,
            tool_cache=getattr(self.settings, "tool_cache", None),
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
                result_scope = graph_scope()
                archive = await self.selection_archive.load(thread_id)
                self.query_service.begin_scope(result_scope, inherited=archive.get("results", {}),
                                               primary_refs=archive.get("primary_refs"),
                                               presentation=archive.get("presentation"))
                try:
                    graph_inputs = {
                        "request_id": request_id,
                        "thread_id": thread_id,
                        "user_text": user_text,
                        "images": image_metadata(images or []).get("nerdush_images", []),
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
                    final = result.get("answer", "")
                    selected = {}
                    for reference in getattr(final, "result_refs", ()):
                        try:
                            selected[reference] = self.query_service.result(reference, scope=result_scope)
                        except ValueError:
                            continue
                    if selected:
                        await self.selection_archive.save(thread_id, selected, getattr(final, "presentation", {}))
                finally:
                    self.query_service.release(result_scope)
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
            return result["answer"]
