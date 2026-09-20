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
