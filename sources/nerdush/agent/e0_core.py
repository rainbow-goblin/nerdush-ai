"""The request nodes for the topology2 E0 conversation graph."""

from __future__ import annotations

import hashlib
import json
import logging
import time

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
)
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from nerdush.config import ModelCandidate
from nerdush.context_budget import calculate_input_budget
from nerdush.memory.segment_manager import session_identity
from nerdush.observability import (
    current_request_id,
    record_final_response,
    record_route_decision,
)
from nerdush.tool_runtime import tool_call_origin

from .context import ConversationContext
from .intent import RequestUnderstanding
from .model_pipeline import selected_model_candidate
from .presentation import (
    AnswerContent,
    AnswerDraft,
    parse_draft,
    render_answer,
)
from .progress import progress_operation
from .runtime_context import AgentRuntimeContext
from .tool_selection import initial_domains
from .topology2_actions import Topology2Actions
from .topology2_tool import graph_scope

logger = logging.getLogger(__name__)



def content_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            str(item.get("text", "")) for item in value if isinstance(item, dict)
        )
    return str(value)


def canonical_transcript(messages: list) -> list:
    return [
        m
        for m in messages
        if isinstance(m, HumanMessage)
        or (
            isinstance(m, AIMessage)
            and content_text(m.content).strip()
            and not m.tool_calls
        )
    ]


