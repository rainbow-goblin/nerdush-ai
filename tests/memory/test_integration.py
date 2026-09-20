from tests.redis_support import redis_backend
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from nerdush.app.memory import prepare_memory
from nerdush.app.composition import prepare_answers
from nerdush.contracts.base import JsonObject
from nerdush.contracts.intent import FollowUp
from nerdush.contracts.lifecycle import RunIdentity, TurnRequest
from nerdush.contracts.memory_runtime import dynamics
from nerdush.contracts.models import ModelUsage
from nerdush.contracts.composition import SemanticReview
from nerdush.contracts.identity import Problem
from tests.composition.fixtures import fixture as answer_fixture, wire
from tests.engines.fixtures import replan
from tests.engines.test_lifecycle import graph, lifecycle
from tests.memory.fixtures import policy


async def real_services(directory, *, engine='evidence_query', overlap=2):
    h = await answer_fixture(directory, engine)
    h.memory_services = prepare_memory(storage=redis_backend(Path(directory)), artifacts=h.services.artifacts,
        policy=policy(overlap_turns=overlap), clock=lambda: h.now[0])
    h.answers = prepare_answers(h.catalog, artifacts=h.memory_services.artifacts, storage=redis_backend(Path(directory)),
        providers={'fixture': h.provider}, policy=h.answer_policy, clock=lambda: h.now[0])
    await h.memory_services.memory.open(h.turn.scope)
    return h


async def next_turn(h, n, *, follow=False):
    memory = await h.memory_services.memory.load(h.turn.scope)
    turn = h.turn.model_copy(update={'turn_id': 'integration:' + str(n), 'request_key': 'request:' + str(n),
        'user_text': f'Exact user question {n}', 'memory_snapshot_digest': memory.fingerprint()})
    parent = dynamics(memory).last_intent
    followup = FollowUp(mode='continue', parent_turn_id=parent.turn_id, parent_intent_digest=parent.fingerprint()) if follow else FollowUp(mode='standalone')
    intent = h.intent.model_copy(update={'turn_id': turn.turn_id, 'input_digest': turn.fingerprint(), 'follow_up': followup})
    replan(h, turn=turn, intent=intent, memory=memory)
    h.f.turn, h.f.intent, h.f.f.memory = turn, intent, memory
    life = lifecycle(h)
    life.memory = h.memory_services.memory
    life.composer, life.validator = h.answers.composer, h.answers.validator
    return life, graph(life)


