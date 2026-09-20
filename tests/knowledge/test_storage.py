from tests.redis_support import redis_backend
import asyncio
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from nerdush.app.knowledge import prepare_knowledge
from nerdush.contracts.knowledge import DocumentAccess
from nerdush.knowledge.search import KnowledgeSearch
from nerdush.knowledge.store import KnowledgeConflict, RedisKnowledgeStore
from tests.contracts.fixtures import NOW
from tests.knowledge.fixtures import document, fixture, policy


class StorageTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = fixture(self.temp.name)

    async def publish(self, **changes):
        return await self.h.knowledge.indexer.publish(document(self.h, **changes), expected_revision=None)

    async def test_reopen_preserves_full_unicode_text_and_versions(self):
        h = self.h
        text = "ZFS\nשלום\nПривет\nOlá\nEspañol😀 " * 1000
        first = await self.publish(text=text)
        self.assertEqual(first.document.text, text)
        rebuilt = first.chunks[0].text
        end = first.chunks[0].end
        for chunk in first.chunks[1:]:
            rebuilt += chunk.text[end-chunk.start:]
            end = chunk.end
        self.assertEqual(rebuilt, text)
        second_doc = first.document.model_copy(update={"revision": "2", "text": "New ZFS instructions"})
        second = await h.knowledge.indexer.publish(second_doc, expected_revision="1")
        backend = self.h.knowledge.store.backend
        store = RedisKnowledgeStore(backend, search=KnowledgeSearch(backend, policy()))
        current, _ = await store.snapshot(h.authority, "monitoring.runbooks")
        self.assertEqual(current, (second,))
        self.assertEqual(await store.read_revision(h.authority, "monitoring.runbooks", first.document.document_id, "1"), first)

    async def test_publication_replay_and_conflicting_revision(self):
        first = await self.publish()
        self.assertEqual(await self.h.knowledge.store.publish(first, expected_revision=None), first)
        with self.assertRaisesRegex(KnowledgeConflict, "revision_conflict"):
            await self.h.knowledge.indexer.publish(first.document.model_copy(update={"text": "Different"}), expected_revision="1")
        second = first.document.model_copy(update={"revision": "2", "text": "New ZFS"})
        with self.assertRaisesRegex(KnowledgeConflict, "head_conflict"):
            await self.h.knowledge.indexer.publish(second, expected_revision="wrong")
        self.assertEqual((await self.h.knowledge.store.snapshot(self.h.authority, "monitoring.runbooks"))[0], (first,))

    async def test_concurrent_updates_have_one_cas_winner(self):
        first = await self.publish()
        async def update(n):
            other = prepare_knowledge(storage=redis_backend(Path(self.temp.name)), policy=policy(), clock=lambda: NOW)
            return await other.indexer.publish(first.document.model_copy(update={"revision": str(n)}), expected_revision="1")
        results = await asyncio.gather(update(2), update(3), return_exceptions=True)
        self.assertEqual(sum(isinstance(r, KnowledgeConflict) for r in results), 1)
        self.assertEqual(len((await self.h.knowledge.store.snapshot(self.h.authority, "monitoring.runbooks"))[0]), 1)

    async def test_withdrawal_blocks_search_and_old_revision_access(self):
        first = await self.publish()
        await self.h.knowledge.indexer.publish(first.document.model_copy(update={"revision": "2", "status": "withdrawn"}), expected_revision="1")
        self.assertEqual((await self.h.knowledge.store.snapshot(self.h.authority, "monitoring.runbooks"))[0], ())
        with self.assertRaises(KeyError):
            await self.h.knowledge.store.read_revision(self.h.authority, "monitoring.runbooks", first.document.document_id, "1")
        with self.assertRaisesRegex(KnowledgeConflict, "superseded"):
            await self.h.knowledge.store.publish(first, expected_revision=None)

    async def test_current_acl_also_protects_historical_versions(self):
        first = await self.publish()
        access = DocumentAccess(audience="actors", actor_ids=("another-actor",))
        await self.h.knowledge.indexer.publish(first.document.model_copy(update={"revision": "2", "access": access}), expected_revision="1")
        with self.assertRaises(KeyError):
            await self.h.knowledge.store.read_revision(self.h.authority, "monitoring.runbooks", first.document.document_id, "1")

    async def test_publishing_future_or_regressed_revisions_fails(self):
        first = await self.publish()
        with self.assertRaisesRegex(ValueError, "future"):
            await self.h.knowledge.indexer.publish(first.document.model_copy(update={"revision": "2", "checked_at": NOW+timedelta(seconds=1)}), expected_revision="1")
        with self.assertRaisesRegex(KnowledgeConflict, "time_regressed"):
            await self.h.knowledge.indexer.publish(first.document.model_copy(update={"revision": "2",
                "updated_at": NOW-timedelta(seconds=1), "checked_at": NOW-timedelta(seconds=1)}), expected_revision="1")

    async def test_corrupt_index_fails_closed(self):
        await self.publish()
        store = self.h.knowledge.store
        with store.backend.transaction() as db:
            doc = document(self.h)
            collection = ('revisions', doc.tenant_id, doc.source_id, doc.document_id)
            row = db.get(collection, doc.revision)
            row[1] = '0' * 64
            db.put(collection, doc.revision, row)
        result = await self.h.runtime.execute_round(self.h.request)
        self.assertFalse(result.result.context.knowledge.items)
        self.assertEqual(result.result.context.knowledge.status, "failed")

    async def test_explicit_paths_and_chunk_policy_are_required(self):
        with self.assertRaises(ValueError):
            prepare_knowledge(storage=redis_backend(Path("relative")), policy=policy(), clock=lambda: NOW)
        with self.assertRaises(ValueError):
            policy(chunk_chars=10, chunk_overlap_chars=10)
