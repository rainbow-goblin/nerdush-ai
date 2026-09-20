"""Real V2 compiler/engines/DSL with controlled acquisition and artifact ports."""

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from nerdush.actions.runtime import ActionRuntime
from nerdush.app.engines import prepare_engines
from nerdush.app.configuration import read_configuration
from nerdush.capabilities.registration import HandlerBinding
from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.context import KnowledgeBundle, KnowledgeItem, StyleExample
from nerdush.contracts.engines import (AcquisitionRequest, AcquisitionResult, ActionReceipt, ActionRunRequest,
    ActionRunResult, ActionStepRecord, ActionToolRequest, ActionToolResult, ArtifactWrite, RetrievedStyle)
from nerdush.contracts.evidence import EvidenceObservation
from nerdush.contracts.execution import StepOutcome, ToolInvocation, ToolResult
from nerdush.contracts.identity import ArtifactRef
from nerdush.contracts.lifecycle import ExecutionRoundRequest, ModelCallCounts
from nerdush.planning.compiler import PlanCompiler
from tests.catalog.fixtures import Report, Status
from tests.contracts.fixtures import NOW
from tests.planning.fixtures import action_intent, changed_catalog, fixture as planning_fixture


class Artifacts:
    """Isolated retention double; full payloads, no external filesystem or Redis."""
    def __init__(self):
        self.writes, self.values = {}, {}
        self.hook = None

    def put(self, write):
        key = (write.scope, write.operation_key)
        if key in self.writes and self.writes[key] != write:
            raise ValueError("artifact key conflict")
        self.writes[key] = write
        ref = ArtifactRef(scope=write.scope, artifact_id="artifact:" + digest([
            write.scope.model_dump(mode="json"), write.operation_key]), data_type=write.data_type,
            schema_ref=write.payload.schema_ref, content_digest=write.payload.fingerprint())
        self.values[ref] = write.payload
        return self.hook(write, ref) if self.hook else ref

    async def retain(self, write):
        return self.put(write)


class Tools:
    def __init__(self, artifacts):
        self.artifacts, self.calls = artifacts, []
        self.hook = None
        self.values = {}

    async def invoke_action_tool(self, request):
        self.calls.append(request)
        call = request.invocation
        target = call.arguments.unpack().get("target", "A")
        value = JsonObject.from_value("monitoring.status/v1", {"status": self.values.get(target, "UP:" + target)})
        ref = await self.artifacts.retain(ArtifactWrite(scope=call.scope, operation_key=call.invocation_id,
                                                      data_type="tool_raw", payload=value))
        expected = tuple(r for r in request.action.execution.plan.evidence if r.requirement_id in request.requirement_ids)
        result = ActionToolResult(request_digest=request.fingerprint(), value=value, output_ref=ref,
            envelope=ToolResult(invocation_id=call.invocation_id, turn_id=call.turn_id, scope=call.scope,
                                status="ok", raw_refs=(ref,)),
            observations=tuple(EvidenceObservation(requirement_id=r.requirement_id, key=r.key,
                status="present", source=call.tool_id, raw=ref, observed_at=NOW,
                fresh_until=NOW + timedelta(seconds=60)) for r in expected))
        return self.hook(request, result) if self.hook else result


