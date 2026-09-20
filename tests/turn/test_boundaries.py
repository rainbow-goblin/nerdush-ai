"""Cross-owner integration and misleading phase-output regressions."""

import asyncio
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

from nerdush.app.configuration import read_configuration
from nerdush.contracts.intent import FollowUp
from nerdush.contracts.lifecycle import ModelCallCounts, TurnRequest
from nerdush.contracts.understanding import ExplicitUnderstanding
from nerdush.planning.compiler import PlanCompiler
from tests.contracts.fixtures import NOW, issue
from tests.turn.fixtures import harness
from tests.turn.test_lifecycle import GraphTestCase


class BoundaryTests(GraphTestCase):
    async def test_actual_understanding_and_planning_join_graph_with_one_ud_parse(self):
        from tests.understanding.fixtures import LANGUAGES, SHOW, fixture
        for language in LANGUAGES:
            u, h = fixture(), harness("action")
            h.f.turn = u.turn.model_copy(update={"language": language, "user_text": SHOW[language] + " node1"})
            h.f.catalog = u.catalog
            h.f.authority = h.f.authority.model_copy(update={"catalog_digest": u.catalog.fingerprint,
                                                             "targets": (u.first, u.second, u.collection)})
            h.f.policy = read_configuration(Path(__file__).resolve().parents[2] / "sources/config.yml").planning
            h.f.compiler = PlanCompiler(u.catalog, h.f.policy)
            h.request = TurnRequest(input=h.f.turn, authority=h.f.authority)
            h.understanding = u.service
            state = await self.graph(h).run(h.request)
            with self.subTest(language=language):
                self.assertEqual((state.status, state.problem), ("completed", None))
                self.assertEqual(state.plan.engine, "action")
                self.assertEqual(state.plan.targets, (u.first,))
                self.assertEqual(state.understanding.intent.source, "ud")
                self.assertEqual(len(u.parser.calls), 1)
                self.assertEqual(state.plan.steps[0].arguments.unpack(), {"target": "node1"})
                self.assertEqual(h.memory.commits[0].input.user_text, h.request.input.user_text)

    async def test_clarification_preserves_unresolved_obligations_without_running_tools(self):
        h = harness()
        h.understanding.intent = h.intent.model_copy(update={"status": "ambiguous", "kind": "clarification",
                                                             "problems": (issue("unknown_asset"),)})
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.status, "completed")
        self.assertEqual(state.plan.decision, "clarification")
        self.assertEqual(state.outcome.draft.outcome, "clarification")
        self.assertFalse(h.executor.calls[0].plan.steps)
        self.assertEqual(state.plan.model.mode, "forbidden")

    async def test_permission_denied_remains_explicit_clarification_without_authority(self):
        h = harness()
        h.request = h.request.model_copy(update={"authority": h.request.authority.model_copy(update={"permission_ids": ()})})
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.status, "completed")
        self.assertEqual(state.plan.decision, "denied")
        self.assertFalse(state.plan.steps)
        self.assertFalse(state.plan.permitted_tools)

    async def test_follow_up_requires_exact_canonical_parent_intent(self):
        h = harness()
        h.understanding.intent = h.intent.model_copy(update={"follow_up": FollowUp(mode="continue",
            parent_turn_id=h.f.f.memory.turns[-1].turn_id, parent_intent_digest="0" * 64)})
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.problem.code, "follow_up_parent_binding_mismatch")
        self.assertFalse(h.executor.calls)

    async def test_explicit_consultation_cannot_be_silently_downgraded(self):
        h = harness()
        h.request = h.request.model_copy(update={"explicit": ExplicitUnderstanding(consultation="E4")})
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.problem.code, "explicit_consultation_changed")
        self.assertFalse(h.executor.calls)

    async def test_compiler_cannot_invent_a_different_actor_authority(self):
        h = harness()
        compile_plan = h.f.compiler.compile
        h.f.compiler.compile = lambda *args: compile_plan(*args).model_copy(update={"actor_id": "other"})
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.problem.code, "plan_authority_mismatch")
        self.assertFalse(h.executor.calls)

    async def test_compiler_cannot_increase_model_or_deadline_budgets(self):
        for field in ("model", "limits"):
            h = harness()
            compile_plan = h.f.compiler.compile
            def forged(*args):
                plan = compile_plan(*args)
                value = plan.model.model_copy(update={"max_calls": 100}) if field == "model" else plan.limits.model_copy(update={"deadline_ms": 999999})
                return plan.model_copy(update={field: value})
            h.f.compiler.compile = forged
            state = await self.graph(h).run(h.request)
            self.assertEqual(state.problem.code, "plan_exceeds_operator_policy")
            self.assertFalse(h.executor.calls)

    async def test_stale_completion_cannot_claim_success_with_old_as_of(self):
        h = harness()
        now = [NOW]
        execute = h.executor.execute_round
        async def elapsed(request):
            response = await execute(request)
            now[0] += timedelta(seconds=31)
            return response
        h.executor.execute_round = elapsed
        state = await self.graph(h, clock=lambda: now[0]).run(h.request)
        self.assertEqual(state.problem.code, "evidence_stale_at_completion")
        self.assertFalse(h.composer.calls)

    async def test_false_completion_time_is_rejected(self):
        h = harness()
        execute = h.executor.execute_round
        async def future(request):
            response = await execute(request)
            context = response.result.context
            changed = context.model_copy(update={"live": context.live.model_copy(update={"as_of": NOW + timedelta(seconds=1)})})
            return response.model_copy(update={"result": response.result.model_copy(update={"context": changed})})
        h.executor.execute_round = future
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.problem.code, "execution_completion_time_mismatch")

    async def test_incomplete_evidence_allows_deterministic_failure_but_no_model(self):
        for model_calls in (0, 1):
            h = harness()
            execute = h.executor.execute_round
            async def failed(request):
                response = await execute(request)
                result = response.result
                return response.model_copy(update={"result": result.model_copy(update={"status": "failed",
                    "problems": (issue(),), "context": result.context.model_copy(update={
                        "live": result.context.live.model_copy(update={"observations": ()})})})})
            h.executor.execute_round = failed
            h.composer.used = ModelCallCounts(calls=model_calls)
            state = await self.graph(h).run(h.request)
            self.assertEqual(h.composer.calls[0].model_remaining, ModelCallCounts())
            if model_calls:
                self.assertEqual(state.problem.code, "model_budget_exceeded")
                self.assertFalse(h.memory.commits)
            else:
                self.assertEqual(state.status, "completed")
                self.assertEqual(state.outcome.draft.outcome, "failure")

    async def test_validator_cannot_turn_incomplete_execution_into_success(self):
        h = harness()
        execute, compose = h.executor.execute_round, h.composer.compose
        async def failed(request):
            response = await execute(request)
            return response.model_copy(update={"result": response.result.model_copy(update={"status": "failed", "problems": (issue(),)})})
        async def misleading(request):
            response = await compose(request)
            return response.model_copy(update={"draft": response.draft.model_copy(update={"outcome": "complete"})})
        h.executor.execute_round, h.composer.compose = failed, misleading
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.status, "failed")
        self.assertEqual(state.trace[-1].phase, "validate_outcome")
        self.assertFalse(h.memory.commits)

    async def test_memory_compare_and_swap_failure_does_not_trigger_reexecution(self):
        h = harness()
        h.memory.commit = AsyncMock(side_effect=ValueError("memory_revision_changed"))
        graph = self.graph(h)
        state = await graph.run(h.request)
        self.assertEqual(state.problem.code, "persistence_requires_reconciliation")
        await graph.run(h.request)
        self.assertEqual(h.memory.commit.await_count, 1)
        self.assertEqual(len(h.executor.calls), 1)

    async def test_io_timeout_stops_before_understanding(self):
        h = harness()
        async def blocked(scope):
            await asyncio.Event().wait()
        h.memory.load = blocked
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.problem.code, "phase_timeout")
        self.assertFalse(h.understanding.calls)

    async def test_provenance_may_cite_scoped_canonical_history_and_archive(self):
        for kind in ("attachment", "archive"):
            h = harness("provenance")
            reference = h.f.f.ref("history-proof")
            memory = h.f.f.memory
            if kind == "attachment":
                memory = memory.model_copy(update={"turns": (
                    memory.turns[0].model_copy(update={"attachment_refs": (reference,)}),)})
            else:
                memory = memory.model_copy(update={"retrieved_segments": (reference,)})
            h.f.f.memory = h.memory.snapshot = memory
            turn = h.f.turn.model_copy(update={"memory_snapshot_digest": memory.fingerprint()})
            h.request = h.request.model_copy(update={"input": turn})
            h.understanding.intent = h.intent.model_copy(update={"input_digest": turn.fingerprint()})
            compose = h.composer.compose
            async def cite(request):
                response = await compose(request)
                return response.model_copy(update={"draft": response.draft.model_copy(update={"evidence_refs": (reference,)})})
            h.composer.compose = cite
            state = await self.graph(h).run(h.request)
            self.assertEqual((state.status, state.problem), ("completed", None))
            self.assertEqual(state.outcome.draft.evidence_refs, (reference,))
            self.assertEqual(state.execution.context.live.observations, ())

    async def test_history_reference_does_not_fill_missing_live_requirements(self):
        h = harness()
        reference = h.f.f.ref("history-proof")
        memory = h.f.f.memory.model_copy(update={"retrieved_segments": (reference,)})
        h.f.f.memory = h.memory.snapshot = memory
        turn = h.f.turn.model_copy(update={"memory_snapshot_digest": memory.fingerprint()})
        h.request = h.request.model_copy(update={"input": turn})
        h.understanding.intent = h.intent.model_copy(update={"input_digest": turn.fingerprint()})
        execute, compose = h.executor.execute_round, h.composer.compose
        async def incomplete(request):
            response = await execute(request)
            result = response.result
            return response.model_copy(update={"result": result.model_copy(update={"status": "failed",
                "problems": (issue(),), "context": result.context.model_copy(update={
                    "live": result.context.live.model_copy(update={"observations": ()})})})})
        async def misleading(request):
            response = await compose(request)
            return response.model_copy(update={"draft": response.draft.model_copy(update={
                "outcome": "complete", "evidence_refs": (reference,)})})
        h.executor.execute_round, h.composer.compose = incomplete, misleading
        state = await self.graph(h).run(h.request)
        self.assertEqual(state.status, "failed")
        self.assertEqual(state.trace[-1].phase, "validate_outcome")
        self.assertFalse(h.memory.commits)
