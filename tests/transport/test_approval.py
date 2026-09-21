from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from nerdush.transport.telegram.intake import normalize
from tests.transport.fixtures import harness, policy, update


class ApprovalTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = await harness(self.temp.name, mutation=True)

    async def submit(self, value):
        message = normalize(value, policy())
        token = message.user_text.split(maxsplit=1)[0].lstrip('/')
        if token in {'action_approve', 'action_reject'}:
            # Approval remains covered as an internal transport primitive even
            # though it is no longer part of the public Telegram command surface.
            message = message.model_copy(update={'command': token})
        item = self.h.transport.store.receive(message)
        return await self.h.transport.process(item.message.request_key)

    async def test_actual_graph_waits_then_resumes_exact_plan_once(self):
        h = self.h
        paused = await self.submit(update())
        self.assertEqual(paused.status, 'waiting_approval')
        self.assertFalse(h.source.calls)
        self.assertIn('monitoring.change_host', h.transport._approval_text(paused))
        self.assertEqual((await self.submit(update(2))).status, 'pending')
        control = update(3, '/action_approve ' + paused.state.approval_request.challenge_id)
        accepted = await self.submit(control)
        self.assertEqual((accepted.status, accepted.notice), ('done', None))
        done = h.transport.store.get(paused.message.request_key)
        self.assertEqual((done.status, done.notice), ('done', None))
        self.assertIsNotNone(done.receipt)
        self.assertEqual(len(h.source.calls), 1)
        await self.submit(control)
        self.assertEqual(len(h.source.calls), 1)
        self.assertEqual(done.state.plan, paused.state.plan)

    async def test_wrong_actor_chat_and_challenge_cannot_resume(self):
        paused = await self.submit(update())
        token = paused.state.approval_request.challenge_id
        for n, raw in enumerate((update(2, '/action_approve ' + token, user=8),
                                 update(3, '/action_approve ' + token, chat=-100),
                                 update(4, '/action_approve ' + '0'*64)), 2):
            result = await self.submit(raw)
            self.assertEqual(result.status, 'done')
            self.assertIn('invalid', result.notice)
        self.assertFalse(self.h.source.calls)
        self.assertEqual(self.h.transport.store.get(paused.message.request_key).status, 'waiting_approval')

    async def test_rejection_is_terminal_without_tool_or_history(self):
        paused = await self.submit(update())
        rejected = await self.submit(update(2, '/action_reject ' + paused.state.approval_request.challenge_id))
        self.assertEqual(rejected.status, 'done')
        original = self.h.transport.store.get(paused.message.request_key)
        self.assertEqual(original.state.status, 'cancelled')
        self.assertFalse(self.h.source.calls)
        self.assertFalse((await self.h.life.memory.load(paused.scope)).turns)

    async def test_expired_or_revoked_authority_cannot_resume(self):
        paused = await self.submit(update())
        command = '/action_approve ' + paused.state.approval_request.challenge_id
        self.h.authority_port.hook = lambda a: a.model_copy(update={'allow_mutations': False})
        revoked = await self.submit(update(2, command))
        self.assertIn('invalid', revoked.notice)
        self.h.authority_port.hook = None
        self.h.now[0] += timedelta(seconds=301)
        expired = await self.submit(update(3, command))
        self.assertIn('expired', expired.notice)
        self.assertFalse(self.h.source.calls)

    async def test_missing_ephemeral_checkpoint_never_reconstructs_mutation(self):
        paused = await self.submit(update())
        async def missing(_):
            return None
        self.h.graph.inspect = missing
        result = await self.submit(update(2, '/action_approve ' + paused.state.approval_request.challenge_id))
        self.assertIn('Outcome unknown', result.notice)
        self.assertEqual(self.h.transport.store.get(paused.message.request_key).status, 'unknown')
        self.assertFalse(self.h.source.calls)

    async def test_expired_plan_can_still_be_explicitly_rejected(self):
        paused = await self.submit(update())
        self.h.now[0] += timedelta(days=1)
        result = await self.submit(update(2, '/action_reject ' + paused.state.approval_request.challenge_id))
        self.assertEqual(result.status, 'done')
        target = self.h.transport.store.get(paused.message.request_key)
        self.assertEqual(target.state.status, 'cancelled')
        self.assertFalse(self.h.source.calls)

    async def test_repeated_decision_under_new_update_does_not_reexecute(self):
        paused = await self.submit(update())
        command = '/action_approve ' + paused.state.approval_request.challenge_id
        await self.submit(update(2, command))
        value = await self.submit(update(3, command))
        self.assertIn('invalid', value.notice)
        self.assertEqual(len(self.h.source.calls), 1)