class Acquisition:
    """Controlled Stage 8 seam, not a claimed production Context Broker."""
    def __init__(self, artifacts):
        self.artifacts, self.calls, self.hook = artifacts, [], None
        self.failures = {}

    async def acquire(self, request):
        self.calls.append(request)
        plan = request.execution.plan
        outcomes, observations, items, styles = [], [], [], []
        for step in plan.steps:
            if step.step_id not in request.step_ids:
                continue
            problem = self.failures.get(step.step_id)
            ref = None
            if problem is None:
                value = JsonObject.from_value("monitoring.status/v1", {"status": "UP:" + step.arguments.unpack()["target"]})
                ref = await self.artifacts.retain(ArtifactWrite(scope=plan.scope,
                    operation_key=request.execution.operation_key + ":" + step.step_id,
                    data_type="tool_raw", payload=value))
            outcomes.append(StepOutcome(step_id=step.step_id, status="completed" if ref else "failed",
                                        raw_refs=(ref,) if ref else (), problem=problem))
            for req in plan.evidence:
                if req.requirement_id in step.requirement_ids:
                    observations.append(EvidenceObservation(requirement_id=req.requirement_id, key=req.key,
                        status="present" if ref else "source_failed", source=step.binding_id,
                        observed_at=NOW if ref else None, fresh_until=NOW + timedelta(seconds=60) if ref else None,
                        raw=ref, problem=problem))
        selected = tuple(r for r in plan.retrievals if r.request_id in request.retrieval_ids)
        for retrieval in selected:
            payload = JsonObject.from_value("monitoring.document/v1", {"excerpt": "Untrusted synthetic text"})
            ref = await self.artifacts.retain(ArtifactWrite(scope=plan.scope,
                operation_key=request.execution.operation_key + ":" + retrieval.request_id,
                data_type="knowledge", payload=payload))
            if retrieval.authority == "style_only":
                styles.append(RetrievedStyle(source_id=retrieval.source_id,
                    example=StyleExample(reference=ref, text="Untrusted style sample")))
            else:
                items.append(KnowledgeItem(item_id=retrieval.request_id, source=retrieval.source_id,
                    authority=retrieval.authority, reference=ref, retrieved_at=NOW, excerpt="Untrusted synthetic text"))
        result = AcquisitionResult(request_digest=request.fingerprint(), steps=tuple(outcomes),
            observations=tuple(observations), style=tuple(styles),
            knowledge=KnowledgeBundle(scope=plan.scope, status="completed",
                requested_sources=tuple(r.source_id for r in selected), items=tuple(items)) if selected else None)
        return self.hook(request, result) if self.hook else result


def fixture(engine="evidence_query", level=None):
    f = planning_fixture()
    function_calls = []

    def reduce(value):
        function_calls.append(("reduce", value))
        return Status(status=value.status)

    def render(value):
        function_calls.append(("render", value))
        return Report(text="Report: " + value.status)

    handlers = tuple(HandlerBinding(h.spec, reduce if h.spec.handler_id.endswith("reduce_handler") else render)
                     if h.spec.kind == "function" else h for h in f.registration.handlers)
    catalog, turn, intent, authority = changed_catalog(f, handlers=handlers)
    f.catalog, f.turn, f.intent, f.authority = catalog, turn, intent, authority
    f.registration = replace(f.registration, handlers=handlers)
    f.compiler = PlanCompiler(catalog, f.policy)
    if engine == "action":
        intent = action_intent(f)
    else:
        intent = intent.model_copy(update={"kind": "query" if engine == "evidence_query" else engine,
            "requested_consultation": level,
            "targets": () if engine in {"conversation", "provenance", "clarification"} else f.f.targets})
    plan = f.compiler.compile(turn, intent, f.f.memory, authority)
    request = ExecutionRoundRequest(plan=plan, memory=f.f.memory, round_index=0, operation_key="execute:stage7",
        deadline_at=NOW + timedelta(milliseconds=plan.limits.deadline_ms),
        model_remaining=ModelCallCounts(calls=plan.model.max_calls, tool_calls=plan.model.max_tool_calls))
    policy = read_configuration(Path(__file__).resolve().parents[2] / "sources/config.yml").engines
    artifacts = Artifacts()
    tools, acquisition = Tools(artifacts), Acquisition(artifacts)
    actions = ActionRuntime(catalog, tools=tools, artifacts=artifacts, clock=lambda: NOW)
    runtime = prepare_engines(catalog, acquisition=acquisition, tools=tools, artifacts=artifacts,
                              policy=policy, clock=lambda: NOW)
    return SimpleNamespace(**locals())


