import asyncio
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from tests.transport.fixtures import harness, update


class RunnerTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = await harness(self.temp.name)

    async def test_poll_persists_before_cursor_and_work_uses_existing_queue(self):
        h = self.h
        h.api.batch = [update(2), update(1)]
        self.assertEqual(await h.runner.poll_once(), 2)
        self.assertEqual(h.transport.store.offset(), 3)
        self.assertEqual(len(h.transport.store.pending()), 2)
        self.assertFalse(h.life.understanding.calls or h.api.sends)
        await h.runner.work_once()
        self.assertEqual(len(h.life.understanding.calls), 2)
        # One delivery job per scope and tick, retaining the remainder in the outbox.
        await h.runner.work_once()
        scope = h.transport.store.sessions()[0][0]
        self.assertEqual(tuple(j.status for j in await h.life.memory.jobs(scope, 'delivery')), ('done', 'done'))

    async def test_lost_cursor_ack_replays_inbox_without_duplicate_execution(self):
        h = self.h
        h.api.batch = [update()]
        original = h.transport.store.advance_offset
        h.transport.store.advance_offset = lambda *_: (_ for _ in ()).throw(OSError('cursor write failed'))
        with self.assertRaises(OSError):
            await h.runner.poll_once()
        self.assertEqual(h.transport.store.offset(), 0)
        self.assertEqual(len(h.transport.store.pending()), 1)
        h.transport.store.advance_offset = original
        await h.runner.poll_once()
        await h.runner.work_once()
        self.assertEqual(len(h.life.understanding.calls), 1)

    async def test_denied_and_unsupported_updates_do_not_block_poll_cursor(self):
        h = self.h
        h.api.batch = [update(1, user=999), {'update_id': 2, 'callback_query': {'data': 'approve'}}, update(3, '/hello')]
        await h.runner.poll_once()
        self.assertEqual(h.transport.store.offset(), 4)
        self.assertEqual(len(h.transport.store.pending()), 1)
        await h.runner.work_once()
        self.assertFalse(h.life.understanding.calls)
        self.assertEqual(len(h.api.sends), 1)

    async def test_concurrent_poller_cannot_advance_same_offset(self):
        h = self.h
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(offset):
            entered.set()
            await release.wait()
            return [update()]
        h.api.updates = blocked
        running = asyncio.create_task(h.runner.poll_once())
        await entered.wait()
        self.assertEqual(await h.runner.poll_once(), 0)
        release.set()
        self.assertEqual(await running, 1)
        self.assertEqual(h.transport.store.offset(), 2)

    async def test_conflicting_batch_never_skips_cursor_or_runs_graph(self):
        h = self.h
        h.api.batch = [update(), update(text='changed')]
        with self.assertRaisesRegex(ValueError, 'batch_identity'):
            await h.runner.poll_once()
        self.assertEqual(h.transport.store.offset(), 0)
        self.assertFalse(h.life.understanding.calls)

    async def test_different_threads_run_in_parallel_with_bounded_workers(self):
        h = self.h
        entered, release = asyncio.Event(), asyncio.Event()
        active = 0
        maximum = 0
        calls = 0
        original = h.graph.run

        async def held(request):
            nonlocal active, maximum, calls
            calls += 1
            active += 1
            maximum = max(maximum, active)
            if active == 2:
                entered.set()
            await release.wait()
            try:
                return await original(request)
            finally:
                active -= 1

        h.graph.run = held
        h.transport.ingest(update(1, user=7))
        h.transport.ingest(update(2, user=8))
        h.transport.ingest(update(3, user=7, topic=3, chat=-100))
        running = asyncio.create_task(h.runner.work_once())
        await asyncio.wait_for(entered.wait(), 1)
        self.assertEqual((calls, active, maximum), (2, 2, 2))
        release.set()
        await running
        self.assertEqual(calls, 3)
        self.assertEqual(maximum, 2)

    async def test_idle_worker_waits_for_explicit_notification(self):
        h = self.h
        self.assertEqual(await h.runner.work_once(), 0)
        stop = asyncio.Event()
        waiting = asyncio.create_task(h.runner.wait_for_work(stop))
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        h.runner.notify_work()
        await asyncio.wait_for(waiting, 1)

    async def test_idle_worker_can_wake_for_expired_background_leases(self):
        h = self.h
        self.assertEqual(await h.runner.work_once(), 0)
        stop = asyncio.Event()
        await asyncio.wait_for(
            h.runner.wait_for_work(stop, timeout=.01), 1)

    async def test_revoked_notice_access_prevents_send(self):
        h = self.h
        item = h.transport.ingest(update(text='/hello'))
        await h.transport.process(item.message.request_key)
        h.transport.policy = h.transport.policy.model_copy(update={'allowed_user_ids': ()})
        await h.transport.flush_notice()
        self.assertFalse(h.api.sends)
        self.assertEqual(h.transport.store.notices()[0][1], 'failed')

    async def test_unknown_notice_part_blocks_later_parts_of_that_notice(self):
        h = self.h
        item = h.transport.ingest(update())
        current = h.transport.store.claim(item.message.request_key)
        h.transport._finish(current, notice='full plan ' * 1000)
        h.api.send_hook = lambda *_: (_ for _ in ()).throw(TimeoutError())
        await h.transport.flush_notice()
        self.assertIsNone(await h.transport.flush_notice())
        self.assertEqual(len(h.api.sends), 1)
        self.assertEqual(tuple(v[1] for v in h.transport.store.notices()), ('unknown', 'pending', 'pending'))
