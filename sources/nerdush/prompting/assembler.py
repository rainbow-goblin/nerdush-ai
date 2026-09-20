"""The single A/B/C/D/E/F assembler; storage and provider tokenization are injected."""

from nerdush.contracts.base import canonical_json, digest
from nerdush.contracts.prompting import CacheLineage, DynamicBlock, PromptAssembly
from nerdush.contracts.invariants import check_prompt


class PromptAssembler:
    def __init__(self, policy):
        self.policy = policy

    def assemble(self, request, candidate, *, stable_catalog, material, purpose,
                 response_schema, count_input, draft=None):
        plan, memory = request.plan, request.execution.context.memory
        if plan.model.mode != "plain":
            raise ValueError("answer_phase_requires_tool_free_profile")
        if candidate.output_tokens < plan.model.max_output_tokens:
            raise ValueError("candidate_output_budget_insufficient")
        suffix = [DynamicBlock(kind="memory", text=memory.dynamic_state.encoded)]
        if request.input.quoted_context:
            suffix.append(DynamicBlock(kind="request", text=canonical_json({
                "quoted_context": [q.model_dump(mode="json") for q in request.input.quoted_context]})))
        for kind in ("live_evidence", "knowledge", "memory", "style", "action"):
            items = [i.model_dump(mode="json") for i in material if i.kind == kind]
            if items:
                suffix.append(DynamicBlock(kind="live_evidence" if kind == "action" else kind,
                                           text=canonical_json({"items": items})))
        suffix.append(DynamicBlock(kind="plan", text=canonical_json({
            "engine": plan.engine, "consultation_level": plan.model.consultation_level,
            "output": plan.output.model_dump(mode="json"),
            "table_bindings": [b.model_dump(mode="json") for b in self.policy.table_outputs],
            "evidence": request.execution.context.live.model_dump(mode="json"),
            # Exact retrieved text is already in the material block. The plan
            # carries provenance/authority metadata without repeating all text.
            "knowledge": request.execution.context.knowledge.model_dump(mode="json",
                exclude={"items": {"__all__": {"excerpt"}}}),
            "execution_status": request.execution.status,
            "execution_problems": [p.model_dump(mode="json") for p in request.execution.problems],
            "step_statuses": [{"id": s.step_id, "status": s.status} for s in request.execution.steps]})))
        suffix.append(DynamicBlock(kind="request", text=canonical_json({
            "purpose": purpose, "response_schema": response_schema.unpack(),
            "draft": None if draft is None else draft.model_dump(mode="json"),
            "draft_digest": None if draft is None else draft.fingerprint(),
            "previous_draft": None if request.previous_draft is None else request.previous_draft.model_dump(mode="json"),
            "feedback": None if request.feedback is None else request.feedback.model_dump(mode="json")})))
        prompt = PromptAssembly(turn_id=request.input.turn_id,
            lineage=CacheLineage(scope=plan.scope, provider_id=candidate.provider_id, model_id=candidate.model_id,
                system_version=self.policy.system_version + ":" + digest(self.policy.system_text),
                tool_surface_version="answer-none-v1", segment_id=memory.segment_id,
                stable_snapshot_id=memory.stable_snapshot_id),
            system_text=self.policy.system_text, tools=(), stable_catalog_text=stable_catalog,
            history=memory.turns, current_user_text=request.input.user_text, dynamic_suffix=tuple(suffix),
            estimated_input_tokens=0, input_budget_tokens=candidate.input_tokens,
            output_budget_tokens=plan.model.max_output_tokens, context_window_tokens=candidate.context_tokens)
        count = count_input(prompt, response_schema)
        if type(count) is not int or count < 0:
            raise ValueError("provider_token_counter_invalid")
        prompt = prompt.model_copy(update={"estimated_input_tokens": count})
        check_prompt(request.input, memory, plan, prompt)
        return prompt
