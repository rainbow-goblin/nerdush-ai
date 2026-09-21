"""Stage 7 engines in the real graph; external data and later stages are doubles."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from nerdush.app.engines import prepare_engines
from nerdush.app.lifecycle import prepare_turn_lifecycle
from nerdush.contracts.identity import Problem
from nerdush.contracts.lifecycle import (
    LifecyclePolicy,
    ModelCallCounts,
    RunIdentity,
    TurnRequest,
)
from nerdush.observability.progress import progress_scope
from nerdush.planning.compiler import PlanCompiler
from nerdush.turn.checks import LifecycleViolation
from nerdush.turn.graph import PHASES, LifecyclePorts, development_checkpointer

from tests.contracts.fixtures import ENGINES, NOW
from tests.engines.fixtures import Acquisition, Artifacts, Tools, fixture
from tests.planning.fixtures import changed_catalog
from tests.turn.fixtures import (
    Composer,
    Memory,
    Understanding,
    Validator,
    mutation_harness,
    resume_reply,
)


def lifecycle(h):
    return SimpleNamespace(f=h.f, policy=LifecyclePolicy(revision="test", max_investigation_rounds=3,
        io_timeout_seconds=2), request=TurnRequest(input=h.turn, authority=h.authority),
        identity=RunIdentity(scope=h.turn.scope, request_key=h.turn.request_key, actor_id=h.turn.actor_id),
        memory=Memory(h.request.memory), understanding=Understanding(h.intent), executor=h.runtime,
        composer=Composer(), validator=Validator())


def graph(h, saver=None, clock=None):
    return prepare_turn_lifecycle(LifecyclePorts(h.memory, h.understanding, h.f.compiler,
        h.executor, h.composer, h.validator), catalog=h.f.catalog.manifest.summary,
        planning_policy=h.f.policy, policy=h.policy, checkpointer=saver or development_checkpointer(),
        clock=clock or (lambda: NOW))


def mutation(*, clock=None, independent_second_step=False):
    h = mutation_harness()
    if independent_second_step:
        resources = h.f.catalog.manifest.resources[0]
        spec = next(a for a in resources.actions if a.action_id == "monitoring.change_host")
        spec = spec.model_copy(update={"steps": (spec.steps[0], spec.steps[0].model_copy(update={"step_id": "change_again"})),
                                      "result_step": "change_again"})
        resources = resources.model_copy(update={"schemas": (), "handlers": (),
            "actions": tuple(spec if a.action_id == spec.action_id else a for a in resources.actions)})
        catalog, turn, _, authority = changed_catalog(h.f, resources=resources)
        h.f.catalog, h.f.turn, h.f.authority = catalog, turn, authority
        h.f.compiler = PlanCompiler(catalog, h.f.policy)
        h.intent = h.intent.model_copy(update={"input_digest": turn.fingerprint()})
        h.understanding = Understanding(h.intent)
        h.request = TurnRequest(input=turn, authority=authority)
    h.artifacts = Artifacts()
    h.tools, h.acquisition = Tools(h.artifacts), Acquisition(h.artifacts)
    h.executor = prepare_engines(h.f.catalog, acquisition=h.acquisition, tools=h.tools,
        artifacts=h.artifacts, policy=fixture().policy, clock=clock or (lambda: NOW))
    return h


class EngineLifecycleTests(IsolatedAsyncioTestCase):
    async def test_graph_emits_advisory_phase_progress(self):
        h = fixture()
        life = lifecycle(h)
        events = []
        with progress_scope(events.append):
            state = await graph(life).run(life.request)
        self.assertEqual(state.status, "completed")
        self.assertEqual(
            tuple(event.phase for event in events if event.status == "started"),
            PHASES,
        )
        self.assertEqual(
            tuple(event.phase for event in events if event.status == "completed"),
            PHASES,
        )

    async def test_seven_real_strategies_use_unchanged_graph_and_finalization(self):
        topology = None
        for engine in ENGINES:
            h = fixture(engine, "E2" if engine == "consultation" else None)
            life = lifecycle(h)
            runtime = graph(life)
            state = await runtime.run(life.request)
            with self.subTest(engine=engine):
                self.assertEqual((state.status, state.problem), ("completed", None))
                self.assertEqual(state.plan.engine, engine)
                self.assertEqual(tuple(e.phase for e in state.trace), PHASES)
                self.assertEqual(state.model_used, ModelCallCounts())
                self.assertEqual(len(life.memory.commits), 1)
                self.assertEqual(life.memory.commits[0].outcome, state.outcome)
                self.assertEqual(len(life.composer.calls), 1)
                if topology is not None:
                    self.assertEqual(runtime.topology(), topology)
                topology = runtime.topology()

    async def test_e2_e3_e4_reach_composition_with_exact_policy_and_full_evidence(self):
        for level in ("E2", "E3", "E4"):
            h = fixture("consultation", level)
            life = lifecycle(h)
            state = await graph(life).run(life.request)
            request = life.composer.calls[0]
            with self.subTest(level=level):
                self.assertEqual(state.status, "completed")
                self.assertEqual(request.plan.model.profile_class, "consultation." + level)
                self.assertEqual(request.plan.requested_consultation, level)
                self.assertTrue(request.execution.context.live.complete)
                self.assertEqual(request.model_remaining.calls, h.plan.model.max_calls)
                self.assertEqual(len(h.acquisition.calls), 1)

    async def test_investigation_refreshes_only_failed_target_through_graph(self):
        h = fixture("investigation")
        failed = h.plan.steps[0].step_id
        h.acquisition.failures[failed] = Problem(code="temporary", message="Synthetic transient", retryable=True)
        h.acquisition.hook = lambda _, result: (h.acquisition.failures.clear(), result)[1]
        life = lifecycle(h)
        state = await graph(life).run(life.request)
        self.assertEqual(state.status, "completed")
        self.assertEqual(state.execution.status, "completed")
        self.assertEqual([c.step_ids for c in h.acquisition.calls], [tuple(s.step_id for s in h.plan.steps), (failed,)])
        self.assertEqual(sum(e.phase == "execute_plan" for e in state.trace), 2)
        self.assertEqual(len(life.understanding.calls), 1)
        self.assertEqual(len(life.composer.calls), 1)

    async def test_retryable_investigation_is_bounded_without_fake_final_answer(self):
        h = fixture("investigation")
        h.acquisition.failures[h.plan.steps[0].step_id] = Problem(code="temporary", message="Transient", retryable=True)
        life = lifecycle(h)
        state = await graph(life).run(life.request)
        self.assertEqual(state.problem.code, "investigation_round_budget_exhausted")
        self.assertEqual(len(h.acquisition.calls), 3)
        self.assertFalse(life.composer.calls or life.memory.commits)

    async def test_permanent_source_failure_reaches_common_failure_composition(self):
        h = fixture()
        h.acquisition.failures[h.plan.steps[0].step_id] = Problem(code="unavailable", message="Unavailable")
        life = lifecycle(h)
        state = await graph(life).run(life.request)
        self.assertEqual(state.status, "completed")
        self.assertEqual(state.execution.status, "failed")
        self.assertEqual(state.outcome.draft.outcome, "failure")
        self.assertEqual(len(h.acquisition.calls), 1)

    async def test_answer_repair_never_replays_deterministic_actions(self):
        h = fixture("action")
        life = lifecycle(h)
        # Action policy intentionally permits no automatic answer repair.
        life.validator.statuses = ["repair_required"]
        state = await graph(life).run(life.request)
        self.assertEqual(state.problem.code, "repair_budget_exhausted")
        self.assertEqual(len(h.tools.calls), 1)
        self.assertEqual(len(h.function_calls), 2)
        self.assertFalse(life.memory.commits)

    async def test_completed_turn_replay_does_not_reexecute_tools(self):
        h = fixture("action")
        life = lifecycle(h)
        runtime = graph(life)
        first = await runtime.run(life.request)
        self.assertEqual(await runtime.run(life.request), first)
        self.assertEqual(len(h.tools.calls), 1)
        self.assertEqual(len(life.memory.commits), 1)

    async def test_registered_mutation_requires_hitl_and_passes_bound_grant(self):
        h = mutation()
        runtime = graph(h)
        paused = await runtime.run(h.request)
        self.assertEqual(paused.status, "waiting_approval")
        self.assertFalse(h.tools.calls or h.artifacts.writes)
        done = await runtime.resume(h.identity, resume_reply(paused))
        self.assertEqual((done.status, done.execution.status), ("completed", "completed"))
        self.assertEqual(len(h.tools.calls), 1)
        call = h.tools.calls[0]
        self.assertEqual(call.invocation.approval_id, done.approval.approval_id)
        self.assertEqual(call.action.execution.approval, done.approval)
        self.assertEqual(call.invocation.plan_digest, paused.plan.fingerprint())
        with self.assertRaisesRegex(LifecycleViolation, "not_waiting"):
            await runtime.resume(h.identity, resume_reply(paused))
        self.assertEqual(len(h.tools.calls), 1)

    async def test_rejected_mutation_never_calls_adapter(self):
        h = mutation()
        runtime = graph(h)
        paused = await runtime.run(h.request)
        done = await runtime.resume(h.identity, resume_reply(paused, decision="rejected"))
        self.assertEqual(done.status, "cancelled")
        self.assertFalse(h.tools.calls or h.artifacts.writes or h.memory.commits)

    async def test_unknown_mutation_outcome_is_not_retried(self):
        h = mutation(independent_second_step=True)
        calls = []
        async def unknown(request):
            calls.append(request)
            raise RuntimeError("adapter did not confirm effect")
        h.tools.invoke_action_tool = unknown
        runtime = graph(h)
        paused = await runtime.run(h.request)
        done = await runtime.resume(h.identity, resume_reply(paused))
        self.assertEqual(done.execution.status, "failed")
        self.assertEqual(done.outcome.draft.outcome, "failure")
        self.assertEqual(len(calls), 1)
        self.assertTrue(any(write.data_type == "action_execution" and 'action_effect_uncertain' in write.payload.encoded
                            for write in h.artifacts.writes.values()))
        self.assertEqual(await runtime.run(h.request), done)
        self.assertEqual(len(calls), 1)

    async def test_cancelled_approved_action_requires_reconciliation_across_graph_rebuild(self):
        h = mutation()
        calls = []
        async def cancelled(request):
            calls.append(request)
            raise asyncio.CancelledError()
        h.tools.invoke_action_tool = cancelled
        saver = development_checkpointer()
        runtime = graph(h, saver)
        paused = await runtime.run(h.request)
        reply = resume_reply(paused)
        with self.assertRaises(asyncio.CancelledError):
            await runtime.resume(h.identity, reply)
        with self.assertRaisesRegex(LifecycleViolation, "requires_reconciliation"):
            await graph(h, saver).resume(h.identity, reply)
        self.assertEqual(len(calls), 1)
        self.assertFalse(h.memory.commits)

    async def test_expired_grant_during_action_prevents_later_work(self):
        now = [NOW]
        h = mutation(clock=lambda: now[0])
        # Adapter returns after approval expiry. No receipt/finalization may claim success.
        h.tools.hook = lambda _, result: (now.__setitem__(0, NOW + timedelta(seconds=10)), result)[1]
        runtime = graph(h, clock=lambda: now[0])
        paused = await runtime.run(h.request)
        reply = resume_reply(paused)
        reply = reply.model_copy(update={"grant": reply.grant.model_copy(update={"expires_at": NOW + timedelta(seconds=5)})})
        done = await runtime.resume(h.identity, reply)
        self.assertEqual(done.status, "failed")
        self.assertEqual(len(h.tools.calls), 1)
        self.assertFalse(h.memory.commits)
