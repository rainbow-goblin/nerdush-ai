from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from nerdush.app.archive_search import ArchiveSearch
from tests.redis_support import redis_backend
from tests.knowledge.fixtures import hybrid_policy, Embeddings
from tests.memory.fixtures import services, commit_input
from tests.planning.fixtures import fixture as planning_fixture


class ArchiveSearchTests(IsolatedAsyncioTestCase):
    async def test_hnsw_recalls_raw_archive_without_rewriting_frozen_prefix(self):
        with TemporaryDirectory() as directory:
            h = services(directory)
            embeddings = Embeddings()
            h.memory.archive_search = ArchiveSearch(redis_backend(Path(directory)), policy=hybrid_policy(),
                embeddings=embeddings, clock=lambda: h.now[0])
            commit, context = await commit_input(h, text='disk replacement')
            await h.memory.commit(commit, context=context)
            snapshot = await h.memory.load(h.f.scope)
            rolled = await h.memory.rollover(h.f.scope, expected=snapshot.fingerprint(), operation_key='rollover')
            completed = await h.memory.run_archive_job(h.f.scope)
            self.assertEqual(completed.status, 'done')
            grant = planning_fixture().authority.model_copy(update={'scope':h.f.scope, 'permission_ids':('knowledge.read',)})
            recalled = await h.memory.automatic_recall(rolled, 'storage', grant)
            self.assertEqual(len(recalled.retrieved_segments), 1)
            self.assertEqual(recalled.stable_catalog, rolled.stable_catalog)
            self.assertEqual(recalled.turns, rolled.turns)
            raw = await h.memory.read(h.f.scope, recalled.retrieved_segments[0])
            self.assertIn('disk replacement', raw.encoded)
            other = h.f.scope.model_copy(update={'session_id':'private-other-session'})
            empty = await h.memory.open(other)
            denied = await h.memory.automatic_recall(empty, 'storage', grant.model_copy(update={'scope':other}))
            self.assertFalse(denied.retrieved_segments)
