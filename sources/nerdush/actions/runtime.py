"""Execute catalog-bound deterministic recipes; tools and retention are injected."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import inspect

from nerdush.contracts.base import FrozenValue, JsonObject, digest
from nerdush.contracts.engine_checks import EngineViolation, check_round
from nerdush.contracts.engine_ports import ActionToolPort, ArtifactSinkPort, ExecutionCatalogPort
from nerdush.contracts.engines import (ActionReceipt, ActionRunRequest, ActionRunResult,
    ActionStepRecord, ActionToolRequest, ActionToolResult, ArtifactWrite)
from nerdush.contracts.evidence import EvidenceObservation
from nerdush.contracts.execution import StepOutcome, ToolInvocation
from nerdush.contracts.identity import ArtifactRef, Problem
from nerdush.contracts.invariants import check_tool_call, check_tool_result

from .bindings import arguments, scoped_targets


def distinct_refs(refs):
    result = {}
    for ref in refs:
        if ref.artifact_id in result and result[ref.artifact_id] != ref:
            raise EngineViolation("artifact_identity_conflict")
        result[ref.artifact_id] = ref
    return tuple(result.values())


class ActionRuntime:
    def __init__(self, catalog: ExecutionCatalogPort, *, tools: ActionToolPort,
                 artifacts: ArtifactSinkPort, clock=None):
        self._catalog, self._tools, self._artifacts = catalog, tools, artifacts
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _guard(self, request):
        now = self._clock()
        check_round(request.execution, self._catalog.fingerprint, now)
        return (min(request.execution.deadline_at,
                    request.execution.plan.authority_valid_until) - now).total_seconds()

    def _owned(self, request, category, identifier):
        selected = request.execution.plan.capability_ids
        names = {"actions": "action_id", "tools": "tool_id", "functions": "function_id",
                 "collectors": "collector_id"}
        if not any(r.capability_id in selected and any(getattr(v, names[category]) == identifier
                   for v in getattr(r, category)) for r in self._catalog.manifest.resources):
            raise EngineViolation("action_resource_outside_plan")
        return self._catalog.lookup(category, identifier)

    def _preflight(self, request, action_id, seen):
        if action_id in seen:
            raise EngineViolation("action_recipe_cycle")
        spec = self._owned(request, "actions", action_id)
        for step in spec.steps:
            if step.kind == "action":
                self._preflight(request, step.binding_id, (*seen, action_id))
            elif step.kind in {"tool", "collector"}:
                tool_id = (self._owned(request, "collectors", step.binding_id).tool_id
                           if step.kind == "collector" else step.binding_id)
                tool = self._owned(request, "tools", tool_id)
                if tool_id not in request.execution.plan.permitted_tools:
                    raise EngineViolation("action_tool_not_permitted")
                if (tool.effect == "mutate") != (tool_id in request.execution.plan.mutating_tools):
                    raise EngineViolation("action_tool_effect_changed")
                if not set(tool.internal_tools) <= set(request.execution.plan.permitted_tools):
                    raise EngineViolation("action_internal_authority_missing")
            else:
                function = self._owned(request, "functions", step.binding_id)
                if function.kind != step.kind:
                    raise EngineViolation("action_function_kind_changed")

    async def _retain(self, request, path, value, data_type):
        write = ArtifactWrite(scope=request.execution.plan.scope,
            operation_key="artifact:" + digest([request.execution.operation_key, request.step_id, path]),
            data_type=data_type, payload=value)
        remaining = self._guard(request)
        ref = ArtifactRef.model_validate(await asyncio.wait_for(self._artifacts.retain(write), remaining))
        self._guard(request)
        if (ref.scope, ref.schema_ref, ref.content_digest, ref.data_type) != (
                write.scope, value.schema_ref, value.fingerprint(), data_type):
            raise EngineViolation("retained_action_value_mismatch")
        return ref

    async def execute(self, request: ActionRunRequest) -> ActionRunResult:
        request = ActionRunRequest.model_validate(request)
        self._guard(request)
        plan = request.execution.plan
        if plan.model.mode != "forbidden":
            raise EngineViolation("deterministic_action_has_model_authority")
        root = next(s for s in plan.steps if s.step_id == request.step_id)
        self._preflight(request, root.binding_id, ())
        targets = tuple(t for t in plan.targets if t.target_id in root.target_ids)
        records, observations = [], {}
        value, ref = await self._recipe(request, root.binding_id, root.arguments, targets,
                                        (), records, observations)
        status = "completed" if value is not None and all(r.status == "completed" for r in records) else "failed"
        for requirement in plan.evidence:
            if requirement.requirement_id in root.requirement_ids and requirement.requirement_id not in observations:
                observations[requirement.requirement_id] = EvidenceObservation(
                    requirement_id=requirement.requirement_id, key=requirement.key,
                    source=root.binding_id, status="source_failed",
                    problem=Problem(code="action_evidence_missing",
                        message="The action did not supply its assigned evidence.",
                        related_ids=(requirement.requirement_id,)))
        receipt = ActionReceipt(turn_id=plan.turn_id, scope=plan.scope, plan_digest=plan.fingerprint(),
            step_id=root.step_id, action_id=root.binding_id, status=status,
            output_ref=ref if status == "completed" else None, records=tuple(records))
        receipt_ref = await self._retain(request, ("receipt",),
            JsonObject.from_value(receipt.schema_id, receipt.model_dump(mode="json")), "action_execution")
        raw_refs = distinct_refs((receipt_ref, *(r for record in records for r in record.raw_refs),
                                  *(r.output_ref for r in records if r.output_ref is not None)))
        step = StepOutcome(step_id=root.step_id, status=status, raw_refs=raw_refs,
            problem=None if status == "completed" else Problem(code="action_incomplete",
                message="The deterministic action did not complete; dependent work was blocked.",
                related_ids=(root.step_id,)))
        return ActionRunResult(request_digest=request.fingerprint(), step=step,
            observations=tuple(observations[r.requirement_id] for r in plan.evidence
                               if r.requirement_id in root.requirement_ids),
            receipt=receipt, receipt_ref=receipt_ref)

    async def _recipe(self, request, action_id, payload, targets, prefix, records, observations):
        self._guard(request)
        spec = self._owned(request, "actions", action_id)
        if payload.schema_ref != spec.input_schema:
            raise EngineViolation("action_input_schema_changed")
        normalized = self._catalog.validate_payload(payload)
        payload = JsonObject.from_value(spec.input_schema, normalized.model_dump(mode="json"))
        targets = scoped_targets(self._catalog, payload, targets)
        values, refs, completed = {}, {}, set()
        for step in spec.steps:
            path = (*prefix, step.step_id)
            if request.execution.plan.mutating_tools and any(
                    r.problem is not None and r.problem.code == "action_tool_outcome_unknown" for r in records):
                records.append(ActionStepRecord(path=path, kind=step.kind, binding_id=step.binding_id,
                    input_digest=digest([payload.fingerprint(), path, "uncertain"]), status="blocked",
                    problem=Problem(code="action_effect_uncertain",
                        message="Further action work is blocked until the uncertain effect is reconciled.")))
                continue
            if not set(step.depends_on) <= completed:
                records.append(ActionStepRecord(path=path, kind=step.kind, binding_id=step.binding_id,
                    input_digest=digest([payload.fingerprint(), path, "blocked"]), status="blocked",
                    problem=Problem(code="action_dependency_failed", message="A required action dependency failed.")))
                continue
            category = "actions" if step.kind == "action" else "tools" if step.kind == "tool" else "functions"
            if step.kind == "collector":
                collector = self._owned(request, "collectors", step.binding_id)
                target = self._owned(request, "tools", collector.tool_id)
            else:
                target = self._owned(request, category, step.binding_id)
            args = arguments(step, payload.unpack(), values, target.input_schema, self._catalog)
            selected = scoped_targets(self._catalog, args, targets)
            value, ref, raw_refs, problem, status = None, None, (), None, "completed"
            if step.kind == "action":
                mark = len(records)
                value, ref = await self._recipe(request, step.binding_id, args, selected, path, records, observations)
                raw_refs = distinct_refs(r for record in records[mark:] for r in record.raw_refs)
                if value is None or any(r.status != "completed" for r in records[mark:]):
                    value, ref, status = None, None, "failed"
                    problem = Problem(code="nested_action_failed", message="A nested action did not complete.")
            elif step.kind in {"tool", "collector"}:
                value, ref, raw_refs, problem, status = await self._tool(
                    request, path, target, args, selected, observations)
            else:
                value, problem = await self._function(request, target, args)
                if value is not None:
                    ref = await self._retain(request, path, value, "action_value")
                    raw_refs = (ref,)
                else:
                    status = "failed"
            records.append(ActionStepRecord(path=path, kind=step.kind, binding_id=step.binding_id,
                input_digest=args.fingerprint(), status=status, output_ref=ref, raw_refs=raw_refs, problem=problem))
            if status == "completed":
                values[step.step_id], refs[step.step_id] = value, ref
                completed.add(step.step_id)
        if spec.result_step not in values:
            return None, None
        value = values[spec.result_step]
        if value.schema_ref != spec.output_schema:
            raise EngineViolation("action_result_schema_changed")
        self._catalog.validate_payload(value)
        return value, refs[spec.result_step]

    async def _function(self, request, spec, args):
        binding = self._catalog.handler(spec.handler_id)
        if (binding.spec.kind, binding.spec.input_schema, binding.spec.output_schema) != (
                "function", spec.input_schema, spec.output_schema):
            raise EngineViolation("action_handler_signature_changed")
        value = self._catalog.validate_payload(args)
        remaining = self._guard(request)
        try:
            if inspect.iscoroutinefunction(binding.implementation):
                result = await asyncio.wait_for(binding.implementation(value), remaining)
            else:
                result = await asyncio.wait_for(asyncio.to_thread(binding.implementation, value), remaining)
                if inspect.isawaitable(result):
                    result = await asyncio.wait_for(result, self._guard(request))
        except Exception:
            return None, Problem(code="action_function_failed", message="A registered deterministic function failed.")
        self._guard(request)
        if isinstance(result, JsonObject):
            output = result
        elif isinstance(result, FrozenValue):
            output = JsonObject.from_value(spec.output_schema, result.model_dump(mode="json"))
        else:
            raise EngineViolation("action_function_output_not_typed")
        if output.schema_ref != spec.output_schema:
            raise EngineViolation("action_function_output_schema_changed")
        self._catalog.validate_payload(output)
        return output, None

    async def _tool(self, request, path, tool, args, targets, observations):
        plan = request.execution.plan
        target_ids = tuple(t.target_id for t in targets)
        root = next(s for s in plan.steps if s.step_id == request.step_id)
        provided = {p for r in self._catalog.manifest.resources for c in r.collectors
                    if c.tool_id == tool.tool_id for p in c.data_paths}
        expected = tuple(r for r in plan.evidence if r.requirement_id in root.requirement_ids
                         and r.key.target_id in target_ids and r.key.data_path in provided)
        invocation = ToolInvocation(invocation_id="action:" + digest([
            request.execution.operation_key, root.step_id, path, tool.tool_id, args.fingerprint()]),
            turn_id=plan.turn_id, scope=plan.scope, plan_digest=plan.fingerprint(), tool_id=tool.tool_id,
            origin="internal", arguments=args,
            approval_id=None if request.execution.approval is None else request.execution.approval.approval_id)
        check_tool_call(plan, invocation)
        call = ActionToolRequest(action=request, path=path, invocation=invocation,
            target_ids=target_ids, requirement_ids=tuple(r.requirement_id for r in expected))
        remaining = min(self._guard(request), tool.timeout_ms / 1000)
        try:
            response = await asyncio.wait_for(self._tools.invoke_action_tool(call), remaining)
        except Exception:
            return None, None, (), Problem(code="action_tool_outcome_unknown",
                message="The tool outcome is unknown; automatic re-execution is not permitted."), "failed"
        self._guard(request)
        response = ActionToolResult.model_validate(response)
        if response.request_digest != call.fingerprint():
            raise EngineViolation("action_tool_request_changed")
        check_tool_result(invocation, response.envelope)
        if response.value is not None:
            if response.value.schema_ref != tool.output_schema:
                raise EngineViolation("action_tool_output_schema_changed")
            self._catalog.validate_payload(response.value)
        expected_by_id = {r.requirement_id: r for r in expected}
        for observed in response.observations:
            required = expected_by_id.get(observed.requirement_id)
            if required is None or required.key != observed.key:
                raise EngineViolation("action_tool_evidence_scope_changed")
            if observed.observed_at is not None and observed.observed_at > self._clock():
                raise EngineViolation("action_tool_future_observation")
            previous = observations.get(observed.requirement_id)
            if previous is not None and previous != observed:
                raise EngineViolation("action_evidence_has_conflicting_owners")
            observations[observed.requirement_id] = observed
        status = {"ok": "completed", "partial": "partial", "error": "failed", "unavailable": "failed"}[response.envelope.status]
        return response.value, response.output_ref, response.envelope.raw_refs, response.envelope.problem, status
