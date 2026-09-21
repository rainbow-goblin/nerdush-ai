import asyncio
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from nerdush.contracts.memory_runtime import SegmentBudget, dynamics
from nerdush.contracts.models import ModelUsage
from nerdush.transport.telegram.store import TelegramStore

from tests.contracts.fixtures import fixture as contract_fixture
from tests.redis_support import redis_backend
from tests.transport.fixtures import harness, policy, update


class ServiceTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = await harness(self.temp.name)

    async def submit(self, value):
        admission = self.h.transport.ingest(value)
        return await self.h.transport.process(admission.message.request_key)

    async def test_real_graph_commit_and_delivery_replay_after_restart(self):
        h = self.h
        first = await self.submit(update(text='  Exact user text\n'))
        self.assertEqual((first.status, first.notice), ('done', None))
        self.assertIsNotNone(first.receipt)
        self.assertEqual(first.receipt.canonical.user_text, '  Exact user text\n')
        self.assertFalse(h.api.sends)
        self.assertEqual(len(h.life.understanding.calls), 1)
        sent = await h.delivery.run_once(first.scope)
        self.assertEqual(sent.status, 'sent')
        self.assertEqual(''.join(p.text or '' for _, p in h.api.sends), first.receipt.canonical.assistant_text)
        h.transport.store = TelegramStore(redis_backend(h.transport.store.backend), policy())
        repeated = await self.submit(update(text='  Exact user text\n'))
        self.assertEqual(repeated.receipt, first.receipt)
        self.assertEqual(len(h.life.understanding.calls), 1)
        self.assertIsNone(await h.delivery.run_once(first.scope))

    async def test_next_turn_uses_updated_history_and_canonical_parent(self):
        first = await self.submit(update())
        second = await self.submit(update(2))
        self.assertEqual(second.status, 'done')
        self.assertEqual(first.scope, second.scope)
        self.assertEqual(second.receipt.canonical.sequence, 1)
        turn, memory, kwargs = self.h.life.understanding.calls[1]
        self.assertEqual(memory.turns, (first.receipt.canonical,))
        self.assertEqual(kwargs['prior_intent'], first.state.understanding.intent)

    async def test_channel_access_revoked_after_enqueue_blocks_all_effects(self):
        h = self.h
        admission = h.transport.ingest(update())
        h.transport.policy = policy(allowed_user_ids=())
        result = await h.transport.process(admission.message.request_key)
        self.assertEqual(result.status, 'done')
        self.assertFalse(h.life.understanding.calls or h.api.sends)

    async def test_advisory_typing_failure_does_not_interrupt_graph(self):
        self.h.api.progress_hook = lambda: (_ for _ in ()).throw(
            RuntimeError('visual progress unavailable'))
        self.h.api.typing_hook = lambda: (_ for _ in ()).throw(RuntimeError('advisory failed'))
        result = await self.submit(update())
        self.assertEqual(result.status, 'done')
        self.assertIsNotNone(result.receipt)
        self.assertTrue(self.h.api.progress_starts)
        self.assertTrue(self.h.api.typings)

    async def test_visual_progress_starts_and_is_cleaned_up(self):
        result = await self.submit(update())
        self.assertEqual(result.status, 'done')
        self.assertEqual(self.h.api.progress_starts[0][1], '⏳ Processing request')
        self.assertEqual(self.h.api.progress_ends[0][1], 'progress:1')
        self.assertFalse(self.h.api.typings)

    async def test_session_commands_archive_without_entering_history(self):
        first = await self.submit(update())
        ended = await self.submit(update(2, '/chat_end'))
        self.assertEqual(ended.status, 'done')
        self.assertTrue(dynamics(await self.h.life.memory.load(first.scope)).closed)
        after = await self.submit(update(3))
        self.assertNotEqual(after.scope, first.scope)
        self.assertEqual(after.receipt.canonical.sequence, 0)
        self.assertEqual(len(self.h.life.understanding.calls), 2)
        self.assertTrue(await self.h.life.memory.jobs(first.scope, 'archive'))

    async def test_new_closes_old_and_does_not_invoke_graph(self):
        first = await self.submit(update())
        new = await self.submit(update(2, '/chat_new'))
        next_one = await self.submit(update(3))
        self.assertEqual(new.status, 'done')
        self.assertNotEqual(first.scope, next_one.scope)
        self.assertEqual(len(self.h.life.understanding.calls), 2)

    async def test_unknown_removed_and_raw_tool_commands_never_route(self):
        for n, command in enumerate(('/tool x', '/chat_resume', '/incident_resolved', '/live_recent', '/live_summary'), 1):
            result = await self.submit(update(n, command))
            self.assertEqual(result.status, 'done')
            self.assertIn('unavailable', result.notice)
        self.assertFalse(self.h.life.understanding.calls)

    async def test_forward_only_requests_instruction_and_preserves_untrusted_data(self):
        value = await self.submit(update(text='/chat_end', forward_origin={'type': 'hidden_user'}))
        self.assertEqual(value.status, 'done')
        self.assertIsNone(value.request)
        self.assertIn('own question', value.notice)
        self.assertFalse(self.h.life.understanding.calls)

    async def test_concurrent_workers_cannot_run_same_session_twice(self):
        h = self.h
        entered, release = asyncio.Event(), asyncio.Event()
        original = h.graph.run
        async def held(request):
            entered.set()
            await release.wait()
            return await original(request)
        h.graph.run = held
        first, second = h.transport.ingest(update()), h.transport.ingest(update(2))
        running = asyncio.create_task(h.transport.process(first.message.request_key))
        await entered.wait()
        self.assertEqual((await h.transport.process(first.message.request_key)).status, 'running')
        self.assertEqual((await h.transport.process(second.message.request_key)).status, 'pending')
        release.set()
        self.assertEqual((await running).status, 'done')
        self.assertEqual((await h.transport.process(second.message.request_key)).status, 'done')
        self.assertEqual(len(h.life.understanding.calls), 2)

    async def test_cancelled_admission_is_not_reexecuted_and_recovery_unblocks_thread(self):
        entered = asyncio.Event()
        original = self.h.graph.run
        async def suspended(request):
            entered.set()
            await asyncio.Event().wait()
        self.h.graph.run = suspended
        value = self.h.transport.ingest(update())
        task = asyncio.create_task(self.h.transport.process(value.message.request_key))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual((await self.h.transport.process(value.message.request_key)).status, 'unknown')
        self.assertEqual((await self.submit(update(2))).status, 'pending')
        status = await self.submit(update(3, '/chat_status'))
        self.assertIn('Outcome unknown', status.notice)
        self.assertNotIn(value.message.request_key, status.notice)
        recovered = await self.h.transport.reconcile_unresolved(value.message.request_key)
        self.assertEqual(recovered.status, 'done')
        self.h.graph.run = original
        self.assertEqual((await self.submit(update(2))).status, 'done')
        self.assertEqual(len(self.h.life.understanding.calls), 1)

    async def test_read_only_status_runs_while_same_thread_request_is_active(self):
        h = self.h
        entered, release = asyncio.Event(), asyncio.Event()
        original = h.graph.run

        async def held(request):
            entered.set()
            await release.wait()
            return await original(request)

        h.graph.run = held
        first = h.transport.ingest(update())
        running = asyncio.create_task(h.transport.process(first.message.request_key))
        await entered.wait()
        status = h.transport.ingest(update(2, '/chat_status'))
        result = await asyncio.wait_for(
            h.transport.process(status.message.request_key), 1)
        self.assertEqual(result.status, 'done')
        self.assertIn('Queue: 1', result.notice)
        release.set()
        self.assertEqual((await running).status, 'done')

    async def test_chat_status_is_user_facing_and_reports_llm_cache(self):
        first = await self.submit(update())
        cache = self.h.transport.model_cache
        prompt = contract_fixture().prompt
        prompt = prompt.model_copy(update={'lineage': prompt.lineage.model_copy(
            update={'scope': first.scope})})
        task = SimpleNamespace(scope=first.scope, operation_key='status-cache')
        cache.start(task, prompt, 0)
        cache.finish(task, 0, 'completed', ModelUsage(
            input_tokens=100, output_tokens=10, cached_input_tokens=40))
        status = await self.submit(update(2, '/chat_status'))
        self.assertEqual(status.scope, first.scope)
        self.assertIn('Conversation: active', status.notice)
        self.assertIn('Turns: 1 (in active segment: 1)', status.notice)
        self.assertIn('LLM cache: available', status.notice)
        self.assertIn('Attempts: 1', status.notice)
        self.assertIn('Cached: 40.0% (40/100 input tokens)', status.notice)
        self.assertIn('Last call: partial hit', status.notice)
        self.assertIn('Queue: 0; approvals: 0; unknown outcome: 0', status.notice)
        self.assertIn('Delivery: 1 queued, 0 problems', status.notice)
        self.assertNotIn(first.scope.session_id, status.notice)
        self.assertNotIn('done, done', status.notice)

    async def test_lost_graph_return_recovers_commit_without_rerun(self):
        original = self.h.graph.run
        async def lost(request):
            await original(request)
            raise OSError('lost graph acknowledgement')
        self.h.graph.run = lost
        value = await self.submit(update())
        self.assertEqual(value.status, 'done')
        self.assertIsNotNone(value.receipt)
        self.assertEqual(len(self.h.life.understanding.calls), 1)

    async def test_control_notice_send_timeout_is_durable_unknown_without_retry(self):
        value = await self.submit(update(text='/hello'))
        self.assertEqual(value.status, 'done')
        self.h.api.send_hook = lambda *_: (_ for _ in ()).throw(TimeoutError())
        await self.h.transport.flush_notice()
        self.assertIsNone(await self.h.transport.flush_notice())
        self.assertEqual(self.h.transport.store.notices()[0][1], 'unknown')
        self.assertEqual(len(self.h.api.sends), 1)

    async def test_candidate_budget_remeasures_before_bound_intake(self):
        first = await self.submit(update())
        before = await self.h.life.memory.load(first.scope)
        def measure(message, snapshot):
            return (SegmentBudget(scope=snapshot.scope, snapshot_digest=snapshot.fingerprint(), provider_id='test', model_id='test',
                measured_input_tokens=80 if snapshot.segment_id == before.segment_id else 60, input_budget_tokens=100),)
        self.h.budgets.hook = measure
        result = await self.submit(update(2))
        self.assertEqual(result.status, 'done')
        self.assertNotEqual(result.state.memory.segment_id, before.segment_id)
        self.assertEqual(len(self.h.budgets.calls), 3)
        self.assertEqual(result.request.input.memory_snapshot_digest, self.h.budgets.calls[-1][1].fingerprint())

    async def test_malformed_budget_cannot_dispatch_graph(self):
        def wrong(message, snapshot):
            return (SegmentBudget(scope=snapshot.scope, snapshot_digest='0'*64, provider_id='test', model_id='test',
                                  measured_input_tokens=1, input_budget_tokens=10),)
        self.h.budgets.hook = wrong
        value = await self.submit(update())
        self.assertEqual(value.status, 'done')
        self.assertIsNone(value.receipt)
        self.assertFalse(self.h.life.understanding.calls)
