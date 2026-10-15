"""Request nodes for the E0 conversation and infrastructure tool cycle."""

from __future__ import annotations

import hashlib
import json
import logging

from langchain.agents.structured_output import StructuredOutputError
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
)
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from nerdush.context_budget import calculate_input_budget
from nerdush.memory.segment_manager import session_identity
from nerdush.observability import (
    current_request_id,
    record_final_response,
    record_route_decision,
)
from nerdush.presentation.answer import render_answer
from nerdush.infrastructure_query.requirements import infer_requirements, previous_requirements
from nerdush.prompts import prompt_component
from nerdush.observability.llm_logging import prompt_component_context

from .answer_contract import failed_execution_notices, selection_catalog, validate_answer
from .budget_middleware import ModelInputBudgetExceeded
from .context import ConversationContext
from .model_pipeline import AnswerStructureError, selected_model_candidate
from .progress import progress_operation
from .runtime_context import AgentRuntimeContext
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
        if isinstance(m, HumanMessage) and not m.additional_kwargs.get("derived_context")
        or (
            isinstance(m, AIMessage)
            and content_text(m.content).strip()
            and not m.tool_calls
        )
    ]


class E0Nodes:
    """A unified data service, a model/tool cycle, and deterministic presentation."""

    async def initialize(self) -> None:
        if self.checkpointer is not None:
            await self.checkpointer.asetup()
        if self.nlp_router is not None:
            await self.nlp_router.initialize()

    async def _load_context(self, state: dict) -> dict:
        current = list(state.get("messages", []))
        history = await (
            self.segment_manager.working_messages(state["thread_id"])
            if self.segment_manager
            else self.sessions.load(state["thread_id"])
        )
        if not self.segment_manager and current:
            history = current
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
        if current != canonical_transcript(history):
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
        supported = set(self.settings.action_catalog.document["actions"])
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
            allow_cross_session_memory=self.conversation_segments.continuity.allow_previous_sessions,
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
        return [*self.model_tools, self.settings.interface_standard.answer_transport_model]

    def _execution_prompt_components(self, state: dict) -> list[dict]:
        """Mirror prompt assembly using loaded bytes and selected persona only."""
        defaults = self.models.defaults
        policy = defaults.execution_levels.get("E0")
        base = policy.system_prompt if policy else self.system_prompt
        parts = list(getattr(policy or defaults, "prompt_components", []))
        if not parts:
            parts = [prompt_component("execution.E0.system_prompt", base)]
        persona = self.settings.persona
        if persona.enabled:
            parts.extend(
                persona.execution_components(
                    persona.resolve(state.get("persona_preferences", {}))
                )
            )
        elif persona.answer_prompt:
            parts.extend(
                persona.answer_components
                or [prompt_component("persona.answer", persona.answer_prompt)]
            )
        return [{**part, "section": "system"} for part in parts]

    async def _prepare_prompt_node(self, state: dict) -> dict:
        requirements = infer_requirements(state["user_text"], self.topology2,
                                          previous_requirements(self.query_service, graph_scope()))
        self.query_service.request_requirements[graph_scope()] = requirements
        level, candidates, system_prompt = self._execution_policy(state)
        decision = dict(state.get("route_decision", {}))
        decision["profile"] = level
        decision["policy"] = {**decision.get("policy", {}), "profile": level}
        record_route_decision(decision)
        logger.info(
            "MAIN_EXECUTION_POLICY level=%s candidates=%s",
            level,
            [candidate.label for candidate in candidates],
        )
        if self.settings.persona.enabled:
            persona = self.settings.persona.resolve(state.get("persona_preferences", {}))
            logger.info(
                "PERSONA_SELECTED role=%s role_source=%s style=%s style_source=%s",
                persona["role"],
                persona["role_source"],
                persona["style"],
                persona["style_source"],
            )
            with progress_operation("routing", node="persona", **persona):
                pass
        options = dict(self.models.defaults.options)
        if self.models.defaults.temperature is not None:
            options["temperature"] = self.models.defaults.temperature
        if self.settings.max_model_output_tokens:
            options["max_tokens"] = self.settings.max_model_output_tokens
        dynamic_parts = [
            ("request_contract", self.settings.e0_declaration.runtime_messages["request_contract"].format(
                data=json.dumps(requirements, ensure_ascii=False))),
            ("response_language", self._response_language_block(state)),
            (
                "execution_level",
                self.settings.e0_declaration.runtime_messages["execution_level"].format(
                    level=level
                ),
            ),
            (
                "persona_settings",
                self.settings.e0_declaration.runtime_messages["persona_settings"].format(
                    data=json.dumps(
                        self.settings.persona.resolve(state.get("persona_preferences", {}))
                    )
                )
                if self.settings.persona.enabled
                else "",
            ),
            (
                "conversation_context",
                self.settings.e0_declaration.runtime_messages[
                    "conversation_context"
                ].format(
                    data=json.dumps(
                        ConversationContext.from_dict(state["context"]).prompt_values(),
                        ensure_ascii=False,
                    )
                ),
            ),
            (
                "previous_selection",
                self.settings.e0_declaration.runtime_messages["previous_selection"].format(
                    data=json.dumps(
                        self.query_service.previous_context(graph_scope()),
                        ensure_ascii=False,
                    )
                )
                if self.query_service.inherited_results.get(graph_scope())
                else "",
            ),
            (
                "previous_execution_provenance",
                self.settings.e0_declaration.runtime_messages[
                    "previous_execution_provenance"
                ].format(
                    data=json.dumps(
                        state["context"].get("last_execution_manifest", {}),
                        ensure_ascii=False,
                    )
                )
                if state.get("route_decision", {}).get("request_kind")
                == "execution_provenance"
                else "",
            ),
        ]
        dynamic = "\n\n".join(text for _, text in dynamic_parts if text)
        components = [
            prompt_component(f"runtime_messages.{name}", text, kind="runtime_context")
            for name, text in dynamic_parts
            if text
        ]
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
        from nerdush.memory.sessions import SessionRepository
        if messages and isinstance(messages[-1], HumanMessage):
            messages[-1] = messages[-1].model_copy(update={
                "id": SessionRepository.message_ids(state["thread_id"], state["request_id"])[0]})
        prepared_messages = [
            *([HumanMessage(content=catalog, additional_kwargs={
                "derived_context": True, "nerdush_context": "continuity_capsule"})] if catalog else []),
            *messages,
            *([HumanMessage(content=retrieval, additional_kwargs={
                "derived_context": True, "nerdush_context": "archive_retrieval"})] if retrieval else []),
            SystemMessage(content=dynamic),
        ]
        components.extend(
            prompt_component(name, text, kind="memory_context")
            for name, text in (
                ("segment_catalog", catalog),
                ("segment_retrieval", retrieval),
            )
            if text
        )
        return {
            "prepared_messages": prepared_messages,
            "route_decision": decision,
            "segment_rolled_over": rolled,
            "response_plan": {
                "base_options": options,
                "execution_level": level,
                "prompt_components": components,
            },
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
        standard = self.settings.e0_declaration.standard
        draft, selected, completion_status = None, None, "failed"

        for repair in range(self.settings.e0.max_draft_repairs + 1):
            components = self._execution_prompt_components(state) + state["response_plan"].get("prompt_components", [])
            try:
                with prompt_component_context(components):
                    result = await agent.ainvoke(
                        {"messages": messages},
                        config={"recursion_limit": self.settings.max_tool_iterations * 2 + 2},
                        context=await self._runtime_context(state["thread_id"]),
                    )
                messages = result["messages"]
                selected = selected_model_candidate(messages)
                with progress_operation("answer_check", attempt=repair + 1):
                    if result.get("structured_response") is None:
                        raise ValueError("structured_answer_required")
                    draft = standard.decode_answer_transport(result["structured_response"])
                    if not draft.presentation.result_refs:
                        draft.content.caveats.extend(failed_execution_notices(
                            self.settings.e0.presentation.message_formats, state.get("detected_language", "en")))
                    if (
                        not any(p.strip() for p in draft.content.paragraphs)
                        and not draft.content.caveats
                        and not draft.content.blocks
                        and not draft.content.facts
                        and not draft.presentation.result_refs
                    ):
                        raise ValueError("empty_answer_draft")
                    draft = await self.infrastructure_service.finalize_answer(draft, scope=graph_scope())
                    errors = validate_answer(draft, self.query_service, scope=graph_scope(),
                                             user_text=state["user_text"],
                                             formats=self.settings.e0.presentation.message_formats,
                                             presentation_settings=self.settings.e0.presentation)
                    if errors:
                        raise ValueError(";".join(errors))
                completion_status = "repaired" if repair else "valid"
                break
            except ModelInputBudgetExceeded:
                # Finish from exact retained selections, never from a lossy
                # preview or unvalidated intermediate. All ordinary contracts
                # still apply, including requested target and measurement.
                candidate = self._retained_answer(state)
                if candidate is None:
                    raise
                draft, completion_status = candidate, "repaired"
                break
            except (ValueError, TypeError, StructuredOutputError) as exc:
                if isinstance(exc, AnswerStructureError):
                    messages = exc.messages
                    selected = selected_model_candidate(messages)
                elif isinstance(exc, StructuredOutputError):
                    # Remove rejected final tool calls rather than leaving an
                    # unmatched tool-call ID in the provider transcript.
                    raw = getattr(exc, "ai_message", None)
                    if raw is not None and content_text(raw.content).strip():
                        messages = [*messages, AIMessage(content=raw.content)]
                error = str(exc) if not isinstance(exc, StructuredOutputError) else "invalid_structured_answer"
                logger.warning(
                    "E0_OUTPUT_REPAIR request_id=%s attempt=%s error_type=%s errors=%s",
                    current_request_id(), repair + 1, type(exc).__name__, error,
                )
                if repair == self.settings.e0.max_draft_repairs:
                    retained = self._retained_answer(state)
                    if retained is not None:
                        draft, completion_status = retained, "repaired"
                        break
                    draft = standard.normalize_answer({"content": {"caveats": [
                        self.settings.e0.presentation.message_formats.label(
                            "observations.answer_unavailable", state.get("detected_language", "en")
                        )]}, "diagnostics": [{"code": "answer_contract_failed", "path": "", "value": error}]})
                else:
                    with progress_operation("retry_wait", reason="answer_structure", attempt=repair + 2,
                                            delay_seconds=0):
                        pass
                    messages = [
                        # Replace the previous derived repair context. Keep
                        # user text and tool exchanges intact; only one current
                        # catalog/error block belongs in this request's loop.
                        *(message for message in messages if message.additional_kwargs.get(
                            "nerdush_context") != "answer_repair"),
                        HumanMessage(content=self.settings.e0_declaration.runtime_messages["answer_repair"].format(
                            errors=error, results=json.dumps(selection_catalog(self.query_service, graph_scope()), ensure_ascii=False)),
                            additional_kwargs={"derived_context": True, "nerdush_context": "answer_repair"}),
                    ]
        return {
            "draft": draft.model_dump(),
            "response_plan": {
                "selected_model": list(selected) if selected else [],
                "execution_level": level,
                "completion_status": completion_status,
                "answer_repairs": repair,
            },
        }

    def _retained_answer(self, state):
        """Reuse complete results and the current answer contract without a model."""
        from nerdush.presentation.intent import request_matches
        policy = self.settings.e0.presentation.message_formats.table_rendering
        requirements = self.query_service.request_requirements.get(graph_scope(), {})
        if not (request_matches(state["user_text"], [*policy.require_rows_patterns, *policy.preserve_columns_patterns])
                or requirements.get("metrics") or requirements.get("requested_fields")):
            return None
        catalog = selection_catalog(self.query_service, graph_scope())
        references = [item["result_ref"] for item in catalog if item.get("rows", 0) >= 0
                      and item.get("execution_status") != "failed"]
        for reference in reversed(references):
            result = self.query_service.result(reference, scope=graph_scope())
            if result.get("catalog") or not result.get("source_backed", True):
                continue
            candidate = self.settings.e0_declaration.standard.normalize_answer({
                "content": {}, "presentation": {"kind": "table", "result_refs": [reference]}})
            if not validate_answer(candidate, self.query_service, scope=graph_scope(),
                                   user_text=state["user_text"], formats=self.settings.e0.presentation.message_formats,
                                   presentation_settings=self.settings.e0.presentation):
                return candidate
        return None

    async def _execute_action_node(self, state: dict) -> dict:
        """Execute compiled routes through the model's shared query service."""
        from nerdush.infrastructure_query.actions import InfrastructureActions
        from nerdush.tool_runtime import tool_call_origin

        with tool_call_origin("action"):
            draft = await InfrastructureActions(
                self.infrastructure_service, self.settings.action_catalog
            ).execute(state["route_plan"], language=state.get("detected_language", "en"), scope=graph_scope())
        return {"draft": draft.model_dump(), "response_plan": {"selected_model": []}}

    def _apply_presentation_policy(self, draft, state: dict) -> None:
        """Use the original request and YAML preferences for model and NLP answers."""
        from nerdush.presentation.intent import authorize_delivery, request_matches

        formats = self.settings.e0.presentation.message_formats
        draft.presentation.delivery = authorize_delivery(
            state["user_text"], formats, self.settings.e0.presentation.delivery_policy)
        explicit_table = request_matches(state["user_text"], formats.table_rendering.preserve_columns_patterns)
        rows_requested = explicit_table or request_matches(state["user_text"], formats.table_rendering.require_rows_patterns)
        draft.presentation.preserve_columns |= explicit_table
        explicit_details = request_matches(state["user_text"], formats.table_rendering.detail_request_patterns)
        if draft.presentation.purpose == "details" and not explicit_details:
            draft.presentation.purpose = "overview"
        elif explicit_details:
            draft.presentation.purpose = "details"
        if rows_requested and draft.presentation.result_refs:
            draft.presentation.kind = "table"
            draft.presentation.include_rows = True

    async def _present_answer_node(self, state: dict) -> dict:
        draft = self.settings.e0_declaration.standard.normalize_answer(state["draft"])
        # Compatible legacy views execute through the same infrastructure
        # service as every other data operation. The renderer
        # receives a reader of retained projections and cannot contact sources.
        draft = await self.infrastructure_service.finalize_answer(draft, scope=graph_scope())
        self._apply_presentation_policy(draft, state)
        answer = render_answer(draft, self.query_service, scope=graph_scope(),
                               settings=self.settings.e0.presentation,
                               language=state.get("detected_language", "en"),
                               declaration=self.settings.e0_declaration)
        selected = state.get("response_plan", {}).get("selected_model", [])
        metadata = {
            "model": selected[1] if selected else "deterministic",
            "connection": selected[2] if selected else "",
            "profile": state.get("response_plan", {}).get("execution_level", "E0"),
        }
        record_final_response(
            response_chars=len(answer), purpose=draft.presentation.purpose,
            include_rows=draft.presentation.include_rows, **metadata,
            completion_status=state.get("response_plan", {}).get("completion_status", "deterministic"),
            answer_repairs=state.get("response_plan", {}).get("answer_repairs", 0),
            selected_result_refs=list(answer.result_refs), table_count=len(answer.tables),
            rendered_rows=sum(table.rows for table in answer.tables),
        )
        self.request_timings.record_answer(
            state["request_id"], completion_status=state.get("response_plan", {}).get("completion_status", "deterministic"),
            answer_repairs=state.get("response_plan", {}).get("answer_repairs", 0),
            rendered_rows=sum(table.rows for table in answer.tables))
        return {
            "answer": answer,
            "draft": draft.model_dump(),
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
