"""Engine behavior, exact scope, source failures and continuation boundaries."""

import asyncio
from datetime import timedelta
from unittest import IsolatedAsyncioTestCase

from nerdush.contracts.base import digest
from nerdush.contracts.context import KnowledgeBundle
from nerdush.contracts.engine_checks import EngineViolation
from nerdush.contracts.engines import AcquisitionRequest, AcquisitionResult
from nerdush.contracts.identity import Problem, TargetRef, TimeWindow
from nerdush.contracts.invariants import check_execution
from nerdush.contracts.lifecycle import ModelCallCounts
from nerdush.contracts.policy import KnowledgePolicy
from tests.contracts.fixtures import ENGINES, NOW
from tests.engines.fixtures import fixture, replan, rebuild
from tests.planning.fixtures import with_engine_policy


class ExecutionTests(IsolatedAsyncioTestCase):
    async def test_all_engine_families_obey_same_execution_contract(self):
        for engine in ENGINES:
            h = fixture(engine, "E2" if engine == "consultation" else None)
            response = await h.runtime.execute_round(h.request)
            with self.subTest(engine=engine):
                check_execution(h.plan, response.result)
                self.assertEqual(response.request_digest, h.request.fingerprint())
                self.assertEqual(response.used, ModelCallCounts())
                self.assertEqual(response.result.context.memory, h.request.memory)
                self.assertEqual(response.result.status, "clarification" if engine == "clarification" else "completed")

    async def test_host_query_collects_exact_canonical_targets(self):
        h = fixture()
        replan(h, intent=h.intent.model_copy(update={"targets": h.intent.targets[:1]}))
        result = (await h.runtime.execute_round(h.request)).result
        self.assertEqual(result.context.live.coverage, "complete")
        self.assertEqual({o.key.target_id for o in result.context.live.observations}, {"host:A"})
        self.assertEqual(h.acquisition.calls[0].step_ids, (h.plan.steps[0].step_id,))

    async def test_group_query_retains_typed_selector(self):
        h = fixture()
        replan(h, intent=h.intent.model_copy(update={"targets": (h.f.fleet,)}))
        result = (await h.runtime.execute_round(h.request)).result
        self.assertEqual(result.status, "completed")
        self.assertEqual(h.acquisition.calls[0].execution.plan.targets, (h.f.fleet,))
        self.assertEqual(result.context.live.observations[0].key.target_id, "fleet:all")

    async def test_328_targets_are_one_complete_batch_despite_zero_model_tool_budget(self):
        h = fixture()
        targets = tuple(TargetRef(target_id=f"host:{i}", canonical_name=f"node{i}", entity_type="host",
                                  identity_source="synthetic") for i in range(328))
        replan(h, intent=h.intent.model_copy(update={"targets": targets}),
               authority=h.authority.model_copy(update={"targets": targets}))
        result = await h.runtime.execute_round(h.request)
        self.assertEqual(h.plan.model.max_tool_calls, 0)
        self.assertEqual(len(h.acquisition.calls), 1)
        self.assertEqual(len(h.acquisition.calls[0].step_ids), 328)
        self.assertEqual(len(result.result.steps), 328)
        self.assertEqual(len(result.result.context.live.observations), 328)
        self.assertTrue(result.result.context.live.complete)
        self.assertEqual(result.used.tool_calls, 0)

    async def test_consultation_levels_preserve_profile_and_common_baseline(self):
        results = []
        for level in ("E2", "E3", "E4"):
            h = fixture("consultation", level)
            result = await h.runtime.execute_round(h.request)
            self.assertEqual(result.result.status, "completed")
            self.assertEqual(h.acquisition.calls[0].execution.plan.model.consultation_level, level)
            self.assertEqual(h.plan.model.profile_class, "consultation." + level)
            self.assertEqual(result.used.calls, 0)  # final model work belongs to composition
            results.append(result.result.context.live)
        self.assertEqual(results[0].requirements, results[1].requirements)
        self.assertEqual(results[1].requirements, results[2].requirements)

    async def test_conversation_does_not_call_infrastructure_or_artifacts(self):
        h = fixture("conversation")
        result = await h.runtime.execute_round(h.request)
        self.assertEqual(result.result.status, "completed")
        self.assertFalse(h.acquisition.calls or h.tools.calls or h.artifacts.writes)

    async def test_denial_is_not_a_user_resolvable_clarification(self):
        h = fixture()
        replan(h, authority=h.authority.model_copy(update={"targets": ()}))
        self.assertEqual(h.plan.decision, "denied")
        result = await h.runtime.execute_round(h.request)
        self.assertEqual(result.result.status, "failed")
        self.assertEqual(result.result.problems, h.plan.problems)
        self.assertFalse(h.acquisition.calls or h.tools.calls)

    async def test_provenance_has_no_new_live_evidence(self):
        h = fixture("provenance")
        result = await h.runtime.execute_round(h.request)
        self.assertEqual(result.result.context.memory, h.request.memory)
        self.assertFalse(result.result.context.live.observations or h.acquisition.calls)

    async def test_provenance_without_history_is_explicitly_unavailable(self):
        h = fixture("provenance")
        memory = h.request.memory.model_copy(update={"turns": (), "retrieved_segments": ()})
        turn = h.turn.model_copy(update={"memory_snapshot_digest": memory.fingerprint()})
        replan(h, memory=memory, turn=turn, intent=h.intent.model_copy(update={"input_digest": turn.fingerprint()}))
        result = await h.runtime.execute_round(h.request)
        self.assertEqual(result.result.status, "failed")
        self.assertEqual(result.result.problems[0].code, "provenance_unavailable")

    async def test_missing_host_evidence_is_not_satisfied_by_another_host(self):
        h = fixture()
        h.acquisition.failures[h.plan.steps[1].step_id] = Problem(code="source_failed", message="Controlled failure")
        result = await h.runtime.execute_round(h.request)
        self.assertEqual(result.result.status, "failed")
        self.assertEqual(result.result.context.live.coverage, "partial")
        self.assertEqual(len(result.result.context.live.missing_required_ids), 1)

    async def test_partial_output_requires_explicit_plan_policy(self):
        h = fixture()
        replan(h, policy=with_engine_policy(h.f.policy, "evidence_query", allow_partial=True))
        h.acquisition.failures[h.plan.steps[1].step_id] = Problem(code="source_failed", message="Controlled failure")
        result = await h.runtime.execute_round(h.request)
        self.assertEqual(result.result.status, "partial")
        self.assertEqual(result.result.context.live.requirements, h.plan.evidence)

    async def test_bad_batch_binding_or_missing_step_or_evidence_is_rejected(self):
        changes = (
            lambda r: r.model_copy(update={"request_digest": digest("other")}),
            lambda r: r.model_copy(update={"steps": r.steps[:-1]}),
            lambda r: r.model_copy(update={"observations": r.observations[:-1]}),
        )
        for change in changes:
            h = fixture()
            h.acquisition.hook = lambda _, r: change(r)
            with self.subTest(change=change), self.assertRaises(EngineViolation):
                await h.runtime.execute_round(h.request)

    async def test_wrong_target_path_window_is_rejected(self):
        for field, value in (("target_id", "host:other"), ("data_path", "monitoring.logs"),
            ("window", TimeWindow(start=NOW - timedelta(hours=1), end=NOW))):
            h = fixture()
            h.acquisition.hook = lambda _, r: r.model_copy(update={"observations": (
                r.observations[0].model_copy(update={"key": r.observations[0].key.model_copy(update={field: value})}),
                *r.observations[1:])})
            with self.subTest(field=field), self.assertRaises(EngineViolation):
                await h.runtime.execute_round(h.request)

    async def test_observation_needs_its_own_step_raw_provenance(self):
        h = fixture()
        h.acquisition.hook = lambda _, r: r.model_copy(update={"observations": (
            r.observations[0].model_copy(update={"raw": r.observations[1].raw}), r.observations[1])})
        with self.assertRaises(EngineViolation):
            await h.runtime.execute_round(h.request)

    async def test_future_evidence_rejected_and_expired_evidence_not_complete(self):
        h = fixture()
        h.acquisition.hook = lambda _, r: r.model_copy(update={"observations": tuple(o.model_copy(update={
            "observed_at": NOW + timedelta(seconds=1)}) for o in r.observations)})
        with self.assertRaises(EngineViolation):
            await h.runtime.execute_round(h.request)
        h.acquisition.hook = lambda _, r: r.model_copy(update={"observations": tuple(o.model_copy(update={
            "observed_at": NOW - timedelta(seconds=80), "fresh_until": NOW - timedelta(seconds=1)}) for o in r.observations)})
        self.assertEqual((await h.runtime.execute_round(h.request)).result.status, "failed")

    async def test_catalog_memory_authority_and_allowance_checked_before_io(self):
        changes = (
            {"plan": lambda h: h.plan.model_copy(update={"catalog_digest": digest("changed")})},
            {"memory": lambda h: h.request.memory.model_copy(update={"segment_id": "other"})},
            {"plan": lambda h: h.plan.model_copy(update={"authority_valid_until": NOW})},
            {"model_remaining": lambda h: ModelCallCounts(calls=h.plan.model.max_calls + 1)},
        )
        for change in changes:
            h = fixture()
            request = h.request.model_copy(update={k: v(h) for k, v in change.items()})
            with self.subTest(change=change), self.assertRaises(EngineViolation):
                await h.runtime.execute_round(request)
            self.assertFalse(h.acquisition.calls or h.tools.calls)

    async def test_unknown_acquisition_error_is_sanitized_not_retried(self):
        h = fixture("investigation")
        async def fail(_):
            raise RuntimeError("sensitive adapter contents")
        h.acquisition.acquire = fail
        result = await h.runtime.execute_round(h.request)
        self.assertEqual(result.result.status, "failed")
        self.assertFalse(result.additional_step_ids)
        self.assertNotIn("sensitive", result.canonical_json())

    async def test_cancellation_propagates_without_retry(self):
        h = fixture()
        ready = asyncio.Event()
        async def wait(_):
            ready.set()
            await asyncio.Event().wait()
        h.acquisition.acquire = wait
        task = asyncio.create_task(h.runtime.execute_round(h.request))
        await ready.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_expired_deadline_prevents_io(self):
        h = fixture()
        with self.assertRaises(EngineViolation):
            await h.runtime.execute_round(h.request.model_copy(update={"deadline_at": NOW}))
        self.assertFalse(h.acquisition.calls)

    async def test_investigation_refreshes_only_failed_idempotent_planned_step(self):
        h = fixture("investigation")
        selected = h.plan.steps[1].step_id
        h.acquisition.failures[selected] = Problem(code="source_timeout", message="Known transient read failure", retryable=True)
        first = await h.runtime.execute_round(h.request)
        self.assertEqual(first.additional_step_ids, (selected,))
        h.acquisition.failures.clear()
        second_request = h.request.model_copy(update={"round_index": 1, "operation_key": "execute:second",
            "previous": first.result, "additional_step_ids": first.additional_step_ids})
        second = await h.runtime.execute_round(second_request)
        self.assertEqual(second.result.status, "completed")
        self.assertFalse(second.additional_step_ids)
        self.assertEqual(h.acquisition.calls[-1].step_ids, (selected,))
        retained = next(s.step_id for s in h.plan.steps if s.step_id != selected)
        self.assertEqual(next(s for s in second.result.steps if s.step_id == retained),
                         next(s for s in first.result.steps if s.step_id == retained))
        requirement = next(a.requirement_id for a in h.plan.assignments if a.step_id == retained)
        self.assertEqual(next(o for o in second.result.context.live.observations if o.requirement_id == requirement),
                         next(o for o in first.result.context.live.observations if o.requirement_id == requirement))
        self.assertEqual(second.result.context.knowledge, first.result.context.knowledge)
        self.assertEqual(h.acquisition.calls[-1].execution.deadline_at, h.request.deadline_at)

    async def test_query_does_not_become_investigation_on_source_failure(self):
        h = fixture()
        h.acquisition.failures[h.plan.steps[0].step_id] = Problem(code="source_timeout", message="Transient", retryable=True)
        response = await h.runtime.execute_round(h.request)
        self.assertFalse(response.additional_step_ids)

    async def test_non_idempotent_read_is_not_automatically_refreshed(self):
        h = fixture("investigation")
        tools = tuple(t.model_copy(update={"idempotent": False}) for t in h.f.resources.tools)
        retries = tuple(r.model_copy(update={"max_attempts": 1}) for r in h.f.resources.retries)
        rebuild(h, resources=h.f.resources.model_copy(update={"tools": tools, "retries": retries}))
        h.acquisition.failures[h.plan.steps[0].step_id] = Problem(code="source_timeout", message="Transient", retryable=True)
        first = await h.runtime.execute_round(h.request)
        self.assertFalse(first.additional_step_ids)
        with self.assertRaises(EngineViolation):
            await h.runtime.execute_round(h.request.model_copy(update={"round_index": 1, "previous": first.result,
                "additional_step_ids": (h.plan.steps[0].step_id,)}))

    async def test_optional_knowledge_is_separate_from_live_collection(self):
        h = fixture("conversation")
        replan(h, policy=with_engine_policy(h.f.policy, "conversation",
            knowledge=KnowledgePolicy(mode="optional", sources=("monitoring.runbooks",))))
        result = await h.runtime.execute_round(h.request)
        self.assertEqual(result.result.status, "completed")
        self.assertFalse(h.acquisition.calls[0].step_ids or result.result.context.live.observations)
        self.assertEqual(len(result.result.context.knowledge.items), 1)

    async def test_required_knowledge_missing_cannot_claim_completion(self):
        h = fixture("conversation")
        replan(h, policy=with_engine_policy(h.f.policy, "conversation",
            knowledge=KnowledgePolicy(mode="required", sources=("monitoring.runbooks",))))
        h.acquisition.hook = lambda _, r: r.model_copy(update={"knowledge": r.knowledge.model_copy(update={"items": ()})})
        result = await h.runtime.execute_round(h.request)
        self.assertEqual(result.result.status, "failed")
        self.assertIn("required_knowledge_incomplete", [p.code for p in result.result.problems])

    async def test_knowledge_cannot_fill_missing_live_host_evidence(self):
        h = fixture()
        replan(h, policy=with_engine_policy(h.f.policy, "evidence_query",
            knowledge=KnowledgePolicy(mode="required", sources=("monitoring.runbooks",))))
        h.acquisition.failures[h.plan.steps[0].step_id] = Problem(code="source_failed", message="Controlled failure")
        result = await h.runtime.execute_round(h.request)
        self.assertEqual(result.result.context.knowledge.status, "completed")
        self.assertEqual(result.result.status, "failed")

    async def test_style_source_remains_style_only(self):
        h = fixture("conversation")
        rag = tuple(r.model_copy(update={"authority": "style_only"}) for r in h.f.resources.rag_collections)
        rebuild(h, resources=h.f.resources.model_copy(update={"rag_collections": rag}))
        replan(h, policy=with_engine_policy(h.f.policy, "conversation",
            knowledge=KnowledgePolicy(mode="optional", sources=("monitoring.runbooks",))))
        result = await h.runtime.execute_round(h.request)
        self.assertEqual(len(result.result.context.style), 1)
        self.assertFalse(result.result.context.knowledge.items or result.result.context.live.observations)

    async def test_unplanned_retrieval_cannot_be_smuggled_into_tool_batch(self):
        h = fixture()
        h.acquisition.hook = lambda _, r: r.model_copy(update={"knowledge": KnowledgeBundle(scope=h.plan.scope,
            status="completed", requested_sources=("monitoring.runbooks",))})
        with self.assertRaises(EngineViolation):
            await h.runtime.execute_round(h.request)
