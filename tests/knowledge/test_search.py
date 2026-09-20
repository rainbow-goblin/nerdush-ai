from tests.redis_support import redis_backend
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from nerdush.app.knowledge import prepare_knowledge
from nerdush.contracts.knowledge import DocumentAccess, EmbeddingProfile, KnowledgePassage
from tests.contracts.fixtures import NOW
from tests.engines.fixtures import replan
from tests.knowledge.fixtures import document, Embeddings, fixture, hybrid_policy, policy


class SearchTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = fixture(self.temp.name)

    async def publish(self, **changes):
        return await self.h.knowledge.indexer.publish(document(self.h, **changes), expected_revision=None)

    async def result(self):
        return (await self.h.runtime.execute_round(self.h.request)).result

    async def test_registered_source_returns_exact_versioned_citations(self):
        indexed = await self.publish()
        result = await self.result()
        self.assertEqual(result.status, "completed")
        item, = result.context.knowledge.items
        value = await self.h.services.artifacts.read(result.scope, item.reference)
        passage = KnowledgePassage.model_validate_json(value.encoded)
        self.assertEqual(passage.document_digest, indexed.document.fingerprint())
        self.assertEqual((passage.revision, passage.uri, passage.text), ("1", indexed.document.uri, indexed.document.text))
        self.assertEqual(item.excerpt, passage.text)
        self.assertEqual(item.trust, "untrusted_data")
        self.assertFalse(self.h.source.calls)

    async def test_denied_documents_never_affect_ranking_or_corpus_statistics(self):
        await self.publish()
        before = (await self.result()).context.knowledge.items
        await self.publish(document_id="secret", text="ZFS recovery " * 100,
            access=DocumentAccess(audience="actors", actor_ids=("not-this-actor",)))
        await self.publish(document_id="permission", access=DocumentAccess(audience="collection", permission_ids=("not-granted",)))
        await self.publish(document_id="thread", access=DocumentAccess(audience="collection", thread_ids=("other-thread",)))
        await self.publish(document_id="session", access=DocumentAccess(audience="collection", session_ids=("other-session",)))
        await self.publish(document_id="target", access=DocumentAccess(audience="collection", target_ids=("host:secret",)))
        await self.publish(document_id="tenant", tenant_id="another-tenant")
        await self.publish(document_id="source", source_id="another-source")
        after = (await self.result()).context.knowledge.items
        self.assertEqual(before, after)

    async def test_actor_access_and_document_permissions_intersect(self):
        await self.publish(access=DocumentAccess(audience="actors", actor_ids=(self.h.turn.actor_id,),
            permission_ids=("monitoring.knowledge",)))
        self.assertEqual(len((await self.result()).context.knowledge.items), 1)

    async def test_empty_results_are_successful_search_but_not_required_knowledge(self):
        result = await self.result()
        self.assertEqual((result.status, result.context.knowledge.status), ("completed", "completed"))
        self.h = fixture(self.temp.name, mode="required")
        result = await self.result()
        self.assertEqual(result.status, "failed")
        self.assertIn("required_knowledge_incomplete", [p.code for p in result.problems])

    async def test_no_hidden_top_k_document_or_text_cap(self):
        for index in range(137):
            await self.publish(document_id=f"doc:{index:03}", text="ZFS recovery full row " + str(index))
        result = await self.result()
        self.assertEqual(len(result.context.knowledge.items), 137)
        # Complete long documents are indexed and all matching chunks can be returned.
        large = await self.publish(document_id="large", text="ZFS recovery " * 1000)
        result = await self.result()
        self.assertEqual(len(result.context.knowledge.items), 137 + len(large.chunks))

    async def test_unicode_retrieval_for_each_supported_language(self):
        cases = (("en", "storage"), ("ru", "хранилище"), ("he", "אחסון"), ("es", "almacenamiento"), ("pt", "armazenamento"))
        for language, query in cases:
            await self.publish(document_id=language, title=query, text=query + " exact content", language=language)
        for language, query in cases:
            with self.subTest(language=language):
                replan(self.h, intent=self.h.intent.model_copy(update={"objective": query}))
                result = await self.result()
                self.assertEqual(len(result.context.knowledge.items), 1)
                self.assertIn(query, result.context.knowledge.items[0].excerpt)

    async def test_only_latest_revision_is_searched(self):
        first = await self.publish(text="ZFS recovery obsolete")
        await self.h.knowledge.indexer.publish(first.document.model_copy(update={"revision": "2", "text": "ZFS recovery current"}), expected_revision="1")
        result = await self.result()
        self.assertEqual([i.excerpt for i in result.context.knowledge.items], ["ZFS recovery current"])

    async def test_expired_matches_report_stale_without_exposing_the_text(self):
        await self.publish(document_id="old", updated_at=NOW-timedelta(days=2), checked_at=NOW-timedelta(days=2), text="ZFS recovery expired-only-secret")
        result = await self.result()
        self.assertEqual(result.context.knowledge.status, "failed")
        self.assertEqual(result.context.knowledge.problems[0].code, "knowledge_stale")
        self.assertNotIn("expired-only-secret", result.canonical_json())
        await self.publish()
        result = await self.result()
        self.assertEqual(result.context.knowledge.status, "partial")
        self.assertEqual(len(result.context.knowledge.items), 1)

    async def test_unverified_text_does_not_fulfil_required_knowledge(self):
        self.h = fixture(self.temp.name, mode="required")
        await self.publish(authority="unverified")
        result = await self.result()
        self.assertEqual(result.context.knowledge.items[0].authority, "unverified")
        self.assertEqual(result.status, "failed")

    async def test_style_history_and_documentation_are_separate(self):
        self.h = fixture(self.temp.name, sources=(("runbooks", "documentation"), ("incidents", "historical_record"), ("style", "style_only")))
        for source, authority in (("runbooks", "documentation"), ("incidents", "historical_record"), ("style", "style_only")):
            await self.publish(source_id=source, authority=authority)
        result = await self.result()
        self.assertEqual({i.authority for i in result.context.knowledge.items}, {"documentation", "historical_record"})
        self.assertEqual(len(result.context.style), 1)
        self.assertFalse(result.context.live.observations)
        self.assertEqual(result.context.memory, self.h.request.memory)

    async def test_hybrid_search_uses_explicit_vectors_and_no_lexical_fallback(self):
        embeddings = Embeddings()
        self.h = fixture(self.temp.name, runtime_policy=hybrid_policy(), embeddings=embeddings)
        await self.publish(title="Procedure", text="disk replacement")
        replan(self.h, intent=self.h.intent.model_copy(update={"objective": "storage"}))
        result = await self.result()
        self.assertEqual(len(result.context.knowledge.items), 1)
        self.assertEqual(len(embeddings.calls), 2)
        embeddings.hook = lambda *_: ()
        result = await self.result()
        self.assertEqual(result.context.knowledge.status, "failed")
        self.assertFalse(result.context.knowledge.items)

    async def test_missing_provider_profile_drift_and_bad_vectors_fail_explicitly(self):
        with self.assertRaisesRegex(ValueError, "explicit_embedding"):
            prepare_knowledge(storage=redis_backend(Path(self.temp.name)), policy=hybrid_policy(), clock=lambda: NOW)
        embeddings = Embeddings()
        self.h = fixture(self.temp.name, runtime_policy=hybrid_policy(), embeddings=embeddings)
        await self.publish()
        self.h.knowledge.source.policy = hybrid_policy().model_copy(update={"search": hybrid_policy().search.model_copy(update={
            "embedding": EmbeddingProfile(profile_id="controlled", revision="2", dimensions=3)})})
        result = await self.result()
        self.assertEqual(result.context.knowledge.problems[0].code, "knowledge_embedding_profile_mismatch")
        self.assertEqual(len(embeddings.calls), 1)
        for bad in (((0.0, 0.0, 0.0),), ((float("nan"), 0.0, 0.0),), ((1.0, 0.0),)):
            embeddings.hook = lambda *_, value=bad: value
            with self.assertRaises(ValueError):
                await self.h.knowledge.indexer.publish(document(self.h, document_id="bad"), expected_revision=None)

    async def test_embedding_batch_size_does_not_limit_indexed_chunks(self):
        embeddings = Embeddings()
        self.h = fixture(self.temp.name, runtime_policy=hybrid_policy(chunk_chars=40, chunk_overlap_chars=0, embedding_batch_size=2), embeddings=embeddings)
        indexed = await self.publish(text="disk " * 100)
        self.assertEqual(len(indexed.chunks), 13)
        self.assertEqual(sum(len(texts) for _, texts in embeddings.calls), 13)
        self.assertTrue(all(len(texts) <= 2 for _, texts in embeddings.calls))

    async def test_published_revision_replay_does_not_call_embeddings_again(self):
        embeddings = Embeddings()
        self.h = fixture(self.temp.name, runtime_policy=hybrid_policy(), embeddings=embeddings)
        first = await self.publish()
        def forbidden(*_):
            raise AssertionError("already indexed revision must not be embedded again")
        embeddings.hook = forbidden
        replay = await self.h.knowledge.indexer.publish(first.document, expected_revision=None)
        self.assertEqual(replay, first)
        self.assertEqual(len(embeddings.calls), 1)
