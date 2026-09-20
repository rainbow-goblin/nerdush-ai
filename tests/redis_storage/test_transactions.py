import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from redis.exceptions import ConnectionError
from nerdush.storage.redis import StorageConflict
from tests.redis_support import redis_backend
from tests.transport.fixtures import harness, update
from tests.acquisition.fixtures import fixture
from tests.acquisition.test_boundaries import tool_request


class RedisTransactionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.backend = redis_backend(Path(self.temp.name))

    def test_failed_transaction_applies_no_partial_records(self):
        with self.assertRaisesRegex(ValueError, 'abort'):
            with self.backend.transaction() as tx:
                tx.insert('test', 'receipt', {'status': 'committed'})
                tx.insert('test', 'outbox', {'status': 'pending'})
                raise ValueError('abort')
        with self.backend.transaction() as tx:
            self.assertFalse(tx.values('test'))

    async def test_lost_exec_ack_leaves_claim_unknown_without_automatic_reexecution(self):
        h = fixture(self.temp.name)
        journal = h.services.journal
        request = tool_request(h)
        client = journal.backend.client
        original = client.pipeline
        calls = []
        def pipeline(*args, **kwargs):
            pipe = original(*args, **kwargs)
            execute = pipe.execute
            def lost(*args, **kwargs):
                result = execute(*args, **kwargs)
                calls.append(result)
                raise ConnectionError('synthetic lost acknowledgement')
            pipe.execute = lost
            return pipe
        with patch.object(client, 'pipeline', side_effect=pipeline):
            with self.assertRaises(ConnectionError):
                await journal.claim(request, mutation=False)
        self.assertEqual(len(calls), 1)
        with self.assertRaisesRegex(ValueError, 'requires_reconciliation'):
            await journal.claim(request, mutation=False)

    async def test_expired_poller_cannot_advance_cursor_or_release_successor(self):
        h = await harness(self.temp.name)
        store = h.transport.store
        key = store.backend.namespace + ':lease:poll'
        with store.backend.lease('poll', 60) as token:
            self.assertIsNotNone(token)
            store.backend.client.set(key, b'successor', ex=60)
            with self.assertRaisesRegex(StorageConflict, 'lease_lost'):
                store.advance_offset(0, 10, token)
            self.assertEqual(store.offset(), 0)
        self.assertEqual(store.backend.client.get(key), b'successor')

    def test_state_has_no_expiry_and_unrelated_records_survive(self):
        sibling = self.backend.child('legacy-fixture')
        with sibling.transaction() as tx:
            tx.insert('data', 'original', {'value': 'retain'})
        with self.backend.transaction() as tx:
            tx.insert('data', 'new', {'value': 'v2'})
        self.assertEqual(self.backend.client.ttl(self.backend.key('data')), -1)
        with sibling.transaction() as tx:
            self.assertEqual(tx.get('data', 'original'), {'value': 'retain'})

    async def test_slow_archive_indexing_renews_lease_without_repeating_work(self):
        import time
        from datetime import timedelta
        from types import SimpleNamespace
        from tests.memory.fixtures import services, policy, commit_input
        h = services(self.temp.name, config=policy(job_lease_seconds=1))
        start = time.monotonic()
        h.memory.clock = lambda: h.now[0] + timedelta(seconds=time.monotonic() - start)
        commit, context = await commit_input(h)
        await h.memory.commit(commit, context=context)
        snapshot = await h.memory.load(h.f.scope)
        await h.memory.rollover(h.f.scope, expected=snapshot.fingerprint(), operation_key='lease-test')
        calls = []
        async def slow_publish(reference, archive):
            calls.append(reference)
            await asyncio.sleep(1.2)
        h.memory.archive_search = SimpleNamespace(publish=slow_publish)
        done = await h.memory.run_archive_job(h.f.scope)
        self.assertEqual(done.status, 'done')
        self.assertEqual(done.attempts, 1)
        self.assertEqual(len(calls), 1)

    async def test_expired_archive_claim_cannot_renew_over_successor(self):
        from datetime import timedelta
        from tests.memory.fixtures import services, policy, commit_input
        h = services(self.temp.name, config=policy(job_lease_seconds=1))
        commit, context = await commit_input(h)
        await h.memory.commit(commit, context=context)
        snapshot = await h.memory.load(h.f.scope)
        await h.memory.rollover(h.f.scope, expected=snapshot.fingerprint(), operation_key='lease-test')
        old = await h.memory.claim_job(h.f.scope, 'archive')
        h.now[0] += timedelta(seconds=2)
        successor = await h.memory.claim_job(h.f.scope, 'archive')
        with self.assertRaisesRegex(ValueError, 'claim_lost'):
            h.memory.store.renew_archive(old, h.now[0])
        self.assertEqual((await h.memory.complete_archive(successor)).status, 'done')
