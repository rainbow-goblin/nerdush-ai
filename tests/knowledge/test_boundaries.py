import asyncio
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from nerdush.contracts.acquisition import SourcePage
from nerdush.contracts.base import JsonObject
from nerdush.contracts.identity import Problem
from nerdush.contracts.knowledge import DocumentAccess
from nerdush.contracts.knowledge import KnowledgeSearchResult
from nerdush.knowledge.source import LocalKnowledgeSource
from tests.contracts.fixtures import NOW
from tests.knowledge.fixtures import document, Embeddings, fixture, hybrid_policy


class BoundaryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = fixture(self.temp.name)

    async def result(self):
        return (await self.h.runtime.execute_round(self.h.request)).result

    async def test_disabled_rag_never_touches_the_source(self):
        self.h = fixture(self.temp.name, mode="disabled")
        async def forbidden(*args):
            raise AssertionError("unplanned source access")
        self.h.knowledge.store.snapshot = forbidden
        result = await self.result()
        self.assertEqual(result.context.knowledge.status, "disabled")

    async def test_unplanned_direct_service_call_is_denied(self):
        request = self.h.plan.retrievals[0]
        changed = request.model_copy(update={"arguments": JsonObject.from_value(request.arguments.schema_ref, {"query": "secret"})})
        result = await self.h.retrieval.retrieve(self.h.request, changed)
        self.assertEqual(result.knowledge.problems[0].code, "unplanned_knowledge_retrieval")

    async def test_revoked_collection_permission_blocks_source_and_embeddings(self):
        embeddings = Embeddings()
        self.h = fixture(self.temp.name, runtime_policy=hybrid_policy(), embeddings=embeddings)
        await self.h.knowledge.indexer.publish(document(self.h), expected_revision=None)
        self.h.current.grant = self.h.authority.model_copy(update={"permission_ids": ()})
        result = await self.result()
        self.assertFalse(result.context.knowledge.items)
        self.assertEqual(len(embeddings.calls), 1)

    async def test_document_acl_revoked_while_embedding_is_in_flight(self):
        embeddings = Embeddings()
        self.h = fixture(self.temp.name, runtime_policy=hybrid_policy(), embeddings=embeddings)
        first = await self.h.knowledge.indexer.publish(document(self.h), expected_revision=None)
        async def revoke(profile, texts, vectors):
            embeddings.hook = None
            await self.h.knowledge.indexer.publish(first.document.model_copy(update={"revision": "2",
                "access": DocumentAccess(audience="actors", actor_ids=("other",))}), expected_revision="1")
            return vectors
        embeddings.hook = revoke
        result = await self.result()
        self.assertFalse(result.context.knowledge.items)
        self.assertEqual(result.context.knowledge.problems[0].code, "knowledge_index_changed")

    async def test_grant_revocation_after_search_or_during_retention_does_not_escape(self):
        await self.h.knowledge.indexer.publish(document(self.h), expected_revision=None)
        retain = self.h.services.artifacts.retain
        async def revoke(write):
            result = await retain(write)
            self.h.current.grant = self.h.authority.model_copy(update={"permission_ids": ()})
            return result
        self.h.services.artifacts.retain = revoke
        result = await self.result()
        self.assertEqual(result.context.knowledge.status, "failed")
        self.assertFalse(result.context.knowledge.items)

    async def test_document_update_during_retention_invalidates_results(self):
        first = await self.h.knowledge.indexer.publish(document(self.h), expected_revision=None)
        retain = self.h.services.artifacts.retain
        async def replace(write):
            result = await retain(write)
            await self.h.knowledge.indexer.publish(first.document.model_copy(update={"revision": "2", "status": "withdrawn"}), expected_revision="1")
            return result
        self.h.services.artifacts.retain = replace
        result = await self.result()
        self.assertEqual(result.context.knowledge.problems[0].code, "knowledge_index_changed")
        self.assertFalse(result.context.knowledge.items)

    async def test_freshness_rechecked_after_retention(self):
        await self.h.knowledge.indexer.publish(document(self.h, expires_at=NOW+timedelta(seconds=1)), expected_revision=None)
        retain = self.h.services.artifacts.retain
        async def late(write):
            result = await retain(write)
            self.h.now[0] = NOW+timedelta(seconds=2)
            return result
        self.h.services.artifacts.retain = late
        result = await self.result()
        self.assertEqual(result.context.knowledge.problems[0].code, "knowledge_became_stale")
        self.assertFalse(result.context.knowledge.items)

    async def test_historical_knowledge_cannot_fill_failed_live_evidence(self):
        self.h = fixture(self.temp.name, engine="evidence_query", sources=(("incidents", "historical_record"),))
        await self.h.knowledge.indexer.publish(document(self.h, source_id="incidents", authority="historical_record"), expected_revision=None)
        self.h.source.hook = lambda call, page: SourcePage(request_digest=call.fingerprint(), status="error",
            problem=Problem(code="offline", message="Unavailable"))
        result = await self.result()
        self.assertEqual(len(result.context.knowledge.items), 1)
        self.assertFalse(result.context.live.complete)
        self.assertEqual(result.status, "failed")

    async def test_false_authority_in_document_is_rejected(self):
        await self.h.knowledge.indexer.publish(document(self.h, authority="historical_record"), expected_revision=None)
        result = await self.result()
        self.assertEqual(result.context.knowledge.problems[0].code, "knowledge_document_authority_mismatch")

    async def test_cancellation_propagates_through_broker_and_embedding(self):
        embeddings = Embeddings()
        self.h = fixture(self.temp.name, runtime_policy=hybrid_policy(), embeddings=embeddings)
        await self.h.knowledge.indexer.publish(document(self.h), expected_revision=None)
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def waiting(*_):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        embeddings.hook = waiting
        from nerdush.contracts.engines import AcquisitionRequest
        task = asyncio.create_task(self.h.services.broker.acquire(AcquisitionRequest(execution=self.h.request,
            retrieval_ids=tuple(r.request_id for r in self.h.plan.retrievals))))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(cancelled.is_set())

    async def test_source_exception_hides_private_details(self):
        async def fail(*_):
            raise RuntimeError("password=private")
        self.h.knowledge.store.snapshot = fail
        result = await self.result()
        self.assertEqual(result.context.knowledge.status, "failed")
        self.assertNotIn("private", result.canonical_json())

    async def test_retries_only_known_declared_source_failures(self):
        await self.h.knowledge.indexer.publish(document(self.h), expected_revision=None)
        calls = []
        original = LocalKnowledgeSource.__call__
        async def transient(source, request):
            calls.append(request)
            if len(calls) == 1:
                _, snapshot = await source.store.snapshot(request.grant, request.source_id)
                return KnowledgeSearchResult(request_digest=request.fingerprint(), index_digest=snapshot, status="failed",
                    problems=(Problem(code="source_timeout", message="Temporary", retryable=True),))
            return await original(source, request)
        with patch.object(LocalKnowledgeSource, "__call__", transient):
            result = await self.result()
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(result.context.knowledge.items), 1)

    async def test_mismatched_result_and_forged_passage_are_rejected(self):
        await self.h.knowledge.indexer.publish(document(self.h), expected_revision=None)
        original = LocalKnowledgeSource.__call__
        for change in ("request", "passage"):
            async def altered(source, request):
                value = await original(source, request)
                if change == "request":
                    return value.model_copy(update={"request_digest": "0"*64})
                p = value.passages[0]
                text = "Forged content"
                return value.model_copy(update={"passages": (p.model_copy(update={"text": text, "end": p.start+len(text)}),)})
            with patch.object(LocalKnowledgeSource, "__call__", altered):
                result = await self.result()
            self.assertEqual(result.context.knowledge.status, "failed")
            self.assertFalse(result.context.knowledge.items)
