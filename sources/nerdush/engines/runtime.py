"""Execute one immutable plan through registered strategies and typed owners."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import MappingProxyType

from nerdush.contracts.context import ContextBundle, KnowledgeBundle
from nerdush.contracts.engine_checks import EngineViolation, check_acquisition, check_round
from nerdush.contracts.engine_ports import AcquisitionPort, ActionRuntimePort, ExecutionCatalogPort
from nerdush.contracts.engines import (AcquisitionRequest, AcquisitionResult, ActionRunRequest,
                                      ActionRunResult, EnginePolicy)
from nerdush.contracts.evidence import EvidenceBundle, EvidenceObservation
from nerdush.contracts.execution import ExecutionResult, StepOutcome
from nerdush.contracts.identity import Problem
from nerdush.contracts.invariants import check_execution
from nerdush.contracts.lifecycle import ExecutionRoundRequest, ExecutionRoundResult

from .strategies import (ActionEngine, ClarificationEngine, ConsultationEngine, ConversationEngine,
                        EvidenceQueryEngine, InvestigationEngine, ProvenanceEngine)

STRATEGIES = MappingProxyType({
    "clarification": ClarificationEngine(), "provenance": ProvenanceEngine(),
    "action": ActionEngine(), "evidence_query": EvidenceQueryEngine(),
    "conversation": ConversationEngine(), "investigation": InvestigationEngine(),
    "consultation": ConsultationEngine(),
})


class EngineRuntime:
    def __init__(self, catalog: ExecutionCatalogPort, *, acquisition: AcquisitionPort,
                 actions: ActionRuntimePort, policy: EnginePolicy, clock=None):
        self._catalog, self._acquisition, self._actions = catalog, acquisition, actions
        self.policy = EnginePolicy.model_validate(policy)
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _guard(self, request):
        now = self._clock()
        check_round(request, self._catalog.fingerprint, now)
        return (min(request.deadline_at, request.plan.authority_valid_until) - now).total_seconds()

    async def execute_round(self, request: ExecutionRoundRequest) -> ExecutionRoundResult:
        request = ExecutionRoundRequest.model_validate(request)
        self._guard(request)
        plan = request.plan
        if any(s.operation not in {"tool", "action"} for s in plan.steps):
            raise EngineViolation("unsupported_compiled_operation")
        if plan.engine != "action" and any(s.operation == "action" for s in plan.steps):
            raise EngineViolation("action_outside_action_engine")
        if request.previous is not None:
            for step_id in request.additional_step_ids:
                step = next(s for s in plan.steps if s.step_id == step_id)
                tool = self._catalog.lookup("tools", step.binding_id)
                if tool.effect != "read" or not tool.idempotent:
                    raise EngineViolation("additional_acquisition_not_idempotent_read")
        result, additional = await STRATEGIES[plan.engine].execute(self, request)
        self._guard(request)
        check_execution(plan, result)
        # Model composition is a separate lifecycle phase: this runtime has no ModelPort.
        return ExecutionRoundResult(request_digest=request.fingerprint(), result=result,
                                    additional_step_ids=additional)

    def empty(self, request, status="completed", problems=()):
        plan = request.plan
        context = ContextBundle(turn_id=plan.turn_id, scope=plan.scope,
            live=EvidenceBundle(turn_id=plan.turn_id, scope=plan.scope, as_of=self._clock(), requirements=plan.evidence),
            knowledge=KnowledgeBundle(scope=plan.scope, status="disabled"), memory=request.memory)
        return ExecutionResult(turn_id=plan.turn_id, scope=plan.scope, plan_id=plan.plan_id,
            plan_digest=plan.fingerprint(), status=status, context=context, problems=problems)

    async def _acquire(self, request):
        remaining = self._guard(request.execution)
        try:
            response = await asyncio.wait_for(self._acquisition.acquire(request), remaining)
        except Exception:
            # Unknown effects are not classified as retryable. Per-source retryable
            # failures must be explicitly returned by the acquisition owner.
            issue = Problem(code="acquisition_outcome_unknown",
                            message="Acquisition did not return a known outcome; automatic retry is disabled.")
            plan = request.execution.plan
            assigned = {a.requirement_id for a in plan.assignments if a.step_id in request.step_ids}
            sources = tuple(r.source_id for r in plan.retrievals if r.request_id in request.retrieval_ids)
            response = AcquisitionResult(request_digest=request.fingerprint(),
                steps=tuple(StepOutcome(step_id=s, status="failed", problem=issue) for s in request.step_ids),
                observations=tuple(EvidenceObservation(requirement_id=r.requirement_id, key=r.key,
                    status="source_failed", source="acquisition", problem=issue)
                    for r in plan.evidence if r.requirement_id in assigned),
                knowledge=KnowledgeBundle(scope=plan.scope, status="failed", requested_sources=sources,
                    problems=(issue,)) if sources else None)
        self._guard(request.execution)
        response = AcquisitionResult.model_validate(response)
        check_acquisition(request, response, self._clock())
        return response

    async def _action(self, request, step):
        call = ActionRunRequest(execution=request, step_id=step.step_id)
        remaining = self._guard(request)
        # Unknown action/retention errors propagate: an action may already have
        # effects and must never be automatically replaced/replayed by this owner.
        response = ActionRunResult.model_validate(await asyncio.wait_for(self._actions.execute(call), remaining))
        self._guard(request)
        if (response.request_digest != call.fingerprint() or response.step.step_id != step.step_id or
                response.receipt.plan_digest != request.plan.fingerprint() or
                response.receipt.turn_id != request.plan.turn_id or response.receipt.action_id != step.binding_id):
            raise EngineViolation("action_execution_binding_changed")
        # Reuse exact target/path/window and raw-provenance checks for this step.
        expected = {r.requirement_id: r for r in request.plan.evidence if r.requirement_id in step.requirement_ids}
        if {o.requirement_id for o in response.observations} != expected.keys():
            raise EngineViolation("action_obligation_scope_changed")
        for observed in response.observations:
            if observed.key != expected[observed.requirement_id].key:
                raise EngineViolation("action_target_path_window_changed")
            if observed.raw is not None and observed.raw not in response.step.raw_refs:
                raise EngineViolation("action_provenance_missing")
        if any(ref.scope != request.plan.scope for ref in response.step.raw_refs):
            raise EngineViolation("action_result_scope_changed")
        return response

    async def collect(self, request):
        plan, previous = request.plan, request.previous
        outcomes = {} if previous is None else {s.step_id: s for s in previous.steps}
        observations = {} if previous is None else {o.requirement_id: o for o in previous.context.live.observations}
        knowledge = None if previous is None else previous.context.knowledge
        style = () if previous is None else previous.context.style
        selected = {s.step_id for s in plan.steps} if previous is None else set(request.additional_step_ids)
        for wave in plan.waves:
            self._guard(request)
            runnable = []
            for step in plan.steps:
                if step.step_id not in wave.step_ids or step.step_id not in selected:
                    continue
                if any(outcomes.get(dep) is None or outcomes[dep].status != "completed" for dep in step.depends_on):
                    problem = Problem(code="execution_dependency_failed", message="A required plan dependency failed.",
                                      related_ids=step.depends_on)
                    outcomes[step.step_id] = StepOutcome(step_id=step.step_id, status="blocked", problem=problem)
                    for req in plan.evidence:
                        if req.requirement_id in step.requirement_ids:
                            observations[req.requirement_id] = EvidenceObservation(requirement_id=req.requirement_id,
                                key=req.key, status="source_failed", source=step.binding_id, problem=problem)
                else:
                    runnable.append(step)
            tool_ids = tuple(s.step_id for s in runnable if s.operation == "tool")
            retrievals = wave.retrieval_ids if previous is None else ()
            # A single batch retains the entire collection scope. Stage 8 owns its
            # internal scheduling, deduplication, pagination and resource lanes.
            if tool_ids or retrievals:
                batch = await self._acquire(AcquisitionRequest(execution=request,
                    step_ids=tool_ids, retrieval_ids=retrievals))
                outcomes.update((s.step_id, s) for s in batch.steps)
                observations.update((o.requirement_id, o) for o in batch.observations)
                if batch.knowledge is not None:
                    knowledge = self._merge_knowledge(plan, knowledge, batch.knowledge)
                style += tuple(s.example for s in batch.style)
            # Root actions have an explicit ordered dependency chain from planning.
            # The DSL may contain nested actions; engines never flatten/reorder it.
            for step in runnable:
                if step.operation == "action":
                    action = await self._action(request, step)
                    outcomes[step.step_id] = action.step
                    observations.update((o.requirement_id, o) for o in action.observations)
        if knowledge is None:
            knowledge = KnowledgeBundle(scope=plan.scope, status="disabled")
        for gap in plan.optional_gaps:
            req = next(r for r in plan.evidence if r.requirement_id == gap.requirement_id)
            if req.requirement_id not in observations:
                observations[req.requirement_id] = EvidenceObservation(requirement_id=req.requirement_id, key=req.key,
                    status="unmapped", source="planning", problem=gap.problem)
        live = EvidenceBundle(turn_id=plan.turn_id, scope=plan.scope, as_of=self._clock(),
            requirements=plan.evidence, observations=tuple(observations[r.requirement_id] for r in plan.evidence
                                                         if r.requirement_id in observations))
        problems = [s.problem for s in outcomes.values() if s.problem is not None]
        problems += [g.problem for g in plan.optional_gaps]
        problems += list(knowledge.problems)
        if not live.complete:
            problems.append(Problem(code="mandatory_evidence_incomplete", message="Required live evidence is incomplete.",
                                    related_ids=live.missing_required_ids))
        knowledge_complete = plan.knowledge.mode != "required" or (knowledge.status == "completed" and
            all(any(i.source == source and i.authority != "unverified" for i in knowledge.items)
                for source in plan.knowledge.sources))
        if not knowledge_complete:
            problems.append(Problem(code="required_knowledge_incomplete", message="Required knowledge sources are incomplete."))
        complete = live.complete and knowledge_complete and all(
            s.step_id in outcomes and outcomes[s.step_id].status == "completed" for s in plan.steps if s.mandatory)
        status = "completed" if complete else "partial" if plan.allow_partial else "failed"
        if not complete and not problems:
            problems.append(Problem(code="execution_incomplete", message="Required execution work is incomplete."))
        result = ExecutionResult(turn_id=plan.turn_id, scope=plan.scope, plan_id=plan.plan_id,
            plan_digest=plan.fingerprint(), status=status,
            steps=tuple(outcomes[s.step_id] for s in plan.steps if s.step_id in outcomes), problems=tuple(problems),
            context=ContextBundle(turn_id=plan.turn_id, scope=plan.scope, live=live, knowledge=knowledge,
                                  memory=request.memory, style=style))
        return result

    def _merge_knowledge(self, plan, previous, new):
        if previous is None:
            return new
        if set(previous.requested_sources) & set(new.requested_sources):
            raise EngineViolation("retrieval_repeated_in_execution")
        sources = tuple(s for s in plan.knowledge.sources if s in (*previous.requested_sources, *new.requested_sources))
        items = (*previous.items, *new.items)
        status = "completed" if previous.status == new.status == "completed" else "partial" if items else "failed"
        return KnowledgeBundle(scope=plan.scope, requested_sources=sources, status=status,
                               items=items, problems=(*previous.problems, *new.problems))

    def refresh_steps(self, request, result):
        plan = request.plan
        if plan.mutating_tools:
            return ()
        live = result.context.live
        observed = {o.requirement_id: o for o in live.observations}
        outcomes = {s.step_id: s for s in result.steps}
        completed = {s.step_id for s in result.steps if s.status == "completed"}
        proposed = set()
        for assignment in plan.assignments:
            if assignment.provider_kind != "collector":
                continue
            step = next(s for s in plan.steps if s.step_id == assignment.step_id)
            tool = self._catalog.lookup("tools", step.binding_id)
            if tool.effect != "read" or not tool.idempotent or not set(step.depends_on) <= completed:
                continue
            req = next(r for r in plan.evidence if r.requirement_id == assignment.requirement_id)
            item = observed.get(req.requirement_id)
            outcome = outcomes.get(step.step_id)
            transient = self.policy.refresh_transient_failures and (
                (item is not None and item.problem is not None and item.problem.retryable) or
                (outcome is not None and outcome.problem is not None and outcome.problem.retryable))
            expired = self.policy.refresh_expired_evidence and item is not None and (
                item.status == "stale" or item.status in req.acceptable_statuses and not live.satisfied(req))
            if req.mandatory and not live.satisfied(req) and (transient or expired):
                proposed.add(step.step_id)
        return tuple(s.step_id for s in plan.steps if s.step_id in proposed)