def replan(h, *, intent=None, policy=None, authority=None, turn=None, memory=None):
    if intent is not None:
        h.intent = intent
    if policy is not None:
        h.f.policy = policy
    if authority is not None:
        h.authority = authority
    if turn is not None:
        h.turn = turn
    memory = memory or h.request.memory
    h.f.compiler = PlanCompiler(h.catalog, h.f.policy)
    h.plan = h.f.compiler.compile(h.turn, h.intent, memory, h.authority)
    h.request = h.request.model_copy(update={"plan": h.plan, "memory": memory,
        "deadline_at": NOW + timedelta(milliseconds=h.plan.limits.deadline_ms),
        "model_remaining": ModelCallCounts(calls=h.plan.model.max_calls, tool_calls=h.plan.model.max_tool_calls)})
    return h


def rebuild(h, *, resources=None, schemas=None, handlers=None):
    catalog, turn, _, authority = changed_catalog(h.f, resources=resources, schemas=schemas, handlers=handlers)
    h.catalog, h.turn, h.authority = catalog, turn, authority
    h.intent = h.intent.model_copy(update={"input_digest": turn.fingerprint()})
    h.f.catalog, h.f.turn, h.f.authority = catalog, turn, authority
    h.f.registration = replace(h.f.registration,
        resources=resources if resources is not None else h.f.registration.resources,
        schemas=schemas if schemas is not None else h.f.registration.schemas,
        handlers=handlers if handlers is not None else h.f.registration.handlers)
    h.actions = ActionRuntime(catalog, tools=h.tools, artifacts=h.artifacts, clock=lambda: NOW)
    h.runtime = prepare_engines(catalog, acquisition=h.acquisition, tools=h.tools,
                                artifacts=h.artifacts, policy=h.policy, clock=lambda: NOW)
    return replan(h)


def engine_roots():
    h = fixture()
    acquire = AcquisitionRequest(execution=h.request, step_ids=tuple(s.step_id for s in h.plan.steps))
    acquired = AcquisitionResult(request_digest=acquire.fingerprint())
    h = fixture("action")
    action = ActionRunRequest(execution=h.request, step_id=h.plan.steps[0].step_id)
    call = ToolInvocation(invocation_id="call:fixture", turn_id=h.plan.turn_id, scope=h.plan.scope,
        plan_digest=h.plan.fingerprint(), tool_id="monitoring.collect", origin="internal",
        arguments=JsonObject.from_value("monitoring.args/v1", {"target": "A"}))
    tool = ActionToolRequest(action=action, path=("collect",), invocation=call,
                            target_ids=h.plan.steps[0].target_ids, requirement_ids=h.plan.steps[0].requirement_ids)
    value = JsonObject.from_value("monitoring.status/v1", {"status": "UP"})
    write = ArtifactWrite(scope=h.plan.scope, operation_key="raw:fixture", data_type="tool_raw", payload=value)
    ref = h.artifacts.put(write)
    tool_result = ActionToolResult(request_digest=tool.fingerprint(), value=value, output_ref=ref,
        envelope=ToolResult(invocation_id=call.invocation_id, turn_id=call.turn_id, scope=call.scope,
                            status="ok", raw_refs=(ref,)))
    receipt = ActionReceipt(turn_id=h.plan.turn_id, scope=h.plan.scope, plan_digest=h.plan.fingerprint(),
        step_id=action.step_id, action_id=h.plan.steps[0].binding_id, status="completed", output_ref=ref,
        records=(ActionStepRecord(path=("collect",), kind="collector", binding_id="monitoring.state_collector",
            input_digest=call.arguments.fingerprint(), status="completed", output_ref=ref, raw_refs=(ref,)),))
    receipt_ref = h.artifacts.put(ArtifactWrite(scope=h.plan.scope, operation_key="receipt:fixture",
        data_type="action_execution", payload=JsonObject.from_value(receipt.schema_id, receipt.model_dump(mode="json"))))
    result = ActionRunResult(request_digest=action.fingerprint(), receipt=receipt, receipt_ref=receipt_ref,
        step=StepOutcome(step_id=action.step_id, status="completed", raw_refs=(receipt_ref, ref)))
    return h.policy, acquire, acquired, write, action, tool, tool_result, receipt, result