class IntegrationTests(IsolatedAsyncioTestCase):
    async def test_real_graph_appends_only_final_pairs_and_preserves_prefix_across_restart(self):
        with TemporaryDirectory() as directory:
            h = await real_services(directory)
            first_life, first_graph = await next_turn(h, 0)
            first = await first_graph.run(first_life.request)
            self.assertEqual((first.status, first.problem), ('completed', None))
            self.assertIsNotNone(first.validation_audit)
            saved = await h.memory_services.memory.committed(h.turn.scope, h.turn.request_key)
            self.assertEqual(saved.context.validation_audit, first.validation_audit)
            first_prompt = h.provider.calls[0][0]
            self.assertFalse(first_prompt.history)
            record = saved.receipt.canonical
            h.memory_services = prepare_memory(storage=redis_backend(Path(directory)), artifacts=h.services.artifacts,
                policy=policy(), clock=lambda: h.now[0])
            h.answers = prepare_answers(h.catalog, artifacts=h.memory_services.artifacts, storage=redis_backend(Path(directory)),
                providers={'fixture': h.provider}, policy=h.answer_policy, clock=lambda: h.now[0])
            second_life, second_graph = await next_turn(h, 1, follow=True)
            second = await second_graph.run(second_life.request)
            self.assertEqual((second.status, second.problem), ('completed', None))
            second_prompt = h.provider.calls[2][0]
            self.assertEqual(second_prompt.history, (record,))
            self.assertEqual(record.user_text, first_prompt.current_user_text)
            self.assertEqual(record.assistant_text, first.outcome.draft.text)
            self.assertEqual(second_prompt.current_user_text, 'Exact user question 1')
            self.assertEqual((first_prompt.system_text, first_prompt.tools, first_prompt.stable_catalog_text, first_prompt.lineage),
                (second_prompt.system_text, second_prompt.tools, second_prompt.stable_catalog_text, second_prompt.lineage))
            self.assertEqual(second_life.understanding.calls[0][2]['prior_intent'], first.understanding.intent)
            observations = h.answers.models.journal.cache.observations(h.turn.scope)
            self.assertEqual(len(observations), 4)
            self.assertEqual(observations[2].common_prefix_parts, 3)
            self.assertEqual(observations[3].common_prefix_parts, 5)
            report = h.answers.models.journal.cache.report(h.turn.scope)
            self.assertEqual((report.attempts, report.reported_input_tokens, report.reported_cached_tokens, report.cached_fraction),
                             (4, 400, 160, 0.4))
            await second_graph.run(second_life.request)
            self.assertEqual(len(h.provider.calls), 4)
            self.assertEqual(h.answers.models.journal.cache.report(h.turn.scope), report)

    async def test_zero_overlap_followup_graph_uses_durable_parent_not_request_injection(self):
        with TemporaryDirectory() as directory:
            h = await real_services(directory, overlap=0)
            life, runtime = await next_turn(h, 0)
            first = await runtime.run(life.request)
            self.assertEqual(first.status, 'completed')
            memory = await h.memory_services.memory.load(h.turn.scope)
            rolled = await h.memory_services.memory.rollover(h.turn.scope, expected=memory.fingerprint(), operation_key='roll')
            self.assertFalse(rolled.turns)
            life, runtime = await next_turn(h, 1, follow=True)
            state = await runtime.run(life.request)
            self.assertEqual((state.status, state.problem), ('completed', None))
            self.assertEqual(state.receipt.canonical.sequence, 1)
            self.assertEqual(state.understanding.intent.follow_up.parent_turn_id, first.request.input.turn_id)
            self.assertNotEqual(h.provider.calls[0][0].lineage, h.provider.calls[2][0].lineage)
            self.assertEqual(h.answers.models.journal.cache.observations(h.turn.scope)[2].common_prefix_parts, 0)
            life, runtime = await next_turn(h, 2)
            bad = life.request.model_copy(update={'prior_intent': first.understanding.intent})
            rejected = await runtime.run(bad)
            self.assertEqual(rejected.problem.code, 'prior_intent_not_canonical')
            self.assertFalse(life.understanding.calls)

    async def test_rejected_answer_does_not_enter_l1_or_delivery_queue(self):
        with TemporaryDirectory() as directory:
            h = await real_services(directory)
            def reject(value, prompt):
                if isinstance(value, SemanticReview):
                    return SemanticReview(draft_digest=value.draft_digest, accepted=False,
                        problems=(Problem(code='unsupported', message='Unsupported answer'),))
                return value
            h.provider.hook = reject
            life, runtime = await next_turn(h, 0)
            # An always-rejecting validator must not commit any draft; avoid the
            # intentional budget-exhaustion deterministic failure fallback here.
            validate = life.validator.validate
            async def terminal(request):
                response = await validate(request)
                return response.model_copy(update={'verdict': response.verdict.model_copy(update={'status': 'rejected'})})
            life.validator.validate = terminal
            state = await runtime.run(life.request)
            self.assertEqual(state.status, 'rejected')
            self.assertFalse((await life.memory.load(h.turn.scope)).turns)
            self.assertFalse(await life.memory.jobs(h.turn.scope))

    async def test_deterministic_action_uses_same_real_memory_without_model(self):
        with TemporaryDirectory() as directory:
            h = await real_services(directory, engine='action')
            life, runtime = await next_turn(h, 0)
            state = await runtime.run(life.request)
            self.assertEqual((state.status, state.problem), ('completed', None))
            self.assertFalse(h.provider.calls)
            snapshot = await life.memory.load(h.turn.scope)
            self.assertEqual(snapshot.turns[0].assistant_text, state.draft.text)
            self.assertEqual(len(await life.memory.jobs(h.turn.scope)), 1)

    async def test_ud_understanding_validates_canonical_parent_after_zero_overlap(self):
        from nerdush.contracts.policy import OutputPolicy
        from nerdush.contracts.understanding import AdaptiveMeaning, InformationNeed
        from tests.understanding.fixtures import AdaptiveSpy, fixture as understanding_fixture
        from tests.memory.fixtures import services, commit_input
        with TemporaryDirectory() as directory:
            adaptive = AdaptiveSpy(AdaptiveMeaning(status='resolved', kind='query', objective='Read logs',
                confidence=1.0, target_ids=('host:A',), follow_up='continue',
                information_needs=(InformationNeed(target_id='host:A', data_path='monitoring.logs'),), output=OutputPolicy(language='en')))
            u = understanding_fixture(adaptive)
            h = services(directory, config=policy(overlap_turns=0))
            snapshot = await h.memory.open(h.f.scope)
            commit, context = await commit_input(h, snapshot)
            context = context.model_copy(update={'intent': context.intent.model_copy(update={'targets': (u.first,), 'obligations': ()})})
            await h.memory.commit(commit, context=context)
            before = await h.memory.load(h.f.scope)
            rolled = await h.memory.rollover(h.f.scope, expected=before.fingerprint(), operation_key='roll')
            turn = u.turn.model_copy(update={'user_text': 'Again', 'memory_snapshot_digest': rolled.fingerprint()})
            result = await u.service.understand(turn, rolled, prior_intent=context.intent)
            self.assertEqual(result.intent.status, 'resolved')
            self.assertEqual(result.intent.targets, (u.first,))
            self.assertEqual(result.intent.follow_up.parent_intent_digest, context.intent.fingerprint())
            with self.assertRaisesRegex(ValueError, 'parent'):
                await u.service.understand(turn, rolled, prior_intent=context.intent.model_copy(update={'objective': 'tampered'}))