class E0Nodes:
    """A single graph source, a model/tool cycle, and deterministic presentation."""

    async def initialize(self) -> None:
        if self.checkpointer is not None:
            await self.checkpointer.asetup()
        if self.nlp_router is not None:
            await self.nlp_router.initialize()

    async def _load_context(self, state: dict) -> dict:
        current = list(state.get("messages", []))
        history = current or await (
            self.segment_manager.working_messages(state["thread_id"])
            if self.segment_manager
            else self.sessions.load(state["thread_id"])
        )
        context = ConversationContext.from_dict(
            await self.sessions.load_context(state["thread_id"])
        )
        context.update(state["user_text"])
        preferences = {}
        if self.settings.persona.enabled:
            metadata = await self.sessions.metadata(state["thread_id"])
            conversation_id = metadata.get("conversation_id")
            if conversation_id:
                preferences = await self.sessions.persona_preferences(conversation_id)
        update = {
            "persona_preferences": preferences,
            "rendered_answer": "",
            "context": context.as_dict(),
            "route_plan": [],
            "route_decision": {},
            "request_understanding": {},
            "draft": {},
            "answer": "",
            "segment_rolled_over": False,
        }
        if not current or current != canonical_transcript(current):
            update["messages"] = [
                RemoveMessage(id=REMOVE_ALL_MESSAGES),
                *canonical_transcript(history),
            ]
        return update

    async def _route_request_node(self, state: dict) -> dict:
        observation = {
            "decision_status": "unmatched",
            "destination": "e0",
            "route_plan": [],
            "profile": "E0",
        }
        if self.nlp_router:
            decision = await self.nlp_router.route(
                self._verified_routing_text(state),
                state.get("messages", []),
                language=state.get("detected_language"),
                language_confidence=state.get("language_confidence"),
            )
            observation.update(decision.as_dict())
        plans = observation.get("route_plan", [])
        if observation.get("destination") == "execution_provenance":
            observation["request_kind"] = "execution_provenance"
        supported = {
            "monitoring_summary",
            "host_status",
            "host_logs_today",
            "compare_hosts",
            "host_group_report",
            "fleet_resources",
        }
        deterministic = (
            observation.get("decision_status") == "selected"
            and bool(plans)
            and all(p.get("action_id") in supported for p in plans)
        )
        observation["destination"] = "execute_action" if deterministic else "e0"
        observation["profile"] = "E0"
        # Old delegation policy has no effect in the new runtime.
        observation.pop("delegation_policy", None)
        observation["policy"] = {"profile": "E0"}
        if deterministic:
            self.classifier_diagnostics.emit(
                "classifier_bypass", reason="deterministic_action",
                actions=[plan.get("action_id") for plan in plans],
            )
        record_route_decision(observation)
        return {
            "route_decision": observation,
            "route_plan": plans if deterministic else [],
        }

    async def _runtime_context(self, thread_id: str) -> AgentRuntimeContext:
        metadata = await self.sessions.metadata(thread_id)
        identity = session_identity(thread_id, metadata)
        return AgentRuntimeContext(
            tenant_id=identity.tenant_id,
            user_id=identity.user_id,
            session_id=identity.session_id,
            thread_id=thread_id,
        )

    async def _route_llm_node(self, state: dict) -> dict:
        started = time.perf_counter()
        diagnostics = self.classifier_diagnostics
        broker = self.context_broker
        context = ConversationContext.from_dict(state["context"])
        limit = broker.classifier_history_messages
        history = (
            context.understanding_history[-limit:]
            if limit
            else context.understanding_history
        )
        input_content = {"user_request": state["user_text"]}
        if diagnostics.settings.history:
            input_content["interpretation_history"] = history
        diagnostics.emit(
            "classifier_start", classifier_enabled=broker.classifier_enabled,
            cache_enabled=broker.semantic_cache.enabled,
            language=state.get("detected_language", "xx"),
            history_entries=len(history), content=input_content,
        )
        with progress_operation("resolving_target", node="resolve_references") as measured:
            bindings = await self.topology2.find_host_references(state["user_text"])
            measured["entities"] = len({name for reference in bindings["references"]
                                         if reference["status"] == "unique"
                                         for name in reference["canonical_names"]})
        unique = [ref for ref in bindings["references"] if ref["status"] == "unique"]
        entities = list(
            dict.fromkeys(name for ref in unique for name in ref["canonical_names"])
        )
        mentions = [ref["text"] for ref in unique]
        context_entities = history[-1].get("seed_entities", []) if history else []
        probe, understanding = None, None
        cache_started = time.perf_counter()
        if self.understanding_cache and broker.semantic_cache.enabled:
            try:
                with progress_operation("routing", node="semantic_cache") as measured:
                    probe = await self.understanding_cache.lookup(
                        state["user_text"],
                        language=state.get("detected_language", "xx"),
                        route_hint={"destination": "e0"},
                        entities=entities,
                        entity_mentions=mentions,
                        conversation_context=history,
                        context_entities=context_entities,
                    )
                    if probe and probe.hit:
                        understanding = probe.hit.understanding
                    measured["cached"] = understanding is not None
                diagnostics.emit(
                    "classifier_cache", status="hit" if understanding else "miss" if probe else "skipped",
                    cache_entry_id=probe.hit.cache_id if probe and probe.hit else "",
                    similarity=probe.hit.similarity if probe and probe.hit else None,
                    similarity_threshold=broker.semantic_cache.similarity_threshold,
                    contextual=getattr(probe, "contextual", False),
                    context_digest=getattr(probe, "context_digest", ""),
                    elapsed_ms=round((time.perf_counter() - cache_started) * 1000, 3),
                )
            except Exception as exc:
                diagnostics.emit("classifier_cache", status="error", error=True,
                                 error_type=type(exc).__name__,
                                 elapsed_ms=round((time.perf_counter() - cache_started) * 1000, 3))
                logger.exception("E0 semantic routing cache lookup failed")
        else:
            diagnostics.emit("classifier_cache", status="disabled" if not broker.semantic_cache.enabled else "unavailable")
        source = "semantic_cache" if understanding else "disabled"
        selected = None
        if understanding is None and broker.classifier_enabled:
            source = "llm"
            candidates = self.models.resolve_chat_candidates(
                [ModelCandidate(model=name) for name in broker.classifier_models],
                append_defaults=not broker.classifier_models,
            )
            options = {
                "temperature": broker.classifier_temperature,
                "max_tokens": broker.classifier_max_output_tokens,
            }
            agent = self._agent(
                candidates,
                base_options=options,
                thread_id=state["thread_id"],
                system_prompt=self.routing_system_prompt,
                tools=[],
            )
            # Prepare the compact append-only interpretation history with the same budget/rollover mechanism.
            routing_messages = []
            for item in history:
                routing_messages.extend(
                    [
                        HumanMessage(
                            content=str(
                                item.get("user_request", item.get("user_text", ""))
                            )
                        ),
                        AIMessage(
                            content=json.dumps(
                                item.get("understanding")
                                or {
                                    key: item[key]
                                    for key in (
                                        "request_type",
                                        "objective",
                                        "seed_entities",
                                    )
                                    if key in item
                                },
                                ensure_ascii=False,
                            )
                        ),
                    ]
                )
            budget = calculate_input_budget(
                self.conversation_segments,
                system_prompt=self.routing_system_prompt,
                tools=[],
                model_context_length=min(
                    self._candidate_context(c) for c in candidates
                ),
                max_output_tokens=broker.classifier_max_output_tokens,
            )
            # Older interpretation entries can be omitted from this bounded classifier view;
            # the exact canonical dialogue remains persisted and is paged by the segment manager.
            from nerdush.context_budget import messages_tokens

            while (
                routing_messages
                and messages_tokens(
                    routing_messages,
                    chars_per_token=self.conversation_segments.chars_per_token,
                    per_message_overhead_tokens=self.conversation_segments.per_message_overhead_tokens,
                )
                > budget.effective_input_budget // 2
            ):
                del routing_messages[:2]
            call_started = time.perf_counter()
            diagnostics.emit("classifier_call", candidates=[candidate.label for candidate in candidates],
                             history_entries=len(routing_messages) // 2,
                             max_output_tokens=broker.classifier_max_output_tokens)
            response_text = ""
            try:
                result = await agent.ainvoke(
                    {
                        "messages": [
                            *routing_messages,
                            HumanMessage(content=state["user_text"]),
                        ]
                    },
                    context=await self._runtime_context(state["thread_id"]),
                )
                selected = selected_model_candidate(result["messages"])
                response_text = content_text(result["messages"][-1].content)
                understanding = RequestUnderstanding.model_validate_json(
                    response_text
                    .strip()
                    .removeprefix("```json")
                    .removesuffix("```")
                    .strip()
                )
                diagnostics.emit("classifier_response", status="success",
                                 model=selected[1] if selected else "",
                                 connection=selected[2] if selected else "",
                                 elapsed_ms=round((time.perf_counter() - call_started) * 1000, 3))
            except Exception as exc:
                diagnostics.emit("classifier_response", status="error", error=True,
                                 error_type=type(exc).__name__,
                                 model=selected[1] if selected else "",
                                 connection=selected[2] if selected else "",
                                 content={"response": response_text} if response_text else None,
                                 elapsed_ms=round((time.perf_counter() - call_started) * 1000, 3))
                # Route failure does not block the bounded E0 model/tool loop.
                logger.exception("E0 LLM routing unavailable")
                source = "fallback"
        if understanding is None:
            understanding = RequestUnderstanding(
                objective=state["user_text"],
                seed_entities=entities,
                explanation=(
                    "E0 classifier disabled"
                    if not broker.classifier_enabled
                    else "E0 classifier fallback"
                ),
            )
        if source == "llm" and self.understanding_cache:
            try:
                stored = await self.understanding_cache.store(probe, understanding)
                diagnostics.emit("classifier_cache_store", stored=bool(stored))
            except Exception as exc:
                diagnostics.emit("classifier_cache_store", stored=False, error=True,
                                 error_type=type(exc).__name__)
                logger.exception("E0 semantic routing cache store failed")
        record = understanding.model_dump()
        if self.settings.persona.enabled:
            # Unknown classifier IDs are harmless guidance failures, not rejected replies.
            if record["role"] not in self.settings.persona.roles:
                record["role"] = "auto"
                record["role_explicit"] = False
            if record["style"] not in self.settings.persona.styles:
                record["style"] = "auto"
                record["style_explicit"] = False
        diagnostics.emit(
            "classifier_result", source=source, request_type=record["request_type"],
            role=record["role"], style=record["style"], confidence=record["confidence"],
            role_explicit=record["role_explicit"], style_explicit=record["style_explicit"],
            recommended_level=record["conversation_level"],
            entity_count=len(record["seed_entities"]), information_count=len(record["information_needed"]),
            cache_entry_id=probe.hit.cache_id if probe and probe.hit else "",
            cache_similarity=probe.hit.similarity if probe and probe.hit else None,
            model=selected[1] if selected else "", connection=selected[2] if selected else "",
            elapsed_ms=round((time.perf_counter() - started) * 1000, 3), content=record,
        )
        context.understanding_history.append(
            {
                "user_request": state["user_text"],
                "language": state.get("detected_language", "xx"),
                "request_type": understanding.request_type,
                "objective": understanding.objective,
                "seed_entities": list(understanding.seed_entities),
                "information_needed": [
                    {"kind": item.information_kind, "target": item.target}
                    for item in understanding.information_needed
                ],
                "understanding": record,
            }
        )
        from nerdush.observability import (
            record_understanding_provenance,
            record_understanding_usage,
        )

        record_understanding_usage(source)
        record_understanding_provenance(
            source=source,
            cache_entry_id=probe.hit.cache_id if probe and probe.hit else "",
            cache_similarity=probe.hit.similarity if probe and probe.hit else None,
        )
        with progress_operation("routing", node="intent_result", level=understanding.conversation_level,
                                reason=source, entities=len(entities)):
            pass
        return {"request_understanding": record, "context": context.as_dict()}

    def _candidate_context(self, candidate) -> int:
        profile = self.models.model(candidate.model_name)
        return (
            profile.context_length
            or profile.options.get("num_ctx")
            or self.conversation_segments.context_length
        )

    def _execution_policy(self, state: dict) -> tuple:
        """Select the main executor; disabled level routing always stays at E0.

        This is one primary-to-reserve pipeline, not a consultation or delegation
        call. The stable level prompt is shared by every candidate in that pipeline.
        """
        defaults = self.models.defaults
        level = "E0"
        if defaults.level_routing_enabled:
            requested = state.get("request_understanding", {}).get("conversation_level")
            if requested in defaults.execution_levels:
                level = requested
        policy = defaults.execution_levels.get(level)
        candidates = self.models.resolve_chat_candidates(
            policy.models if policy else [], append_defaults=policy is None,
        )
        prompt = policy.system_prompt if policy else self.system_prompt
        if self.settings.persona.enabled:
            persona = self.settings.persona.resolve(state.get("request_understanding", {}),
                                                    state.get("persona_preferences", {}))
            prompt = self.settings.persona.execution_prompt(prompt, persona)
        elif self.settings.persona.answer_prompt:
            prompt += "\n\n" + self.settings.persona.answer_prompt
        return level, candidates, prompt

    def _response_tools(self, state: dict) -> list:
        """Budget and trace the initial schemas; the primary model can correct routing."""
        from .tool_selection import domain, initial_domains, request_tools
        selected = initial_domains(state.get("request_understanding", {}))
        return [request_tools, *[tool for tool in self.tools if domain(tool.name) in selected]]

    async def _prepare_prompt_node(self, state: dict) -> dict:
        level, candidates, system_prompt = self._execution_policy(state)
        decision = dict(state.get("route_decision", {}))
        decision["profile"] = level
        decision["policy"] = {**decision.get("policy", {}), "profile": level}
        record_route_decision(decision)
        logger.info("MAIN_EXECUTION_POLICY level=%s candidates=%s", level,
                    [candidate.label for candidate in candidates])
        if self.settings.persona.enabled:
            persona = self.settings.persona.resolve(state.get("request_understanding", {}),
                                                    state.get("persona_preferences", {}))
            logger.info("PERSONA_SELECTED role=%s role_source=%s style=%s style_source=%s", persona["role"],
                        persona["role_source"], persona["style"], persona["style_source"])
            with progress_operation("routing", node="persona", **persona):
                pass
        self.classifier_diagnostics.emit(
            "classifier_applied", actual_level=level,
            recommended_level=state.get("request_understanding", {}).get("conversation_level", "E0"),
            level_routing_enabled=self.models.defaults.level_routing_enabled,
            persona=(self.settings.persona.resolve(state.get("request_understanding", {}),
                                                  state.get("persona_preferences", {}))
                     if self.settings.persona.enabled else {}),
            tools=[tool.name for tool in self._response_tools(state)],
        )
        options = dict(self.models.defaults.options)
        if self.models.defaults.temperature is not None:
            options["temperature"] = self.models.defaults.temperature
        if self.settings.max_model_output_tokens:
            options["max_tokens"] = self.settings.max_model_output_tokens
        dynamic = "\n\n".join(
            filter(
                None,
                [
                    self._response_language_block(state),
                    "CURRENT EXECUTION LEVEL: " + level,
                    ("CURRENT PERSONA SETTINGS\n" + json.dumps(self.settings.persona.resolve(
                        state.get("request_understanding", {}), state.get("persona_preferences", {})))
                     if self.settings.persona.enabled else ""),
                    f"{level} REQUEST INTENT (not evidence)\n"
                    + json.dumps(
                        state.get("request_understanding", {}), ensure_ascii=False
                    ),
                    ConversationContext.from_dict(state["context"]).prompt_context(),
                    (
                        "PREVIOUS EXECUTION PROVENANCE (runtime metadata; never current infrastructure evidence)\n"
                        + json.dumps(
                            state["context"].get("last_execution_manifest", {}),
                            ensure_ascii=False,
                        )
                        if state.get("route_decision", {}).get("request_kind")
                        == "execution_provenance"
                        else ""
                    ),
                ],
            )
        )
        budget = calculate_input_budget(
            self.conversation_segments,
            system_prompt=system_prompt,
            tools=self._response_tools(state),
            model_context_length=min(self._candidate_context(c) for c in candidates),
            max_output_tokens=options.get("max_tokens"),
        )
        messages = [
            *state.get("messages", []),
            HumanMessage(content=state["user_text"]),
        ]
        catalog, retrieval, rolled = "", "", False
        if self.segment_manager:
            with progress_operation("loading_context", node="segment_context") as measured:
                prepared = await self.segment_manager.prepare(
                    state["thread_id"],
                    state["user_text"],
                    current_messages=state.get("messages", []),
                    dynamic_context=dynamic,
                    budget=budget,
                )
                messages, catalog, retrieval, rolled = (
                    prepared.messages,
                    prepared.catalog_context,
                    prepared.retrieval_context,
                    prepared.rolled_over,
                )
                measured["messages"] = len(messages)
        prepared_messages = [
            *([SystemMessage(content=catalog)] if catalog else []),
            *messages,
            *([SystemMessage(content=retrieval)] if retrieval else []),
            SystemMessage(content=dynamic),
        ]
        return {
            "prepared_messages": prepared_messages,
            "route_decision": decision,
            "segment_rolled_over": rolled,
            "response_plan": {"base_options": options, "execution_level": level},
        }

    async def _respond_node(self, state: dict) -> dict:
        level, candidates, system_prompt = self._execution_policy(state)
        agent = self._agent(
            candidates,
            base_options=state["response_plan"]["base_options"],
            thread_id=state["thread_id"],
            system_prompt=system_prompt,
        )
        messages = state["prepared_messages"]
        from nerdush.observability import record_prefix

        record_prefix(
            prefix_hash=hashlib.sha256(
                (system_prompt + self.schema_hash).encode()
            ).hexdigest(),
            message_count=len(messages) + 1,
        )
        draft, selected, rendered = None, None, ""
        from .output_sanitization import sanitize_model_output

        for repair in range(self.settings.e0.max_draft_repairs + 1):
            result = await agent.ainvoke(
                {"messages": messages, "tool_domains": initial_domains(state.get("request_understanding", {}))},
                config={"recursion_limit": self.settings.max_tool_iterations * 2 + 2},
                context=await self._runtime_context(state["thread_id"]),
            )
            selected = selected_model_candidate(result["messages"])
            text = sanitize_model_output(content_text(result["messages"][-1].content))
            try:
                with progress_operation("answer_check", attempt=repair + 1):
                    try:
                        draft = parse_draft(text)
                    except ValueError:
                        if not text.strip() or text.lstrip().startswith("{"):
                            raise
                        draft = AnswerDraft(content=AnswerContent(paragraphs=[text]))
                    if not draft.presentation.result_refs:
                        references = []
                        from langchain_core.messages import ToolMessage
                        for message in result["messages"]:
                            if not isinstance(message, ToolMessage) or message.name not in {"query_topology", "query_livestatus", "query_monitoring_problems"}:
                                continue
                            try:
                                payload = json.loads(message.content)
                            except (ValueError, TypeError):
                                continue
                            if isinstance(payload, dict) and payload.get("result_ref"):
                                references.append(payload["result_ref"])
                        draft.presentation.result_refs = list(dict.fromkeys(references))
                    if (
                        not any(p.strip() for p in draft.content.paragraphs)
                        and not draft.content.caveats
                        and not draft.content.blocks
                        and not draft.presentation.result_refs
                    ):
                        raise ValueError("empty_answer_draft")
                    # Validate every reference and projected column before accepting a declaration.
                    rendered = render_answer(draft, self.query_service, scope=graph_scope(),
                                  settings=self.settings.e0.presentation,
                                  language=state.get("detected_language", "en"))
                break
            except (ValueError, TypeError) as exc:
                logger.warning(
                    "E0_OUTPUT_REPAIR request_id=%s attempt=%s error_type=%s",
                    current_request_id(),
                    repair + 1,
                    type(exc).__name__,
                )
                if repair == self.settings.e0.max_draft_repairs:
                    logger.warning(
                        "E0 output contract failed error=%s", type(exc).__name__
                    )
                    draft = AnswerDraft(
                        content=AnswerContent(
                            caveats=[
                                {
                                    "ru": "Не удалось сформировать ответ. Попробуйте уточнить запрос.",
                                    "he": "לא ניתן היה ליצור תשובה. נסו לחדד את הבקשה.",
                                }.get(
                                    state.get("detected_language"),
                                    "Could not construct the answer. Please refine the request.",
                                )
                            ]
                        )
                    )
                else:
                    with progress_operation("retry_wait", reason="answer_structure", attempt=repair + 2,
                                            delay_seconds=0):
                        pass
                    messages = [
                        *result["messages"],
                        HumanMessage(
                            content="Return valid AnswerDraft JSON only. Preserve tool evidence and use only valid returned result_refs and column keys. No markup."
                        ),
                    ]
        return {
            "draft": draft.model_dump(),
            "rendered_answer": rendered,
            "response_plan": {
                "selected_model": list(selected) if selected else [],
                "execution_level": level,
            },
        }

    async def _execute_action_node(self, state: dict) -> dict:
        async def query(request: dict) -> dict:
            with tool_call_origin("action"):
                payload = await self.tools[0].ainvoke({"request": request})
            return json.loads(payload)

        async def problems(**arguments):
            """Use the filtered source tool for compiled monitoring problem routes."""
            with tool_call_origin("action"):
                payload = await self._tools_by_name["query_monitoring_problems"].ainvoke(arguments)
            return json.loads(payload)

        async def live(query: str):
            """Execute deterministic live actions through the same bounded source tool."""
            with tool_call_origin("action"):
                payload = await self._tools_by_name["query_livestatus"].ainvoke({"query": query})
            return json.loads(payload)

        draft = await Topology2Actions(self.topology2, query,
            problems=problems if "query_monitoring_problems" in self._tools_by_name else None,
            live=live if "query_livestatus" in self._tools_by_name else None).execute(
            state["route_plan"], language=state.get("detected_language", "en")
        )
        return {"draft": draft.model_dump(), "response_plan": {"selected_model": []}}

    async def _present_answer_node(self, state: dict) -> dict:
        draft = AnswerDraft.model_validate(state["draft"])
        answer = state.get("rendered_answer") or render_answer(draft, self.query_service, scope=graph_scope(),
                               settings=self.settings.e0.presentation,
                               language=state.get("detected_language", "en"))
        selected = state.get("response_plan", {}).get("selected_model", [])
        metadata = {
            "model": selected[1] if selected else "deterministic",
            "connection": selected[2] if selected else "",
            "profile": state.get("response_plan", {}).get("execution_level", "E0"),
        }
        record_final_response(
            response_chars=len(answer), purpose=draft.presentation.purpose,
            include_rows=draft.presentation.include_rows, **metadata,
        )
        return {
            "answer": answer,
            "messages": self._checkpoint_turn_update(
                state,
                answer,
                metadata=metadata,
                prepared_messages=state.get("prepared_messages"),
            ),
        }

    async def clear_thread(self, thread_id: str) -> None:
        await self.sessions.clear(thread_id)
        if self.checkpointer is not None:
            await self.checkpointer.adelete_thread(thread_id)
