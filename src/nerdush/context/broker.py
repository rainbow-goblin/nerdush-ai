"""Execute explicit acquisition requests. Never route text, shrink scope or call an LLM."""

import asyncio
from datetime import datetime, timezone
import logging

from nerdush.contracts.acquisition import RetrievalResult, ToolExecutionRequest
from nerdush.contracts.base import digest
from nerdush.contracts.context import KnowledgeBundle
from nerdush.contracts.engine_checks import EngineViolation, check_acquisition, check_round
from nerdush.contracts.engines import AcquisitionRequest, AcquisitionResult
from nerdush.contracts.evidence import EvidenceObservation
from nerdush.contracts.execution import StepOutcome, ToolInvocation
from nerdush.contracts.identity import Problem

logger = logging.getLogger(__name__)


class ContextBroker:
    def __init__(self, catalog, *, tools, artifacts, policy, retrieval=None, clock=None):
        self.catalog, self.tools, self.artifacts = catalog, tools, artifacts
        self.policy, self.retrieval = policy, retrieval
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def acquire(self, request: AcquisitionRequest) -> AcquisitionResult:
        request = AcquisitionRequest.model_validate(request)
        plan = request.execution.plan
        check_round(request.execution, self.catalog.fingerprint, self.clock())
        selected = tuple(s for s in plan.steps if s.step_id in request.step_ids)
        # The engine owns dependency completion. One broker batch cannot execute
        # a dependent step speculatively with its own dependency still in flight.
        if any(set(s.depends_on) & set(request.step_ids) for s in selected):
            raise EngineViolation("acquisition_dependency_in_same_batch")
        groups = {}
        for step in selected:
            spec = self.catalog.lookup("tools", step.binding_id)
            if spec.effect != "read":
                raise EngineViolation("acquisition_mutation_not_allowed")
            assignments = tuple(a for a in plan.assignments if a.step_id == step.step_id)
            for assignment in assignments:
                provider = self.catalog.lookup("collectors", assignment.provider_id)
                req = next(r for r in plan.evidence if r.requirement_id == assignment.requirement_id)
                if (assignment.provider_kind != "collector" or provider.tool_id != spec.tool_id or
                        req.key.data_path not in provider.data_paths):
                    raise EngineViolation("acquisition_provider_changed")
            key = (step.binding_id, step.arguments.fingerprint(), tuple(sorted(step.target_ids)))
            # Non-idempotent reads cannot be coalesced just because inputs match.
            if not spec.idempotent:
                key += (step.step_id,)
            groups.setdefault(key, []).append(step)
        retrievals = tuple(r for r in plan.retrievals if r.request_id in request.retrieval_ids)
        work = [("tool", tuple(steps)) for steps in groups.values()] + [("retrieval", r) for r in retrievals]
        results = [None] * len(work)
        queue = asyncio.Queue()
        for index, item in enumerate(work):
            queue.put_nowait((index, item))

        async def worker():
            while not queue.empty():
                index, (kind, item) = queue.get_nowait()
                results[index] = await (self._group(request, item) if kind == "tool" else self._retrieve(request, item))

        # Bounded workers process every item. This is backpressure, not a target cap.
        workers = [asyncio.create_task(worker()) for _ in range(
            min(len(work), self.policy.concurrency, plan.limits.max_concurrency))]
        try:
            async with asyncio.timeout(self.tools.remaining(request.execution)):
                await asyncio.gather(*workers)
        finally:
            for task in workers:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        steps, observations, knowledge, styles = {}, {}, [], []
        for (kind, _), result in zip(work, results):
            if kind == "tool":
                outcomes, facts = result
                steps.update((s.step_id, s) for s in outcomes)
                observations.update((o.requirement_id, o) for o in facts)
            else:
                knowledge.append(result.knowledge)
                styles.extend(result.style)
        bundle = None
        if knowledge:
            items = tuple(i for k in knowledge for i in k.items)
            problems = tuple(p for k in knowledge for p in k.problems)
            bundle = KnowledgeBundle(scope=plan.scope, requested_sources=tuple(r.source_id for r in retrievals),
                status="completed" if all(k.status == "completed" for k in knowledge) else "partial" if items else "failed",
                items=items, problems=problems)
        response = AcquisitionResult(request_digest=request.fingerprint(),
            steps=tuple(steps[s.step_id] for s in selected),
            observations=tuple(observations[r.requirement_id] for r in plan.evidence if r.requirement_id in observations),
            knowledge=bundle, style=tuple(styles))
        check_round(request.execution, self.catalog.fingerprint, self.clock())
        check_acquisition(request, response, self.clock())
        logger.info("V2_ACQUISITION_COMPLETED steps=%d unique_calls=%d requirements=%d retrievals=%d",
                    len(selected), len(groups), len(observations), len(retrievals))
        return response

    async def _group(self, request, steps):
        first, execution = steps[0], request.execution
        plan = execution.plan
        ids = {r for s in steps for r in s.requirement_ids}
        requirements = tuple(r.requirement_id for r in plan.evidence if r.requirement_id in ids)
        call = ToolInvocation(invocation_id="collect:" + digest([execution.operation_key, first.binding_id,
            first.arguments.fingerprint(), sorted(first.target_ids), sorted(requirements)]),
            turn_id=plan.turn_id, scope=plan.scope, plan_digest=plan.fingerprint(), tool_id=first.binding_id,
            origin="internal", arguments=first.arguments)
        tool_request = ToolExecutionRequest(execution=execution, invocation=call,
            target_ids=first.target_ids, requirement_ids=requirements)
        try:
            result = await self.tools.invoke(tool_request)
        except Exception as exc:
            code = str(exc) if isinstance(exc, EngineViolation) else "acquisition_source_failed"
            issue = Problem(code=code, message="This acquisition could not return authorized verified evidence.")
            return (tuple(StepOutcome(step_id=s.step_id, status="failed", problem=issue) for s in steps),
                tuple(EvidenceObservation(requirement_id=r.requirement_id, key=r.key, source=first.binding_id,
                    status="source_failed", problem=issue) for r in plan.evidence if r.requirement_id in ids))
        outcomes = []
        for step in steps:
            own = tuple(o for o in result.observations if o.requirement_id in step.requirement_ids)
            requirements_by_id = {r.requirement_id: r for r in plan.evidence}
            source_complete = result.envelope.status == "ok" or (result.envelope.problem is not None and
                                result.envelope.problem.code == "source_evidence_incomplete")
            complete = source_complete and all(
                o.status in requirements_by_id[o.requirement_id].acceptable_statuses for o in own
                if requirements_by_id[o.requirement_id].mandatory)
            outcomes.append(StepOutcome(step_id=step.step_id, raw_refs=result.envelope.raw_refs,
                status="completed" if complete else "partial" if result.value is not None else "failed",
                problem=None if complete else result.envelope.problem or Problem(
                    code="acquisition_evidence_incomplete", message="Required evidence is incomplete.")))
        return tuple(outcomes), result.observations

    async def _retrieve(self, request, retrieval):
        execution, plan = request.execution, request.execution.plan
        request_digest = digest([execution.fingerprint(), retrieval.fingerprint()])
        try:
            spec = await self.tools.guard.check(execution, "rag_collections", retrieval.source_id,
                                               tuple(t.target_id for t in plan.targets))
            if retrieval.authority != spec.authority or retrieval.arguments.schema_ref != spec.input_schema:
                raise EngineViolation("retrieval_declaration_changed")
            self.catalog.validate_payload(retrieval.arguments)
            if self.retrieval is None:
                raise EngineViolation("retrieval_adapter_not_configured")
            async with self.tools.scheduler.slot(execution, "retrieval", ()):
                await self.tools.guard.check(execution, "rag_collections", retrieval.source_id,
                                             tuple(t.target_id for t in plan.targets))
                async with asyncio.timeout(min(spec.timeout_ms / 1000, self.tools.remaining(execution))):
                    result = RetrievalResult.model_validate(await self.retrieval.retrieve(execution, retrieval))
                await self.tools.guard.check(execution, "rag_collections", retrieval.source_id,
                                             tuple(t.target_id for t in plan.targets))
                if (result.request_digest != request_digest or result.knowledge.scope != plan.scope or
                        result.knowledge.requested_sources != (retrieval.source_id,) or result.knowledge.status == "disabled"):
                    raise EngineViolation("retrieval_result_binding_changed")
                for item in result.knowledge.items:
                    if item.authority not in {retrieval.authority, "unverified"} or retrieval.authority == "style_only":
                        raise EngineViolation("retrieval_authority_changed")
                    if item.retrieved_at > self.clock():
                        raise EngineViolation("retrieval_future_timestamp")
                    await self.artifacts.read(plan.scope, item.reference)
                for style in result.style:
                    if style.source_id != retrieval.source_id or retrieval.authority != "style_only":
                        raise EngineViolation("retrieval_style_authority_changed")
                    await self.artifacts.read(plan.scope, style.example.reference)
                return result
        except Exception as exc:
            code = str(exc) if isinstance(exc, EngineViolation) else "retrieval_source_failed"
            return RetrievalResult(request_digest=request_digest, knowledge=KnowledgeBundle(scope=plan.scope,
                requested_sources=(retrieval.source_id,), status="failed", problems=(Problem(
                    code=code, message="The planned knowledge source did not return a valid scoped result."),)))
