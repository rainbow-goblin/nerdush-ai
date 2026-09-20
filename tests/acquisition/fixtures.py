"""Real V2 services with controlled source and current-authority adapters."""
from tests.redis_support import redis_backend

import asyncio
from datetime import timedelta
from pathlib import Path

from nerdush.app.acquisition import prepare_acquisition
from nerdush.app.configuration import read_configuration
from nerdush.app.engines import prepare_engines
from nerdush.capabilities.registration import HandlerBinding, SchemaBinding
from nerdush.contracts.acquisition import PageMergeBinding, SourceFact, SourcePage
from nerdush.contracts.base import FrozenValue, JsonObject
from nerdush.contracts.catalog_resources import FunctionSpec, HandlerSpec
from tests.catalog.fixtures import Status
from tests.contracts.fixtures import NOW
from tests.engines.fixtures import fixture as engine_fixture, rebuild


class PageValues(FrozenValue):
    pages: tuple[Status, ...]


class Source:
    def __init__(self):
        self.calls, self.hook, self.delay = [], None, 0
        self.active, self.peak, self.cancelled = 0, 0, 0

    async def __call__(self, request):
        self.calls.append(request)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            value = JsonObject.from_value("monitoring.status/v1", {"status": "UP:" + request.invocation.arguments.unpack()["target"]})
            page = SourcePage(request_digest=request.fingerprint(), status="ok", value=value,
                facts=tuple(SourceFact(key=r.key, status="present", value=value, observed_at=NOW,
                    fresh_until=NOW + timedelta(seconds=60)) for r in request.requirements))
            if self.hook:
                result = self.hook(request, page)
                return await result if hasattr(result, "__await__") else result
            return page
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.active -= 1


class Authority:
    def __init__(self, grant):
        self.grant, self.hook, self.calls = grant, None, 0

    async def current(self, scope, actor_id):
        self.calls += 1
        return self.hook(self.grant) if self.hook else self.grant


def wire(h, directory):
    h.current = Authority(h.authority)
    h.services = prepare_acquisition(h.catalog, storage=redis_backend(Path(directory)), authority=h.current,
        policy=h.acquisition_policy, clock=lambda: h.now[0])
    h.runtime = prepare_engines(h.catalog, acquisition=h.services.broker, tools=h.services.tools,
        artifacts=h.services.artifacts, policy=h.policy, clock=lambda: h.now[0])
    h.f.catalog = h.catalog
    return h


def fixture(directory, engine="evidence_query", level=None):
    h = engine_fixture(engine, level)
    h.source, h.now = Source(), [NOW]
    merger = HandlerSpec(handler_id="monitoring.merge_handler", kind="function", input_schema="monitoring.pages/v1",
                         output_schema="monitoring.status/v1", revision="test-1")
    handlers = tuple(HandlerBinding(b.spec, h.source) if b.spec.kind == "tool" else b for b in h.f.registration.handlers)
    handlers += (HandlerBinding(merger, lambda value: Status(status="|".join(p.status for p in value.pages))),)
    schemas = (*h.f.registration.schemas, SchemaBinding("monitoring.pages/v1", PageValues))
    resources = h.f.registration.resources.model_copy(update={"schemas": (), "handlers": (),
        "functions": (*h.f.registration.resources.functions, FunctionSpec(function_id="monitoring.merge",
            kind="reducer", handler_id=merger.handler_id, input_schema=merger.input_schema, output_schema=merger.output_schema))})
    rebuild(h, resources=resources, handlers=handlers, schemas=schemas)
    h.acquisition_policy = read_configuration(Path(__file__).resolve().parents[2] / "sources/config.yml").acquisition
    h.acquisition_policy = h.acquisition_policy.model_copy(update={"page_mergers": (
        PageMergeBinding(tool_id="monitoring.collect", function_id="monitoring.merge"),
        PageMergeBinding(tool_id="monitoring.collect_fleet", function_id="monitoring.merge"))})
    return wire(h, directory)


def acquisition_roots():
    from nerdush.contracts.acquisition import (CollectionReceipt, EvidenceIndex, EvidenceProjection,
        SourcePageRequest, ToolExecutionRequest, ToolExecutionResult)
    from nerdush.contracts.engines import ArtifactWrite
    from nerdush.contracts.execution import ToolInvocation, ToolResult
    from nerdush.contracts.evidence import EvidenceObservation
    h = engine_fixture()
    step = h.plan.steps[0]
    call = ToolInvocation(invocation_id="source:fixture", turn_id=h.plan.turn_id, scope=h.plan.scope,
        plan_digest=h.plan.fingerprint(), tool_id=step.binding_id, origin="internal", arguments=step.arguments)
    request = ToolExecutionRequest(execution=h.request, invocation=call, target_ids=step.target_ids,
                                   requirement_ids=step.requirement_ids)
    requirements = tuple(r for r in h.plan.evidence if r.requirement_id in step.requirement_ids)
    source = SourcePageRequest(invocation=call, targets=tuple(t for t in h.plan.targets if t.target_id in step.target_ids),
        requirements=requirements, deadline_at=h.request.deadline_at)
    value = JsonObject.from_value("monitoring.status/v1", {"status": "UP"})
    ref = h.artifacts.put(ArtifactWrite(scope=h.plan.scope, operation_key="root:fixture", data_type="tool_raw", payload=value))
    page = SourcePage(request_digest=source.fingerprint(), status="ok", value=value,
                     facts=tuple(SourceFact(key=r.key, status="present", value=value, observed_at=NOW) for r in requirements))
    receipt = CollectionReceipt(scope=h.plan.scope, invocation_id=call.invocation_id, tool_id=call.tool_id,
        input_digest=call.arguments.fingerprint(), complete=True, pages=(ref,))
    projection = EvidenceProjection(scope=h.plan.scope, requirement_id=requirements[0].requirement_id,
        key=requirements[0].key, raw_refs=(ref,), fragments=(value,), complete=True)
    index = EvidenceIndex(scope=h.plan.scope, collection=ref, projections=(ref,), output=ref)
    result = ToolExecutionResult(request_digest=request.fingerprint(), value=value, output_ref=ref,
        envelope=ToolResult(invocation_id=call.invocation_id, turn_id=call.turn_id, scope=call.scope,
            status="ok", raw_refs=(ref,)), observations=tuple(EvidenceObservation(requirement_id=r.requirement_id,
            key=r.key, source=call.tool_id, status="present", observed_at=NOW, raw=ref) for r in requirements))
    policy = read_configuration(Path(__file__).resolve().parents[2] / "sources/config.yml").acquisition
    return policy, receipt, index, projection, page, source, request, result
