import asyncio
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from nerdush.contracts.base import JsonObject
from nerdush.contracts.engines import ArtifactWrite
from nerdush.contracts.memory_runtime import CommitContext
from nerdush.contracts.outcome import ValidatedOutcome
from nerdush.contracts.persistence import TurnCommit
from nerdush.transport.telegram.delivery import TelegramDelivery, changed
from nerdush.transport.telegram.wire import SendRejected
from tests.memory.fixtures import services, commit_input
from tests.transport.fixtures import API, policy


class DeliveryTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = services(self.temp.name)
        self.api = API()
        self.allow = True
        async def authorize(turn):
            return self.allow
        self.delivery = TelegramDelivery(memory=self.h.memory, artifacts=self.h.artifacts, api=self.api,
            policy=policy(), authorize=authorize, clock=lambda: self.h.now[0])

    async def commit(self, text='Answer', *, attachment=False, internal_attachment=False, n=0):
        h = self.h
        base, context = await commit_input(h, n=n)
        turn = base.input.model_copy(update={'channel': 'telegram', 'delivery_target': 'telegram:99:7:0:1'})
        refs = ()
        if attachment or internal_attachment:
            data_type = 'answer_receipt' if internal_attachment else 'answer_file'
            schema_ref = 'nerdush.composition-receipt/v1' if internal_attachment else 'file/v1'
            ref = await h.artifacts.retain(ArtifactWrite(scope=turn.scope, operation_key='file', data_type=data_type,
                payload=JsonObject.from_value(schema_ref, {'all_rows': list(range(5000))})))
            refs = (ref,)
        draft = base.outcome.draft.model_copy(update={'text': text, 'attachments': refs})
        verdict = base.outcome.validation.model_copy(update={'draft_digest': draft.fingerprint()})
        commit = TurnCommit(input=turn, outcome=ValidatedOutcome(draft=draft, validation=verdict), expected_memory_digest=turn.memory_snapshot_digest)
        audit = await h.artifacts.retain(ArtifactWrite(scope=turn.scope, operation_key='transport-audit:' + str(n), data_type='answer_validation',
            payload=JsonObject.from_value('nerdush.answer-validation-audit/v1', {'verdict': verdict.model_dump(mode='json')})))
        context = CommitContext(intent=context.intent.model_copy(update={'input_digest': turn.fingerprint()}), validation_audit=audit)
        await h.memory.commit(commit, context=context)
        return await h.memory.committed(turn.scope, turn.request_key)

    async def test_full_text_and_attachment_no_truncation_or_history_rewrite(self):
        record = await self.commit('😀test\n'*2500, attachment=True)
        before = await self.h.memory.load(record.receipt.scope)
        state = await self.delivery.run_once(record.receipt.scope)
        self.assertEqual(state.status, 'sent')
        self.assertEqual(''.join(p.text or '' for _, p in self.api.sends), record.receipt.canonical.assistant_text)
        self.assertEqual(JsonObject(schema_ref='file/v1', encoded=self.api.sends[-1][1].data.decode()).unpack()['all_rows'], list(range(5000)))
        self.assertEqual(await self.h.memory.load(record.receipt.scope), before)
        self.assertIsNone(await self.delivery.run_once(record.receipt.scope))

    async def test_internal_composition_receipt_is_not_delivered(self):
        record = await self.commit('Answer', internal_attachment=True)
        state = await self.delivery.run_once(record.receipt.scope)
        self.assertEqual(state.status, 'sent')
        self.assertEqual(len(self.api.sends), 1)
        self.assertEqual(self.api.sends[0][1].text, 'Answer')

    async def test_pre_send_unknown_is_durable_and_timeout_never_retries(self):
        record = await self.commit('a'*5000)
        async def inspect_then_fail(*_):
            state = await self.h.memory.delivery(record.receipt.scope, record.receipt.request_key)
            self.assertEqual(state.parts[0].status, 'unknown')
            raise TimeoutError()
        self.api.send_hook = inspect_then_fail
        state = await self.delivery.run_once(record.receipt.scope)
        self.assertEqual(state.status, 'unknown')
        self.assertEqual(state.parts[1].status, 'pending')
        self.assertIsNone(await self.delivery.run_once(record.receipt.scope))
        with self.assertRaises(ValueError):
            await self.delivery.retry_confirmed_failure(record.receipt.scope, record.receipt.request_key, expected=state.fingerprint())
        self.assertEqual(len(self.api.sends), 1)

    async def test_partial_known_failure_retries_only_unsent_parts_after_retry_after(self):
        record = await self.commit('a'*12000)
        def send(*_):
            if len(self.api.sends) == 2:
                raise SendRejected(429, 10)
            return 'remote:' + str(len(self.api.sends))
        self.api.send_hook = send
        state = await self.delivery.run_once(record.receipt.scope)
        self.assertEqual(tuple(p.status for p in state.parts), ('sent', 'failed', 'pending'))
        with self.assertRaisesRegex(ValueError, 'retry_after'):
            await self.delivery.retry_confirmed_failure(record.receipt.scope, record.receipt.request_key, expected=state.fingerprint())
        self.h.now[0] += timedelta(seconds=10)
        await self.delivery.retry_confirmed_failure(record.receipt.scope, record.receipt.request_key, expected=state.fingerprint())
        done = await self.delivery.run_once(record.receipt.scope)
        self.assertEqual(done.status, 'sent')
        self.assertEqual(done.parts[0], state.parts[0])
        self.assertEqual(tuple(p.attempts for p in done.parts), (1, 2, 1))
        self.assertEqual(len(self.api.sends), 4)

    async def test_cancellation_between_send_and_ack_remains_unknown(self):
        record = await self.commit()
        entered = asyncio.Event()
        async def suspended(*_):
            entered.set()
            await asyncio.Event().wait()
        self.api.send_hook = suspended
        task = asyncio.create_task(self.delivery.run_once(record.receipt.scope))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        state = await self.h.memory.delivery(record.receipt.scope, record.receipt.request_key)
        self.assertEqual(state.status, 'unknown')
        self.assertIsNone(await self.delivery.run_once(record.receipt.scope))

    async def test_two_workers_only_one_dispatches(self):
        record = await self.commit()
        results = await asyncio.gather(self.delivery.run_once(record.receipt.scope), self.delivery.run_once(record.receipt.scope))
        self.assertEqual(sum(r is not None for r in results), 1)
        self.assertEqual(len(self.api.sends), 1)

    async def test_lost_local_ack_write_does_not_resend(self):
        record = await self.commit()
        original = self.h.memory.advance_delivery
        async def fail_after_send(*args, **kwargs):
            if not kwargs['dispatch']:
                raise OSError('disk unavailable after send')
            return await original(*args, **kwargs)
        self.h.memory.advance_delivery = fail_after_send
        with self.assertRaises(OSError):
            await self.delivery.run_once(record.receipt.scope)
        self.assertIsNone(await self.delivery.run_once(record.receipt.scope))
        self.assertEqual(len(self.api.sends), 1)

    async def test_revoked_delivery_access_prevents_send(self):
        record = await self.commit()
        self.allow = False
        with self.assertRaises(PermissionError):
            await self.delivery.run_once(record.receipt.scope)
        self.assertFalse(self.api.sends)

    async def test_expired_claim_cannot_start_a_send(self):
        record = await self.commit()
        async def expire(turn):
            self.h.now[0] += timedelta(seconds=61)
            return True
        self.delivery.authorize = expire
        with self.assertRaisesRegex(ValueError, 'claim_lost'):
            await self.delivery.run_once(record.receipt.scope)
        self.assertFalse(self.api.sends)

    async def test_unknown_can_only_be_resolved_without_another_attempt(self):
        record = await self.commit()
        self.api.send_hook = lambda *_: (_ for _ in ()).throw(TimeoutError())
        state = await self.delivery.run_once(record.receipt.scope)
        verified = changed(state, 0, state.parts[0].model_copy(update={'status': 'sent', 'remote_ack': 'verified:77', 'problem': None}), self.h.now[0])
        await self.h.memory.save_delivery(record.receipt.scope, record.receipt.request_key, verified, expected=state.fingerprint())
        self.assertIsNone(await self.delivery.run_once(record.receipt.scope))
        self.assertEqual(len(self.api.sends), 1)

    async def test_earlier_unknown_answer_blocks_later_delivery(self):
        first = await self.commit('first')
        second = await self.commit('second', n=1)
        self.api.send_hook = lambda *_: (_ for _ in ()).throw(TimeoutError())
        state = await self.delivery.run_once(first.receipt.scope)
        self.assertEqual(state.turn_id, first.commit.input.turn_id)
        self.assertIsNone(await self.delivery.run_once(second.receipt.scope))
        self.assertIsNone(await self.h.memory.delivery(second.receipt.scope, second.receipt.request_key))
        self.assertEqual(len(self.api.sends), 1)

    async def test_duplicate_dispatch_cas_cannot_cross_effect_boundary_twice(self):
        record = await self.commit()
        claim = await self.h.memory.claim_job(record.receipt.scope, 'delivery')
        state, _ = await self.delivery.plan(record)
        await self.h.memory.save_delivery(record.receipt.scope, record.receipt.request_key, state)
        from nerdush.contracts.identity import Problem
        started = changed(state, 0, state.parts[0].model_copy(update={'status': 'unknown', 'attempts': 1,
            'problem': Problem(code='inflight', message='Awaiting acknowledgement')}), self.h.now[0])
        await self.h.memory.advance_delivery(claim, record.receipt.request_key, started, expected=state.fingerprint(), dispatch=True)
        with self.assertRaises(ValueError):
            await self.h.memory.advance_delivery(claim, record.receipt.request_key, started, expected=state.fingerprint(), dispatch=True)
