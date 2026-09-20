"""Failure/permission boundaries and optional retrieval integration."""
from tests.redis_support import redis_backend

import asyncio
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
import tempfile
from unittest import IsolatedAsyncioTestCase

from nerdush.app.acquisition import prepare_acquisition
from nerdush.contracts.acquisition import RetrievalResult, SourcePage, ToolExecutionRequest
from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.context import KnowledgeBundle, KnowledgeItem, StyleExample
from nerdush.contracts.engine_checks import EngineViolation
from nerdush.contracts.engines import ArtifactWrite, RetrievedStyle
from nerdush.contracts.execution import ToolInvocation
from nerdush.contracts.identity import Problem
from nerdush.contracts.policy import KnowledgePolicy
from nerdush.tools.journal import OperationConflict, RedisOperationJournal
from tests.acquisition.fixtures import fixture, wire
from tests.contracts.fixtures import NOW
from tests.engines.fixtures import replan, rebuild
from tests.planning.fixtures import with_engine_policy


def tool_request(h, identifier="test:tool"):
    step = h.plan.steps[0]
    call = ToolInvocation(invocation_id=identifier, turn_id=h.plan.turn_id, scope=h.plan.scope,
        plan_digest=h.plan.fingerprint(), tool_id=step.binding_id, origin="internal", arguments=step.arguments)
    return ToolExecutionRequest(execution=h.request, invocation=call, target_ids=step.target_ids,
                               requirement_ids=step.requirement_ids)


class Retrieval:
    def __init__(self, artifacts):
        self.artifacts, self.calls, self.hook = artifacts, [], None

    async def retrieve(self, execution, request):
        self.calls.append(request)
        ref = await self.artifacts.retain(ArtifactWrite(scope=execution.plan.scope,
            operation_key="rag:" + request.request_id, data_type="knowledge",
            payload=JsonObject.from_value("monitoring.document/v1", {"excerpt": "Historical report"})))
        style = request.authority == "style_only"
        result = RetrievalResult(request_digest=digest([execution.fingerprint(), request.fingerprint()]),
            knowledge=KnowledgeBundle(scope=execution.plan.scope, status="completed", requested_sources=(request.source_id,),
                items=() if style else (KnowledgeItem(item_id="doc:1", source=request.source_id,
                    authority=request.authority, reference=ref, retrieved_at=NOW, excerpt="Historical report"),)),
            style=(RetrievedStyle(source_id=request.source_id, example=StyleExample(reference=ref, text="Concise style")),) if style else ())
        return self.hook(result) if self.hook else result


class BoundaryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = fixture(self.temp.name)

    def knowledge(self, required=False, engine="evidence_query"):
        h = self.h
        intent = h.intent.model_copy(update={"kind": "conversation", "targets": ()}) if engine == "conversation" else h.intent
        policy = with_engine_policy(h.f.policy, engine, knowledge=KnowledgePolicy(
            mode="required" if required else "optional", sources=("monitoring.runbooks",)))
        replan(h, intent=intent, policy=policy)
        wire(h, self.temp.name)
        retrieval = Retrieval(h.services.artifacts)
        h.services.broker.retrieval = retrieval
        return retrieval

    async def result(self):
        return (await self.h.runtime.execute_round(self.h.request)).result

    async def test_knowledge_is_explicit_and_never_substitutes_for_live_evidence(self):
        retrieval = self.knowledge(required=True)
        self.h.source.hook = lambda c,p: SourcePage(request_digest=c.fingerprint(), status="error",
            problem=Problem(code="unavailable", message="Unavailable"))
        result = await self.result()
        self.assertEqual(result.context.knowledge.status, "completed")
        self.assertEqual(len(retrieval.calls), 1)
        self.assertFalse(result.context.live.complete)
        self.assertEqual(result.status, "failed")

    async def test_conversation_can_retrieve_documentation_without_live_tools(self):
        retrieval = self.knowledge(engine="conversation")
        result = await self.result()
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(retrieval.calls), 1)
        self.assertFalse(self.h.source.calls)
        self.assertEqual(result.context.memory, self.h.request.memory)

    async def test_missing_optional_retrieval_is_disclosed(self):
        self.knowledge()
        self.h.services.broker.retrieval = None
        result = await self.result()
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.context.knowledge.status, "failed")
        self.assertEqual(result.context.knowledge.problems[0].code, "retrieval_adapter_not_configured")

    async def test_required_knowledge_failure_blocks_completion(self):
        self.knowledge(required=True)
        self.h.services.broker.retrieval = None
        self.assertEqual((await self.result()).status, "failed")

    async def test_unretained_knowledge_reference_is_rejected(self):
        retrieval = self.knowledge(required=True)
        retrieval.hook = lambda r: r.model_copy(update={"knowledge": r.knowledge.model_copy(update={"items": (
            r.knowledge.items[0].model_copy(update={"reference": r.knowledge.items[0].reference.model_copy(update={"artifact_id": "missing"})}),)})})
        result = await self.result()
        self.assertEqual(result.context.knowledge.status, "failed")
        self.assertFalse(result.context.knowledge.items)

    async def test_style_only_retrieval_stays_outside_knowledge_and_live_evidence(self):
        resources = self.h.f.registration.resources
        rebuild(self.h, resources=resources.model_copy(update={"schemas": (), "handlers": (), "rag_collections": tuple(
            r.model_copy(update={"authority": "style_only"}) for r in resources.rag_collections)}))
        self.knowledge(engine="conversation")
        result = await self.result()
        self.assertEqual(result.status, "completed")
        self.assertFalse(result.context.knowledge.items)
        self.assertFalse(result.context.live.observations)
        self.assertEqual(len(result.context.style), 1)

    async def test_unknown_retry_code_and_partial_payload_are_not_retried(self):
        self.h.source.hook = lambda c,p: p.model_copy(update={"status": "partial", "problem": Problem(
            code="source_timeout", message="Incomplete result", retryable=True)})
        await self.result()
        self.assertEqual(len(self.h.source.calls), 2)

    async def test_wrong_page_binding_is_rejected(self):
        self.h.source.hook = lambda c,p: p.model_copy(update={"request_digest": "0"*64})
        result = await self.result()
        self.assertTrue(all(s.problem.code == "source_page_request_changed" for s in result.steps))

    async def test_wrong_projection_schema_is_rejected(self):
        self.h.source.hook = lambda c,p: p.model_copy(update={"facts": tuple(f.model_copy(update={"value":
            JsonObject.from_value("monitoring.document/v1", {"excerpt": "wrong type"})}) for f in p.facts)})
        result = await self.result()
        self.assertTrue(all(s.problem.code == "source_projection_schema_changed" for s in result.steps))

    async def test_paginated_tool_without_declared_merger_does_not_invent_output(self):
        self.h.acquisition_policy = self.h.acquisition_policy.model_copy(update={"page_mergers": ()})
        wire(self.h, self.temp.name)
        self.h.source.hook = lambda c,p: p.model_copy(update={"next_cursor": "next" if c.cursor is None else None})
        result = await self.result()
        self.assertEqual(result.status, "failed")
        self.assertTrue(all(s.problem.code == "source_page_merge_failed" for s in result.steps))
        self.assertTrue(all(sum(r.data_type == "source_page" for r in s.raw_refs) == 2 for s in result.steps))

    async def test_deadline_includes_waiting_for_resources(self):
        request = tool_request(self.h)
        self.h.source.delay = 10
        task = asyncio.create_task(self.h.services.tools.invoke(request))
        while not self.h.source.calls:
            await asyncio.sleep(.005)
        short = request.model_copy(update={"execution": request.execution.model_copy(update={
            "operation_key": "short", "deadline_at": NOW + timedelta(milliseconds=20)}),
            "invocation": request.invocation.model_copy(update={"invocation_id": "short"})})
        with self.assertRaises(TimeoutError):
            await self.h.services.tools.invoke(short)
        self.assertEqual(len(self.h.source.calls), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.h.services.tools.scheduler._targets)

    async def test_retention_failure_cannot_return_a_successful_observation(self):
        async def fail(write):
            raise OSError("private storage path")
        self.h.services.artifacts.retain = fail
        result = await self.result()
        self.assertFalse(result.context.live.complete)
        self.assertNotIn("private storage", result.canonical_json())
        self.assertFalse(any(o.raw for o in result.context.live.observations))

    async def test_atomic_claim_blocks_duplicate_execution_across_journal_instances(self):
        request = tool_request(self.h)
        other = RedisOperationJournal(self.h.services.journal.backend)
        results = await asyncio.gather(self.h.services.journal.claim(request, mutation=False), other.claim(request, mutation=False), return_exceptions=True)
        self.assertEqual(sum(r is None for r in results), 1)
        error = next(r for r in results if r is not None)
        self.assertIsInstance(error, OperationConflict)
        self.assertIn("requires_reconciliation", str(error))

    async def test_changed_arguments_cannot_reuse_an_operation_key(self):
        request = tool_request(self.h)
        await self.h.services.journal.claim(request, mutation=False)
        changed = request.model_copy(update={"execution": request.execution.model_copy(update={"operation_key": "different"})})
        with self.assertRaisesRegex(OperationConflict, "operation_conflict"):
            await self.h.services.journal.claim(changed, mutation=False)

    async def test_tool_arguments_cannot_escape_their_declared_target(self):
        request = tool_request(self.h)
        changed = request.model_copy(update={"invocation": request.invocation.model_copy(update={"arguments":
            JsonObject.from_value("monitoring.args/v1", {"target": "unauthorized"})})})
        with self.assertRaisesRegex(EngineViolation, "argument_target_changed"):
            await self.h.services.tools.invoke(changed)
        self.assertFalse(self.h.source.calls)
