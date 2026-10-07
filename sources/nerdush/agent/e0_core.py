"""The request nodes for the topology2 E0 conversation graph."""

from __future__ import annotations

import hashlib
import json
import logging

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from nerdush.context_budget import calculate_input_budget
from nerdush.memory.segment_manager import session_identity
from nerdush.observability import (
    current_request_id,
    record_final_response,
    record_route_decision,
)
from nerdush.tool_runtime import tool_call_origin

from .context import ConversationContext
from .model_pipeline import selected_model_candidate
from .presentation import (
    AnswerContent,
    AnswerDraft,
    parse_draft,
    render_answer,
)
from .progress import progress_operation
from .runtime_context import AgentRuntimeContext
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


    def _candidate_context(self, candidate) -> int:
        profile = self.models.model(candidate.model_name)
        return (
            profile.context_length
            or profile.options.get("num_ctx")
            or self.conversation_segments.context_length
        )

    def _execution_policy(self, state: dict) -> tuple:
        """Select the E0 primary-to-reserve executor without a routing model.

        This is one primary-to-reserve pipeline, not a consultation or delegation
        call. The stable level prompt is shared by every candidate in that pipeline.
        """
        defaults = self.models.defaults
        level = "E0"
        policy = defaults.execution_levels.get(level)
        candidates = self.models.resolve_chat_candidates(
            policy.models if policy else [], append_defaults=policy is None,
        )
        prompt = policy.system_prompt if policy else self.system_prompt
        if self.settings.persona.enabled:
            persona = self.settings.persona.resolve(state.get("persona_preferences", {}))
            prompt = self.settings.persona.execution_prompt(prompt, persona)
        elif self.settings.persona.answer_prompt:
            prompt += "\n\n" + self.settings.persona.answer_prompt
        return level, candidates, prompt

    def _response_tools(self, state: dict) -> list:
        """Budget the same available schemas the primary model receives."""
        return list(self.tools)

    async def _prepare_prompt_node(self, state: dict) -> dict:
        level, candidates, system_prompt = self._execution_policy(state)
        decision = dict(state.get("route_decision", {}))
        decision["profile"] = level
        decision["policy"] = {**decision.get("policy", {}), "profile": level}
        record_route_decision(decision)
        logger.info("MAIN_EXECUTION_POLICY level=%s candidates=%s", level,
                    [candidate.label for candidate in candidates])
        if self.settings.persona.enabled:
            persona = self.settings.persona.resolve(state.get("persona_preferences", {}))
            logger.info("PERSONA_SELECTED role=%s role_source=%s style=%s style_source=%s", persona["role"],
                        persona["role_source"], persona["style"], persona["style_source"])
            with progress_operation("routing", node="persona", **persona):
                pass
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
                        state.get("persona_preferences", {})))
                     if self.settings.persona.enabled else ""),
                    ConversationContext.from_dict(state["context"]).prompt_context(),
                    ("PREVIOUS FINAL SELECTION (historical observations, not a fresh check)\n" +
                     json.dumps(self.query_service.previous_context(graph_scope()), ensure_ascii=False)
                     if self.query_service.inherited_results.get(graph_scope()) else ""),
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
                {"messages": messages},
                config={"recursion_limit": self.settings.max_tool_iterations * 2 + 2},
                context=await self._runtime_context(state["thread_id"]),
            )
            selected = selected_model_candidate(result["messages"])
            terminal = next((message for message in reversed(result["messages"])
                             if isinstance(message, ToolMessage) and message.name == "finish_answer"
                             and message.status != "error"), None)
            last = terminal or result["messages"][-1]
            # Tool failures are execution metadata, never ordinary model prose.
            text = "" if isinstance(last, ToolMessage) and last.status == "error" else sanitize_model_output(content_text(last.content))
            try:
                with progress_operation("answer_check", attempt=repair + 1):
                    try:
                        draft = parse_draft(text)
                    except ValueError:
                        if not text.strip() or text.lstrip().startswith("{"):
                            raise
                        draft = AnswerDraft(content=AnswerContent(paragraphs=[text]))
                    # Only explicitly selected results belong in the answer.
                    # Tool calls can include broad intermediate evidence; adding
                    # every result here duplicated complete model answers and
                    # produced unrelated, unbounded Telegram output.
                    if (
                        not any(p.strip() for p in draft.content.paragraphs)
                        and not draft.content.caveats
                        and not draft.content.blocks
                        and not draft.content.facts
                        and not draft.presentation.result_refs
                    ):
                        raise ValueError("empty_answer_draft")
                    if draft.presentation.query or (draft.presentation.purpose == "comparison"
                                                     and len(draft.presentation.result_refs) > 1):
                        try:
                            previous_refs = list(draft.presentation.result_refs)
                            queried = bool(draft.presentation.query)
                            reference = await self.query_service.final_view(
                                draft.presentation.result_refs, scope=graph_scope(),
                                query=draft.presentation.query,
                                merge=draft.presentation.purpose == "comparison",
                                protected_refs=tuple(fact.result_ref for fact in draft.content.facts
                                    if not (queried and len(previous_refs) == 1
                                            and fact.result_ref == previous_refs[0])))
                            if reference:
                                if queried and len(previous_refs) == 1:
                                    for fact in draft.content.facts:
                                        if fact.result_ref == previous_refs[0]:
                                            fact.result_ref = reference
                                draft.presentation.result_refs = [reference]
                                draft.presentation.query = None
                        except ValueError:
                            draft.content.caveats.append(self.settings.e0.presentation.message_formats.label(
                                "observations.view_not_applied", state.get("detected_language", "en")))
                    self._apply_presentation_policy(draft, state)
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

    def _apply_presentation_policy(self, draft: AnswerDraft, state: dict) -> None:
        """Use the original request and YAML preferences for model and NLP answers."""
        from nerdush.presentation.intent import authorize_delivery, request_matches

        formats = self.settings.e0.presentation.message_formats
        draft.presentation.delivery = authorize_delivery(state["user_text"], formats)
        explicit_table = request_matches(state["user_text"], formats.table_rendering.preserve_columns_patterns)
        draft.presentation.preserve_columns |= explicit_table
        if explicit_table and draft.presentation.result_refs:
            draft.presentation.kind = "table"

    async def _present_answer_node(self, state: dict) -> dict:
        draft = AnswerDraft.model_validate(state["draft"])
        self._apply_presentation_policy(draft, state)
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
        """Remove session state and its bounded final selections together."""
        await self.selection_archive.clear(thread_id)
        await self.sessions.clear(thread_id)
        if self.checkpointer is not None:
            await self.checkpointer.adelete_thread(thread_id)
