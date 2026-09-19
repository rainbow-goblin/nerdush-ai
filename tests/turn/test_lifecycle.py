"""Real LangGraph lifecycle, authority boundaries, and effect/replay regressions."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from nerdush.app.lifecycle import lifecycle_policy, prepare_turn_lifecycle
from nerdush.contracts.base import digest
from nerdush.contracts.invariants import check_outcome
from nerdush.contracts.lifecycle import ModelCallCounts, RunIdentity, TurnRequest
from nerdush.contracts.understanding import UnderstandingResult
from nerdush.turn.checks import LifecycleViolation
from nerdush.turn.graph import PHASES, LifecyclePorts, TurnLifecycle, development_checkpointer
from tests.contracts.fixtures import ENGINES, NOW
from tests.turn.fixtures import harness, mutation_harness, resume_reply


class GraphTestCase(IsolatedAsyncioTestCase):
    def graph(self, h, *, saver=None, clock=None, **ports):
        h.ports = LifecyclePorts(h.memory, h.understanding, h.f.compiler, h.executor, h.composer, h.validator)
        h.ports = replace(h.ports, **ports)
        return prepare_turn_lifecycle(h.ports, catalog=h.f.catalog.manifest.summary, planning_policy=h.f.policy,
            policy=h.policy, checkpointer=saver or development_checkpointer(), clock=clock or (lambda: NOW))


class LifecycleTests(GraphTestCase):
    async def test_all_seven_engines_have_the_same_complete_lifecycle(self):
        topology = None
        for engine in ENGINES:
            h = harness(engine, "E2" if engine == "consultation" else None)
            graph = self.graph(h)
            state = await graph.run(h.request)
            with self.subTest(engine=engine):
                self.assertEqual((state.status, state.problem), ("completed", None))
                self.assertEqual(state.plan.engine, engine)
                self.assertEqual(tuple(e.phase for e in state.trace), PHASES)
                self.assertEqual(len(h.memory.commits), 1)
                self.assertEqual(h.memory.commits[0].input.user_text, h.request.input.user_text)
                self.assertEqual(h.memory.commits[0].outcome, state.outcome)
                self.assertEqual(state.memory, h.f.f.memory)
                self.assertEqual(state.model_used, ModelCallCounts())
                check_outcome(state.plan, state.execution, state.outcome)
                if topology is not None:
                    self.assertEqual(graph.topology(), topology)
                topology = graph.topology()

    async def test_consultation_levels_keep_policy_and_identical_evidence_baseline(self):
        states = []
        for level in ("E2", "E3", "E4"):
            h = harness("consultation", level)
            states.append(await self.graph(h).run(h.request))
        self.assertEqual([s.plan.requested_consultation for s in states], ["E2", "E3", "E4"])
        self.assertEqual(len({s.plan.model.profile_class for s in states}), 3)
        self.assertEqual(states[0].plan.evidence, states[1].plan.evidence)
        self.assertEqual(states[0].plan.evidence, states[2].plan.evidence)

    async def test_topology_has_only_lifecycle_phases_and_the_two_allowed_loops(self):
        graph = self.graph(harness())
        self.assertEqual(set(graph.topology()), {
            ("__start__", "intake"), ("intake", "understand_turn"), ("intake", "__end__"),
            ("understand_turn", "compile_plan"), ("understand_turn", "__end__"),
            ("compile_plan", "execute_plan"), ("compile_plan", "__end__"),
            ("execute_plan", "execute_plan"), ("execute_plan", "compose_answer"), ("execute_plan", "__end__"),
            ("compose_answer", "validate_outcome"), ("compose_answer", "__end__"),
            ("validate_outcome", "compose_answer"), ("validate_outcome", "persist_turn"),
            ("validate_outcome", "__end__"), ("persist_turn", "__end__")})

    async def test_repair_recomposes_without_reunderstanding_planning_or_execution(self):
        h = harness()
        h.validator.statuses = ["repair_required", "accepted"]
        compiler = Mock(wraps=h.f.compiler)
        state = await self.graph(h, compiler=compiler).run(h.request)
        self.assertEqual(state.status, "completed")
        self.assertEqual([r.attempt for r in h.composer.calls], [0, 1])
        self.assertEqual(h.composer.calls[1].previous_draft, h.validator.calls[0][2])
        self.assertEqual(h.composer.calls[1].feedback.status, "repair_required")
        self.assertEqual(len(h.understanding.calls), 1)
        compiler.compile.assert_called_once()
        self.assertEqual(len(h.executor.calls), 1)
        self.assertEqual([e.phase for e in state.trace][-5:], ["compose_answer", "validate_outcome",
                                                              "compose_answer", "validate_outcome", "persist_turn"])
        self.assertEqual(h.memory.commits[0].outcome.draft.text, "Synthetic validated answer 1")

    async def test_repair_budget_exhaustion_does_not_commit_any_attempt(self):
        h = harness()
        h.validator.statuses = ["repair_required"]
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.status, "rejected")
        self.assertEqual(state.problem.code, "repair_budget_exhausted")
        self.assertEqual(len(h.composer.calls), state.plan.limits.max_repair_attempts + 1)
        self.assertFalse(h.memory.commits)

    async def test_explicit_validation_rejection_does_not_repair(self):
        h = harness()
        h.validator.statuses = ["rejected"]
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.status, "rejected")
        self.assertEqual(len(h.composer.calls), 1)
        self.assertFalse(h.memory.commits)

    async def test_investigation_collects_only_requested_authorized_steps(self):
        h = harness("investigation")
        h.executor.more = 1
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.status, "completed")
        first, second = h.executor.calls
        self.assertEqual(first.plan, second.plan)
        self.assertEqual(second.additional_step_ids, (state.plan.steps[0].step_id,))
        self.assertIsNotNone(second.previous)
        self.assertEqual(first.deadline_at, second.deadline_at)
        self.assertNotEqual(first.operation_key, second.operation_key)
        self.assertEqual(state.execution_rounds, 2)
        self.assertEqual(len(h.composer.calls), 1)
        self.assertEqual(len(h.understanding.calls), 1)

    async def test_investigation_loop_is_bounded_and_does_not_commit_on_exhaustion(self):
        h = harness("investigation")
        h.executor.more = 100
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.problem.code, "investigation_round_budget_exhausted")
        self.assertEqual(len(h.executor.calls), h.policy.max_investigation_rounds)
        self.assertFalse(h.composer.calls)
        self.assertFalse(h.memory.commits)

    async def test_query_cannot_promote_itself_to_investigation(self):
        h = harness()
        h.executor.more = 1
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.problem.code, "additional_evidence_not_authorized")
        self.assertEqual(len(h.executor.calls), 1)
        self.assertFalse(h.memory.commits)

    async def test_unplanned_additional_acquisition_is_rejected(self):
        h = harness("investigation")
        execute = h.executor.execute_round
        async def corrupt(request):
            return (await execute(request)).model_copy(update={"additional_step_ids": ("unplanned",)})
        h.executor.execute_round = corrupt
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.problem.code, "unplanned_additional_evidence")
        self.assertEqual(len(h.executor.calls), 1)

    async def test_round_cannot_drop_unrelated_evidence(self):
        h = harness("investigation")
        h.executor.more = 1
        execute = h.executor.execute_round
        async def corrupt(request):
            response = await execute(request)
            if request.round_index == 0:
                return response
            live = response.result.context.live
            # Preserve completeness, but replace provenance of the other target.
            observations = list(live.observations)
            refreshed = {a.requirement_id for a in request.plan.assignments if a.step_id in request.additional_step_ids}
            other = next(i for i, item in enumerate(observations) if item.requirement_id not in refreshed)
            observations[other] = observations[other].model_copy(update={"source": "replaced"})
            result = response.result.model_copy(update={"context": response.result.context.model_copy(update={
                "live": live.model_copy(update={"observations": tuple(observations)})})})
            return response.model_copy(update={"result": result})
        h.executor.execute_round = corrupt
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.problem.code, "unrelated_evidence_changed")
        self.assertFalse(h.memory.commits)

    async def test_model_budget_is_cumulative_across_execution_and_repair(self):
        h = harness()
        h.executor.used = ModelCallCounts(calls=1)
        h.composer.used = ModelCallCounts(calls=1)
        h.validator.statuses = ["repair_required", "accepted"]
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.problem.code, "model_budget_exceeded")
        self.assertEqual(h.composer.calls[0].model_remaining.calls, 1)
        self.assertEqual(h.composer.calls[1].model_remaining.calls, 0)
        self.assertFalse(h.memory.commits)

    async def test_deterministic_plan_cannot_report_hidden_model_call(self):
        h = harness("action")
        h.executor.used = ModelCallCounts(calls=1)
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.problem.code, "model_budget_exceeded")
        self.assertFalse(h.memory.commits)

    async def test_model_tool_budget_does_not_limit_internal_evidence_rounds(self):
        h = harness("investigation")
        h.executor.more = 1
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.plan.model.max_tool_calls, 0)
        self.assertEqual(state.status, "completed")
        self.assertEqual(state.execution_rounds, 2)

    async def test_duplicate_delivery_returns_checkpoint_without_repeating_effects(self):
        h = harness()
        graph = self.graph(h)
        first = await graph.run(h.request)
        second = await graph.run(h.request)
        self.assertEqual(first, second)
        self.assertEqual(h.memory.loads, 1)
        self.assertEqual(len(h.executor.calls), 1)
        self.assertEqual(len(h.memory.commits), 1)

    async def test_concurrent_same_process_delivery_executes_once(self):
        h = harness()
        graph = self.graph(h)
        first, second = await asyncio.gather(graph.run(h.request), graph.run(h.request))
        self.assertEqual(first, second)
        self.assertEqual(len(h.executor.calls), 1)
        self.assertEqual(len(h.memory.commits), 1)

    async def test_request_key_cannot_be_reused_for_different_text(self):
        h = harness()
        graph = self.graph(h)
        await graph.run(h.request)
        changed = h.request.model_copy(update={"input": h.request.input.model_copy(update={"user_text": "Different"})})
        with self.assertRaisesRegex(LifecycleViolation, "payload_conflict"):
            await graph.run(changed)
        self.assertEqual(len(h.executor.calls), 1)

    async def test_other_actor_cannot_read_existing_checkpoint(self):
        h = harness()
        graph = self.graph(h)
        await graph.run(h.request)
        with self.assertRaisesRegex(LifecycleViolation, "identity_mismatch"):
            await graph.inspect(h.identity.model_copy(update={"actor_id": "other"}))

    async def test_other_scope_does_not_resolve_checkpoint(self):
        h = harness()
        graph = self.graph(h)
        await graph.run(h.request)
        identity = h.identity.model_copy(update={"scope": h.identity.scope.model_copy(update={"tenant_id": "other"})})
        self.assertIsNone(await graph.inspect(identity))

    async def test_checkpoint_content_contains_only_json_not_pickled_contracts(self):
        h = harness()
        saver = development_checkpointer()
        graph = self.graph(h, saver=saver)
        await graph.run(h.request)
        checkpoint = await saver.aget_tuple(graph._config(h.identity))
        payload = checkpoint.checkpoint["channel_values"]["payload"]
        self.assertIsInstance(payload, str)
        self.assertIn('"schema_id":"nerdush.turn-state/v2"', payload)
        self.assertNotIn(h.request.input.user_text, graph._config(h.identity)["configurable"]["thread_id"])

    async def test_each_phase_exception_stops_downstream_work_and_is_sanitized(self):
        locations = [("memory", "load", "intake", True), ("understanding", "understand", "understand_turn", True),
            ("compiler", "compile", "compile_plan", False), ("executor", "execute_round", "execute_plan", True),
            ("composer", "compose", "compose_answer", True), ("validator", "validate", "validate_outcome", False),
            ("memory", "commit", "persist_turn", True)]
        for owner, method, phase, asynchronous in locations:
            h = harness()
            port = h.f.compiler if owner == "compiler" else getattr(h, owner)
            setattr(port, method, (AsyncMock if asynchronous else Mock)(side_effect=RuntimeError("SECRET_EXCEPTION_PAYLOAD")))
            state = await self.graph(h).run(h.request)
            with self.subTest(phase=phase):
                self.assertEqual(state.status, "failed")
                self.assertEqual(state.trace[-1].phase, phase)
                self.assertNotIn("SECRET_EXCEPTION_PAYLOAD", state.canonical_json())
                self.assertFalse(h.memory.commits)

    async def test_memory_snapshot_mismatch_stops_before_understanding(self):
        h = harness()
        h.memory.snapshot = h.memory.snapshot.model_copy(update={"segment_id": "other"})
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.problem.code, "intake_memory_mismatch")
        self.assertFalse(h.understanding.calls)

    async def test_execution_cannot_return_other_plan_or_memory(self):
        for variant in ("plan", "memory", "request"):
            h = harness()
            execute = h.executor.execute_round
            async def corrupt(request):
                response = await execute(request)
                result = response.result
                if variant == "request":
                    return response.model_copy(update={"request_digest": "0" * 64})
                if variant == "plan":
                    result = result.model_copy(update={"plan_digest": "0" * 64})
                else:
                    result = result.model_copy(update={"context": result.context.model_copy(update={
                        "memory": result.context.memory.model_copy(update={"segment_id": "other"})})})
                return response.model_copy(update={"result": result})
            h.executor.execute_round = corrupt
            state = await self.graph(h).run(h.request)
            with self.subTest(variant=variant):
                self.assertEqual(state.status, "failed")
                self.assertFalse(h.composer.calls)

    async def test_validation_cannot_accept_different_draft_or_attempt(self):
        for field, value in (("draft_digest", "0" * 64), ("attempt", 1)):
            h = harness()
            validate = h.validator.validate
            async def corrupt(request):
                response = await validate(request)
                return response.model_copy(update={"verdict": response.verdict.model_copy(update={field: value})})
            h.validator.validate = corrupt
            state = await self.graph(h).run(h.request)
            self.assertEqual(state.problem.code, "validation_binding_mismatch")
            self.assertFalse(h.memory.commits)

    async def test_composer_cannot_invent_provenance(self):
        h = harness()
        compose = h.composer.compose
        async def corrupt(request):
            response = await compose(request)
            return response.model_copy(update={"draft": response.draft.model_copy(update={
                "evidence_refs": (h.f.f.ref("invented"),)})})
        h.composer.compose = corrupt
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.problem.code, "draft_invented_evidence_reference")
        self.assertFalse(h.validator.calls)

    async def test_invalid_persistence_receipt_requires_reconciliation(self):
        h = harness()
        commit = h.memory.commit
        async def corrupt(request, *, context):
            receipt = await commit(request, context=context)
            return receipt.model_copy(update={"commit_digest": "0" * 64})
        h.memory.commit = corrupt
        graph = self.graph(h)
        state = await graph.run(h.request)
        self.assertEqual(state.problem.code, "persistence_requires_reconciliation")
        self.assertIsNone(state.receipt)
        await graph.run(h.request)
        self.assertEqual(len(h.memory.commits), 1)

    async def test_expired_authority_stops_before_memory_read(self):
        h = harness()
        state = await self.graph(h, clock=lambda: NOW + timedelta(hours=2)).run(h.request)
        self.assertEqual(state.problem.code, "authority_not_current")
        self.assertEqual(h.memory.loads, 0)

    async def test_execution_deadline_covers_composition_and_is_not_reset(self):
        h = harness("conversation")
        now = [NOW]
        execute = h.executor.execute_round
        async def delayed(request):
            response = await execute(request)
            now[0] = request.deadline_at + timedelta(seconds=1)
            return response
        h.executor.execute_round = delayed
        state = await self.graph(h, clock=lambda: now[0]).run(h.request)
        self.assertEqual(state.problem.code, "turn_execution_deadline_exceeded")
        self.assertFalse(h.memory.commits)

    async def test_cancellation_is_not_swallowed_or_automatically_reexecuted(self):
        h = harness()
        h.executor.execute_round = AsyncMock(side_effect=asyncio.CancelledError())
        graph = self.graph(h)
        with self.assertRaises(asyncio.CancelledError):
            await graph.run(h.request)
        with self.assertRaisesRegex(LifecycleViolation, "requires_reconciliation"):
            await graph.run(h.request)
        self.assertEqual(h.executor.execute_round.await_count, 1)
        self.assertFalse(h.memory.commits)

    async def test_operator_config_is_explicit(self):
        policy = lifecycle_policy(Path(__file__).resolve().parents[2] / "config/v2/lifecycle.json")
        self.assertEqual(policy.max_investigation_rounds, 3)
        h = harness()
        self.graph(h)
        with self.assertRaisesRegex(ValueError, "explicit_checkpointer"):
            TurnLifecycle(h.ports, catalog=h.f.catalog.manifest.summary, planning_policy=h.f.policy,
                          policy=h.policy, checkpointer=None)


class ApprovalTests(GraphTestCase):
    async def test_approval_interrupt_happens_before_execution_and_resumes_same_plan(self):
        h = mutation_harness()
        graph = self.graph(h)
        paused = await graph.run(h.request)
        self.assertEqual(paused.status, "waiting_approval")
        self.assertEqual(tuple(e.phase for e in paused.trace), PHASES[:3])
        self.assertFalse(h.executor.calls)
        self.assertFalse(h.memory.commits)
        self.assertEqual(await graph.run(h.request), paused)
        state = await graph.resume(h.identity, resume_reply(paused))
        self.assertEqual(state.status, "completed")
        self.assertEqual(state.plan, paused.plan)
        self.assertEqual(len(h.executor.calls), 1)
        self.assertEqual(h.executor.calls[0].approval, state.approval)
        self.assertEqual(len(h.understanding.calls), 1)

    async def test_approval_rejection_is_terminal_without_executor_or_commit(self):
        h = mutation_harness()
        graph = self.graph(h)
        paused = await graph.run(h.request)
        state = await graph.resume(h.identity, resume_reply(paused, decision="rejected"))
        self.assertEqual(state.status, "cancelled")
        self.assertEqual(state.problem.code, "approval_rejected")
        self.assertFalse(h.executor.calls)
        self.assertFalse(h.memory.commits)

    async def test_wrong_actor_plan_challenge_or_request_cannot_resume(self):
        for field in ("actor", "plan", "challenge", "request", "scope"):
            h = mutation_harness()
            graph = self.graph(h)
            paused = await graph.run(h.request)
            reply = resume_reply(paused)
            if field == "actor":
                reply = reply.model_copy(update={"grant": reply.grant.model_copy(update={"actor_id": "other"})})
            elif field == "plan":
                reply = reply.model_copy(update={"grant": reply.grant.model_copy(update={"plan_digest": "0" * 64})})
            elif field == "scope":
                reply = reply.model_copy(update={"grant": reply.grant.model_copy(update={
                    "scope": reply.grant.scope.model_copy(update={"tenant_id": "other"})})})
            else:
                reply = reply.model_copy(update={field + ("_id" if field == "challenge" else "_digest"): "0" * 64})
            with self.subTest(field=field), self.assertRaises(LifecycleViolation):
                await graph.resume(h.identity, reply)
            self.assertEqual(await graph.inspect(h.identity), paused)
            self.assertFalse(h.executor.calls)

    async def test_expired_or_future_approval_cannot_resume(self):
        for delta in (-600, 600):
            h = mutation_harness()
            graph = self.graph(h)
            paused = await graph.run(h.request)
            reply = resume_reply(paused)
            reply = reply.model_copy(update={"grant": reply.grant.model_copy(update={
                "decided_at": NOW + timedelta(seconds=delta), "expires_at": NOW + timedelta(seconds=delta + 60)})})
            with self.assertRaisesRegex(LifecycleViolation, "approval_not_current"):
                await graph.resume(h.identity, reply)
            self.assertFalse(h.executor.calls)

    async def test_expired_authority_cannot_be_renewed_by_approval(self):
        h = mutation_harness()
        now = [NOW]
        graph = self.graph(h, clock=lambda: now[0])
        paused = await graph.run(h.request)
        now[0] += timedelta(hours=2)
        reply = resume_reply(paused)
        reply = reply.model_copy(update={"grant": reply.grant.model_copy(update={
            "decided_at": now[0], "expires_at": now[0] + timedelta(minutes=1)})})
        with self.assertRaisesRegex(LifecycleViolation, "authority_not_current"):
            await graph.resume(h.identity, reply)
        self.assertFalse(h.executor.calls)

    async def test_consumed_approval_cannot_execute_again(self):
        h = mutation_harness()
        graph = self.graph(h)
        paused = await graph.run(h.request)
        reply = resume_reply(paused)
        await graph.resume(h.identity, reply)
        with self.assertRaisesRegex(LifecycleViolation, "not_waiting"):
            await graph.resume(h.identity, reply)
        self.assertEqual(len(h.executor.calls), 1)

    async def test_cancelled_approved_execution_cannot_be_resumed_twice(self):
        h = mutation_harness()
        h.executor.execute_round = AsyncMock(side_effect=asyncio.CancelledError())
        saver = development_checkpointer()
        graph = self.graph(h, saver=saver)
        paused = await graph.run(h.request)
        reply = resume_reply(paused)
        with self.assertRaises(asyncio.CancelledError):
            await graph.resume(h.identity, reply)
        rebuilt = self.graph(h, saver=saver)
        with self.assertRaisesRegex(LifecycleViolation, "requires_reconciliation"):
            await rebuilt.resume(h.identity, reply)
        with self.assertRaisesRegex(LifecycleViolation, "requires_reconciliation"):
            await rebuilt.run(h.request)
        self.assertEqual(h.executor.execute_round.await_count, 1)
        self.assertFalse(h.memory.commits)

    async def test_rebuilt_graph_resumes_checkpoint_without_rerunning_prior_nodes(self):
        h = mutation_harness()
        saver = development_checkpointer()
        first = self.graph(h, saver=saver)
        paused = await first.run(h.request)
        second = self.graph(h, saver=saver)
        state = await second.resume(h.identity, resume_reply(paused))
        self.assertEqual(state.status, "completed")
        self.assertEqual(h.memory.loads, 1)
        self.assertEqual(len(h.understanding.calls), 1)

    async def test_changed_policy_cannot_silently_resume_old_checkpoint(self):
        h = mutation_harness()
        saver = development_checkpointer()
        paused = await self.graph(h, saver=saver).run(h.request)
        h.policy = h.policy.model_copy(update={"revision": "changed"})
        replacement = self.graph(h, saver=saver)
        with self.assertRaisesRegex(LifecycleViolation, "snapshot_changed"):
            await replacement.resume(h.identity, resume_reply(paused))
        self.assertFalse(h.executor.calls)

    async def test_raw_state_update_or_goto_is_not_an_accepted_resume(self):
        h = mutation_harness()
        graph = self.graph(h)
        await graph.run(h.request)
        with self.assertRaises(ValueError):
            await graph.resume(h.identity, {"update": {"status": "running"}, "goto": "persist_turn"})
        self.assertFalse(h.executor.calls)
