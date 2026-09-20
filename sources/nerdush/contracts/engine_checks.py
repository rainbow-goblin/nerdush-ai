"""Pure engine boundary checks; no clock reads, execution or routing."""

from datetime import datetime

from .engines import AcquisitionRequest, AcquisitionResult
from .invariants import check_execution
from .lifecycle import ExecutionRoundRequest


class EngineViolation(ValueError):
    """Fixed diagnostic code; never a raw adapter exception."""


def check_round(request: ExecutionRoundRequest, catalog_digest: str, now: datetime) -> None:
    plan = request.plan
    if now.tzinfo is None:
        raise EngineViolation("execution_clock_requires_timezone")
    if plan.catalog_digest != catalog_digest:
        raise EngineViolation("execution_catalog_changed")
    if request.memory.scope != plan.scope or request.memory.fingerprint() != plan.memory_snapshot_digest:
        raise EngineViolation("execution_memory_changed")
    if now >= request.deadline_at or now >= plan.authority_valid_until:
        raise EngineViolation("execution_authority_or_deadline_expired")
    if (request.model_remaining.calls > plan.model.max_calls or
            request.model_remaining.tool_calls > plan.model.max_tool_calls):
        raise EngineViolation("execution_budget_exceeds_plan")
    if plan.approval_required:
        grant = request.approval
        if grant is None or (grant.scope, grant.actor_id, grant.plan_digest, grant.decision) != (
                plan.scope, plan.actor_id, plan.fingerprint(), "approved"):
            raise EngineViolation("execution_approval_mismatch")
        if not grant.decided_at <= now < grant.expires_at:
            raise EngineViolation("execution_approval_expired")
    elif request.approval is not None:
        raise EngineViolation("unexpected_execution_approval")
    if request.previous is not None:
        check_execution(plan, request.previous)
        if plan.engine != "investigation" or plan.mutating_tools:
            raise EngineViolation("additional_execution_not_authorized")
        owners = {a.step_id for a in plan.assignments if a.provider_kind == "collector"}
        steps = {s.step_id: s for s in plan.steps}
        completed = {s.step_id for s in request.previous.steps if s.status == "completed"}
        for step_id in request.additional_step_ids:
            if (step_id not in owners or steps[step_id].operation != "tool" or
                    not set(steps[step_id].depends_on) <= completed):
                raise EngineViolation("additional_execution_scope_changed")


def check_acquisition(request: AcquisitionRequest, response: AcquisitionResult, now: datetime) -> None:
    plan = request.execution.plan
    if response.request_digest != request.fingerprint():
        raise EngineViolation("acquisition_request_mismatch")
    outcomes = {s.step_id: s for s in response.steps}
    if set(outcomes) != set(request.step_ids):
        raise EngineViolation("acquisition_step_scope_changed")
    assignments = {a.requirement_id: a for a in plan.assignments if a.step_id in outcomes}
    observations = {o.requirement_id: o for o in response.observations}
    if assignments.keys() != observations.keys():
        raise EngineViolation("acquisition_obligation_scope_changed")
    requirements = {r.requirement_id: r for r in plan.evidence}
    for observed in response.observations:
        if observed.key != requirements[observed.requirement_id].key:
            raise EngineViolation("acquisition_target_path_window_changed")
        owner = outcomes[assignments[observed.requirement_id].step_id]
        if observed.raw is not None and observed.raw not in owner.raw_refs:
            raise EngineViolation("acquisition_provenance_missing")
        if observed.observed_at is not None and observed.observed_at > now:
            raise EngineViolation("acquisition_future_observation")
    if any(ref.scope != plan.scope for s in response.steps for ref in s.raw_refs):
        raise EngineViolation("acquisition_scope_changed")
    selected = tuple(r for r in plan.retrievals if r.request_id in request.retrieval_ids)
    knowledge = response.knowledge
    if not selected:
        if knowledge is not None or response.style:
            raise EngineViolation("unplanned_knowledge_or_style")
        return
    if (knowledge is None or knowledge.scope != plan.scope or knowledge.status == "disabled" or
            knowledge.requested_sources != tuple(r.source_id for r in selected)):
        raise EngineViolation("retrieval_scope_changed")
    authorities = {r.source_id: r.authority for r in selected}
    for item in knowledge.items:
        expected = authorities[item.source]
        if expected == "style_only" or item.authority not in {expected, "unverified"}:
            raise EngineViolation("retrieval_authority_changed")
        if item.retrieved_at > now:
            raise EngineViolation("retrieval_future_timestamp")
    for item in response.style:
        if authorities.get(item.source_id) != "style_only" or item.example.reference.scope != plan.scope:
            raise EngineViolation("style_source_not_authorized")
