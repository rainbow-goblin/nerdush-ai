"""Cross-phase lifecycle guards; no engine implementation or intent rewriting."""

from datetime import datetime

from nerdush.contracts.invariants import check_execution, check_intent, check_plan
from nerdush.contracts.lifecycle import ModelCallCounts, TurnState
from nerdush.contracts.memory_runtime import dynamics, parent_matches


class LifecycleViolation(ValueError):
    """A fixed diagnostic code, safe to expose without exception payloads."""


def bound_state(state: TurnState, catalog, planning_policy, lifecycle_policy) -> None:
    request, turn = state.request, state.request.input
    if (turn.catalog_digest, state.planning_policy_digest, state.lifecycle_policy_digest) != (
        catalog.fingerprint(), planning_policy.fingerprint(), lifecycle_policy.fingerprint()
    ):
        raise LifecycleViolation("lifecycle_snapshot_changed")
    if state.memory is not None and (state.memory.scope != turn.scope
                                    or state.memory.fingerprint() != turn.memory_snapshot_digest):
        raise LifecycleViolation("intake_memory_mismatch")
    if state.understanding is not None:
        intent = state.understanding.intent
        check_intent(turn, intent, state.understanding.analysis)
        if intent.follow_up.mode != "standalone":
            dynamic = dynamics(state.memory)
            parent = request.prior_intent if dynamic is None else dynamic.last_intent
            if (parent is None or parent.scope != turn.scope
                    or not parent_matches(state.memory, parent.turn_id, parent.fingerprint())
                    or (intent.follow_up.parent_turn_id, intent.follow_up.parent_intent_digest) != (
                        parent.turn_id, parent.fingerprint())):
                raise LifecycleViolation("follow_up_parent_binding_mismatch")
        explicit = request.explicit
        if explicit.consultation is not None and intent.requested_consultation != explicit.consultation:
            raise LifecycleViolation("explicit_consultation_changed")
        if explicit.output is not None and intent.output != explicit.output:
            raise LifecycleViolation("explicit_output_changed")
    if state.plan is not None:
        plan, authority = state.plan, request.authority
        check_plan(turn, state.understanding.intent, catalog, planning_policy, plan)
        if (plan.authority_digest, plan.authority_valid_until, plan.actor_id) != (
            authority.fingerprint(), authority.expires_at, turn.actor_id
        ):
            raise LifecycleViolation("plan_authority_mismatch")
        if plan.decision == "ready":
            allowed = {t.target_id: t for t in authority.targets}
            if (plan.engine not in authority.engines
                    or not set(plan.capability_ids) <= set(authority.capability_ids)
                    or any(allowed.get(t.target_id) != t for t in plan.targets)
                    or plan.mutating_tools and not (authority.allow_mutations and planning_policy.allow_mutations)
                    or plan.requested_consultation is not None
                    and plan.requested_consultation not in authority.consultation_levels):
                raise LifecycleViolation("plan_exceeds_intake_authority")
            configured = next(p for p in planning_policy.engines if
                              (p.engine, p.model.consultation_level) == (plan.engine, plan.requested_consultation))
            if (plan.model, plan.knowledge, plan.limits, plan.allow_partial) != (
                configured.model, configured.knowledge, configured.limits, configured.allow_partial
            ):
                raise LifecycleViolation("plan_exceeds_operator_policy")
    if state.execution is not None:
        check_execution(state.plan, state.execution)


def authority_now(state: TurnState, now: datetime) -> None:
    authority = state.request.authority
    if not authority.valid_from <= now < authority.expires_at:
        raise LifecycleViolation("authority_not_current")


def remaining(state: TurnState) -> ModelCallCounts:
    policy = state.plan.model
    return ModelCallCounts(calls=policy.max_calls - state.model_used.calls,
                           tool_calls=policy.max_tool_calls - state.model_used.tool_calls)


def account(state: TurnState, used: ModelCallCounts, allowance: ModelCallCounts) -> ModelCallCounts:
    if used.calls > allowance.calls or used.tool_calls > allowance.tool_calls:
        raise LifecycleViolation("model_budget_exceeded")
    return ModelCallCounts(calls=state.model_used.calls + used.calls,
                           tool_calls=state.model_used.tool_calls + used.tool_calls)


def additional_steps(plan, result, step_ids) -> None:
    if not step_ids:
        return
    if plan.engine != "investigation" or plan.mutating_tools:
        raise LifecycleViolation("additional_evidence_not_authorized")
    acquisitions = {a.step_id for a in plan.assignments if a.provider_kind == "collector"}
    steps = {s.step_id: s for s in plan.steps}
    completed = {s.step_id for s in result.steps if s.status == "completed"}
    for step_id in step_ids:
        if step_id not in acquisitions or steps[step_id].operation != "tool":
            raise LifecycleViolation("unplanned_additional_evidence")
        if not set(steps[step_id].depends_on) <= completed:
            raise LifecycleViolation("additional_evidence_dependency_missing")


def preserved_evidence(plan, before, after, refreshed_steps) -> None:
    """A new round cannot silently drop/rewrite unrelated completed work."""
    refresh = set(refreshed_steps)
    changed_requirements = {a.requirement_id for a in plan.assignments if a.step_id in refresh}
    observations = {o.requirement_id: o for o in after.context.live.observations}
    steps = {s.step_id: s for s in after.steps}
    if after.context.live.as_of < before.context.live.as_of:
        raise LifecycleViolation("evidence_time_regressed")
    for item in before.context.live.observations:
        if item.requirement_id not in changed_requirements and observations.get(item.requirement_id) != item:
            raise LifecycleViolation("unrelated_evidence_changed")
    for item in before.steps:
        if item.step_id not in refresh and steps.get(item.step_id) != item:
            raise LifecycleViolation("unrelated_step_changed")
    if after.context.knowledge != before.context.knowledge or after.context.style != before.context.style:
        raise LifecycleViolation("additional_round_changed_other_context")


def draft_binding(state, draft) -> None:
    if (draft.turn_id, draft.scope, draft.plan_digest, draft.execution_digest, draft.language) != (
        state.request.input.turn_id, state.request.input.scope, state.plan.fingerprint(),
        state.execution.fingerprint(), state.plan.output.language
    ):
        raise LifecycleViolation("draft_binding_mismatch")
    available = set(o.raw for o in state.execution.context.live.observations if o.raw is not None)
    available.update(ref for step in state.execution.steps for ref in step.raw_refs)
    available.update(i.reference for i in state.execution.context.knowledge.items)
    memory = state.execution.context.memory
    available.update(memory.retrieved_segments)
    available.update(ref for turn in memory.turns for ref in turn.attachment_refs)
    # Historical provenance can be cited, but never enters live evidence coverage.
    if not set(draft.evidence_refs) <= available:
        raise LifecycleViolation("draft_invented_evidence_reference")
