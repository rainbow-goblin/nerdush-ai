import asyncio
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.identity import Problem
from nerdush.contracts.memory_runtime import CommitContext, dynamics
from nerdush.contracts.persistence import DeliveryPart, DeliveryState
from nerdush.memory.store import MemoryConflict
from tests.memory.fixtures import append, commit_input, services


class PersistenceTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = services(self.temp.name)
        self.snapshot = await self.h.memory.open(self.h.f.scope)

    async def test_exact_pair_receipt_audit_outbox_survive_restart(self):
        h = self.h
        commit, context = await commit_input(h, self.snapshot, text='  exact\nquestion  ')
        receipt = await h.memory.commit(commit, context=context)
        reopened = services(self.temp.name)
        snapshot = await reopened.memory.load(h.f.scope)
        record = await reopened.memory.committed(h.f.scope, commit.input.request_key)
        self.assertEqual(snapshot.turns, (receipt.canonical,))
        self.assertEqual((record.commit, record.context, record.receipt), (commit, context, receipt))
        self.assertEqual(receipt.canonical.user_text, '  exact\nquestion  ')
        self.assertEqual(snapshot.stable_catalog, self.snapshot.stable_catalog)
        self.assertEqual(dynamics(snapshot).last_intent, context.intent)
        jobs = await reopened.memory.jobs(h.f.scope)
        self.assertEqual([j.job_id for j in jobs], list(receipt.outbox_job_ids))
        self.assertEqual(jobs[0].status, 'pending')
        self.assertIsNone(await reopened.memory.delivery(h.f.scope, commit.input.request_key))

    async def test_duplicate_request_concurrent_and_restart_are_one_append(self):
        h = self.h
        commit, context = await commit_input(h, self.snapshot)
        other = services(self.temp.name)
        receipts = await asyncio.gather(*(m.commit(commit, context=context) for m in (h.memory, other.memory, h.memory)))
        self.assertEqual(receipts, [receipts[0]] * 3)
        self.assertEqual(len((await other.memory.load(h.f.scope)).turns), 1)
        self.assertEqual(len(await other.memory.jobs(h.f.scope)), 1)
        self.assertEqual(await other.memory.commit(commit, context=context), receipts[0])

    async def test_compare_and_swap_rejects_stale_second_turn_without_partial_writes(self):
        h = self.h
        a, ac = await commit_input(h, self.snapshot, 1)
        b, bc = await commit_input(h, self.snapshot, 2)
        results = await asyncio.gather(h.memory.commit(a, context=ac), services(self.temp.name).memory.commit(b, context=bc), return_exceptions=True)
        self.assertEqual(sum(isinstance(r, MemoryConflict) for r in results), 1)
        self.assertEqual(len((await h.memory.load(h.f.scope)).turns), 1)
        self.assertEqual(len(await h.memory.jobs(h.f.scope)), 1)

    async def test_transaction_rollback_after_append_before_outbox(self):
        h = self.h
        commit, context = await commit_input(h, self.snapshot)
        original = h.memory.store._job
        h.memory.store._job = lambda *_: (_ for _ in ()).throw(RuntimeError('simulated disk failure'))
        with self.assertRaises(RuntimeError):
            await h.memory.commit(commit, context=context)
        self.assertEqual(await h.memory.load(h.f.scope), self.snapshot)
        self.assertIsNone(await h.memory.committed(h.f.scope, commit.input.request_key))
        self.assertFalse(await h.memory.jobs(h.f.scope))
        h.memory.store._job = original
        await h.memory.commit(commit, context=context)

    async def test_lost_commit_ack_replays_without_requiring_old_snapshot(self):
        h = self.h
        commit, context = await commit_input(h, self.snapshot)
        original = h.memory.store.commit
        def lost(*args):
            original(*args)
            raise OSError('ack lost')
        h.memory.store.commit = lost
        with self.assertRaises(OSError):
            await h.memory.commit(commit, context=context)
        receipt = await services(self.temp.name).memory.commit(commit, context=context)
        self.assertEqual(len((await h.memory.load(h.f.scope)).turns), 1)
        self.assertEqual(receipt.canonical.user_text, commit.input.user_text)

    async def test_conflicting_key_turn_and_context_are_rejected(self):
        h = self.h
        commit, context = await commit_input(h, self.snapshot)
        await h.memory.commit(commit, context=context)
        with self.assertRaises(MemoryConflict):
            await h.memory.commit(commit, context=context.model_copy(update={'validation_audit': None}))
        next_snapshot = await h.memory.load(h.f.scope)
        new, nc = await commit_input(h, next_snapshot, 1)
        new = new.model_copy(update={'input': new.input.model_copy(update={'request_key': commit.input.request_key})})
        with self.assertRaises(MemoryConflict):
            await h.memory.commit(new, context=nc)
        duplicate, dc = await commit_input(h, next_snapshot, 0)
        inp = duplicate.input.model_copy(update={'request_key': 'new-key'})
        duplicate = duplicate.model_copy(update={'input': inp})
        dc = dc.model_copy(update={'intent': dc.intent.model_copy(update={'input_digest': inp.fingerprint()})})
        with self.assertRaisesRegex(MemoryConflict, 'turn_id_conflict'):
            await h.memory.commit(duplicate, context=dc)

    async def test_missing_wrong_or_cross_scope_audit_cannot_commit(self):
        h = self.h
        commit, context = await commit_input(h, self.snapshot)
        for audit in (None, context.validation_audit.model_copy(update={'scope': h.f.scope.model_copy(update={'tenant_id': 'other'})}),
                      context.validation_audit.model_copy(update={'content_digest': '0' * 64})):
            with self.subTest(audit=audit), self.assertRaises(ValueError):
                await h.memory.commit(commit, context=context.model_copy(update={'validation_audit': audit}))
        another, other_context = await commit_input(h, self.snapshot, 1)
        with self.assertRaisesRegex(ValueError, 'audit_mismatch'):
            await h.memory.commit(commit, context=context.model_copy(update={'validation_audit': other_context.validation_audit}))
        self.assertEqual(await h.memory.load(h.f.scope), self.snapshot)

    async def test_scope_isolation_and_unknown_session(self):
        h = self.h
        await append(h)
        for field in ('tenant_id', 'thread_id', 'session_id'):
            scope = h.f.scope.model_copy(update={field: 'different'})
            with self.subTest(field=field), self.assertRaises(KeyError):
                await h.memory.load(scope)
            empty = await h.memory.open(scope)
            self.assertFalse(empty.turns)
            self.assertIsNone(await h.memory.committed(scope, 'memory-request:0'))
            with self.assertRaises(ValueError):
                await h.artifacts.read(scope, self.snapshot.stable_catalog)

    async def test_policy_change_and_corrupted_snapshot_fail_closed(self):
        h = self.h
        changed = services(self.temp.name, config=h.memory.policy.model_copy(update={'revision': 'different'}))
        with self.assertRaisesRegex(MemoryConflict, 'policy_changed'):
            await changed.memory.load(h.f.scope)
        with h.memory.store.backend.transaction() as db:
            value = db.get('sessions', h.f.scope.canonical_json())
            value[1] = '0' * 64
            db.put('sessions', h.f.scope.canonical_json(), value)
        with self.assertRaisesRegex(MemoryConflict, 'integrity'):
            await h.memory.load(h.f.scope)

    async def delivery_fixture(self):
        h = self.h
        commit, context = await commit_input(h, self.snapshot)
        receipt = await h.memory.commit(commit, context=context)
        state = DeliveryState(turn_id=commit.input.turn_id, scope=h.f.scope, persisted_turn_digest=receipt.fingerprint(),
            delivery_key='outbound:1', channel=commit.input.channel, destination=commit.input.delivery_target,
            updated_at=h.now[0], status='pending', parts=(DeliveryPart(part_id='part:1',
                content_digest=digest(receipt.canonical.assistant_text), status='pending', attempts=0),))
        return commit, receipt, state

    async def test_delivery_timeout_never_changes_history_or_blindly_retries(self):
        h = self.h
        commit, receipt, state = await self.delivery_fixture()
        await h.memory.save_delivery(h.f.scope, receipt.request_key, state)
        snapshot = await h.memory.load(h.f.scope)
        self.assertIsNotNone(await h.memory.claim_job(h.f.scope, 'delivery'))
        unknown = state.model_copy(update={'status': 'unknown', 'parts': (state.parts[0].model_copy(update={
            'status': 'unknown', 'attempts': 1, 'problem': Problem(code='timeout', message='Remote result unknown')}),)})
        await h.memory.save_delivery(h.f.scope, receipt.request_key, unknown, expected=state.fingerprint())
        self.assertIsNone(await h.memory.claim_job(h.f.scope, 'delivery'))
        with self.assertRaises(MemoryConflict):
            await h.memory.retry_delivery(h.f.scope, receipt.request_key, expected=unknown.fingerprint())
        sent = unknown.model_copy(update={'status': 'sent', 'parts': (unknown.parts[0].model_copy(update={
            'status': 'sent', 'remote_ack': 'remote:1', 'problem': None}),)})
        await h.memory.save_delivery(h.f.scope, receipt.request_key, sent, expected=unknown.fingerprint())
        self.assertEqual(await h.memory.load(h.f.scope), snapshot)
        self.assertEqual((await h.memory.jobs(h.f.scope, 'delivery'))[0].status, 'done')
        with self.assertRaises(ValueError):
            await h.memory.save_delivery(h.f.scope, receipt.request_key, state, expected=sent.fingerprint())
        self.assertEqual(await h.memory.commit(commit, context=(await h.memory.committed(h.f.scope, receipt.request_key)).context), receipt)

    async def test_expired_delivery_claim_is_unknown_but_archive_can_be_reclaimed(self):
        h = self.h
        snapshot, receipt = await append(h)
        await h.memory.claim_job(h.f.scope, 'delivery')
        h.now[0] += timedelta(seconds=61)
        self.assertIsNone(await h.memory.claim_job(h.f.scope, 'delivery'))
        self.assertEqual((await h.memory.jobs(h.f.scope, 'delivery'))[0].status, 'unknown')
        await h.memory.rollover(h.f.scope, expected=snapshot.fingerprint(), operation_key='roll')
        old = await h.memory.claim_job(h.f.scope, 'archive')
        h.now[0] += timedelta(seconds=61)
        current = await services(self.temp.name, now=h.now).memory.claim_job(h.f.scope, 'archive')
        with self.assertRaises(MemoryConflict):
            await h.memory.complete_archive(old)
        done = await h.memory.complete_archive(current)
        self.assertEqual(done.status, 'done')
        self.assertEqual(await h.memory.complete_archive(current), done)

    async def test_delivery_known_failure_requeue_and_cas(self):
        h = self.h
        _, receipt, state = await self.delivery_fixture()
        await h.memory.save_delivery(h.f.scope, receipt.request_key, state)
        failed = state.model_copy(update={'status': 'failed', 'parts': (state.parts[0].model_copy(update={
            'status': 'failed', 'attempts': 1, 'problem': Problem(code='refused', message='Confirmed unsuccessful')}),)})
        await h.memory.save_delivery(h.f.scope, receipt.request_key, failed, expected=state.fingerprint())
        with self.assertRaises(MemoryConflict):
            await h.memory.save_delivery(h.f.scope, receipt.request_key, state, expected=state.fingerprint())
        pending = await h.memory.retry_delivery(h.f.scope, receipt.request_key, expected=failed.fingerprint())
        self.assertEqual(pending.status, 'pending')
        self.assertIsNotNone(await h.memory.claim_job(h.f.scope, 'delivery'))
