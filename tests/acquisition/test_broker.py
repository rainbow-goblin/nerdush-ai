"""Whole-scope acquisition, exact evidence, pagination and current authority."""

import asyncio
from datetime import timedelta
from pathlib import Path
import tempfile
from unittest import IsolatedAsyncioTestCase

from nerdush.contracts.acquisition import CollectionReceipt, EvidenceProjection, SourcePage
from nerdush.contracts.base import JsonObject
from nerdush.contracts.engines import AcquisitionRequest
from nerdush.contracts.evidence import EvidenceKey, EvidenceRequirement
from nerdush.contracts.identity import Problem, TimeWindow
from tests.acquisition.fixtures import fixture, wire
from tests.contracts.fixtures import NOW
from tests.engines.fixtures import replan
from tests.planning.fixtures import with_engine_policy


class BrokerTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = fixture(self.temp.name)

    async def run_engine(self):
        return (await self.h.runtime.execute_round(self.h.request)).result

    async def test_real_broker_covers_each_target_and_retains_page_provenance(self):
        result = await self.run_engine()
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(self.h.source.calls), 2)
        self.assertEqual({o.key.target_id for o in result.context.live.observations}, {"host:A", "host:B"})
        for observation in result.context.live.observations:
            raw = await self.h.services.artifacts.read(result.scope, observation.raw)
            receipt = CollectionReceipt.model_validate_json(raw.encoded)
            self.assertTrue(receipt.complete)
            page = SourcePage.model_validate_json((await self.h.services.artifacts.read(result.scope, receipt.pages[0])).encoded)
            self.assertEqual(page.facts[0].key, observation.key)

    async def test_all_328_targets_collected_with_zero_model_tool_budget(self):
        h = self.h
        targets = tuple(h.plan.targets[0].model_copy(update={"target_id": f"host:n{i}", "canonical_name": f"n{i}"}) for i in range(328))
        replan(h, intent=h.intent.model_copy(update={"targets": targets}), authority=h.authority.model_copy(update={"targets": targets}))
        wire(h, self.temp.name)
        self.assertEqual(h.plan.model.max_tool_calls, 0)
        result = await self.run_engine()
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(h.source.calls), 328)
        self.assertEqual(len(result.context.live.observations), 328)
        self.assertEqual(len({r.key.target_id for r in result.context.live.observations}), 328)

    async def test_broker_coalesces_identical_calls_for_distinct_paths(self):
        h = self.h
        req = EvidenceRequirement(requirement_id="logs:A", key=EvidenceKey(target_id="host:A", data_path="monitoring.logs"), max_age_seconds=60)
        replan(h, intent=h.intent.model_copy(update={"obligations": (req,)}))
        wire(h, self.temp.name)
        result = await self.run_engine()
        self.assertTrue(result.context.live.complete)
        self.assertEqual(len(h.source.calls), 2)
        call = next(c for c in h.source.calls if c.targets[0].target_id == "host:A")
        self.assertEqual({r.key.data_path for r in call.requirements}, {"monitoring.logs", "monitoring.host_state"})

    async def test_concurrent_identical_batches_share_one_flight(self):
        h = self.h
        h.source.delay = .03
        call = AcquisitionRequest(execution=h.request, step_ids=tuple(s.step_id for s in h.plan.steps))
        a, b = await asyncio.gather(h.services.broker.acquire(call), h.services.broker.acquire(call))
        self.assertEqual(a, b)
        self.assertEqual(len(h.source.calls), 2)

    async def test_missing_deduplicated_path_does_not_taint_other_path(self):
        h = self.h
        req = EvidenceRequirement(requirement_id="logs:A",
            key=EvidenceKey(target_id="host:A", data_path="monitoring.logs"), max_age_seconds=60)
        replan(h, intent=h.intent.model_copy(update={"obligations": (req,)}))
        wire(h, self.temp.name)
        h.source.hook = lambda call, page: page.model_copy(update={"facts": tuple(
            f for f in page.facts if f.key.data_path != "monitoring.logs")})
        result = await self.run_engine()
        outcomes = {s.step_id: s for s in result.steps}
        for step in h.plan.steps:
            expected = "partial" if "logs:A" in step.requirement_ids else "completed"
            self.assertEqual(outcomes[step.step_id].status, expected)
        self.assertFalse(result.context.live.complete)
        self.assertEqual(result.context.live.missing_required_ids, ("logs:A",))
        self.assertEqual(len(h.source.calls), 2)

    async def test_raw_and_projection_remain_separate_and_lossless(self):
        h = self.h
        def large(call, page):
            value = JsonObject.from_value("monitoring.status/v1", {"status": "raw:" + "😀" * 70000})
            return page.model_copy(update={"value": value, "facts": tuple(f.model_copy(update={"value": value}) for f in page.facts)})
        h.source.hook = large
        result = await self.run_engine()
        self.assertTrue(result.context.live.complete)
        for step in result.steps:
            ref = next(r for r in step.raw_refs if r.data_type == "tool_raw")
            value = await h.services.artifacts.read(h.plan.scope, ref)
            self.assertEqual(value.unpack()["status"], "raw:" + "😀" * 70000)

    async def test_collects_all_pages_before_declared_reduction(self):
        h = self.h
        def pages(call, page):
            number = int(call.cursor or "0")
            value = page.value.model_copy(update={"encoded": JsonObject.from_value(page.value.schema_ref, {"status": str(number)}).encoded})
            return page.model_copy(update={"value": value, "next_cursor": str(number+1) if number < 11 else None,
                "facts": tuple(f.model_copy(update={"value": value}) for f in page.facts)})
        h.source.hook = pages
        result = await self.run_engine()
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(h.source.calls), 24)
        for step in result.steps:
            ref = next(r for r in step.raw_refs if r.data_type == "tool_raw")
            self.assertEqual((await h.services.artifacts.read(h.plan.scope, ref)).unpack()["status"], "|".join(map(str, range(12))))

    async def test_cursor_cycle_is_explicit_partial_not_complete(self):
        self.h.source.hook = lambda call, page: page.model_copy(update={"next_cursor": "same"})
        result = await self.run_engine()
        self.assertEqual(result.status, "failed")
        self.assertEqual(len(self.h.source.calls), 4)
        self.assertEqual({o.status for o in result.context.live.observations}, {"truncated"})
        self.assertTrue(all(s.problem.code == "source_cursor_cycle" for s in result.steps))

    async def test_later_page_failure_retains_first_page_without_false_coverage(self):
        def pages(call, page):
            if call.cursor:
                return SourcePage(request_digest=call.fingerprint(), status="error", problem=Problem(code="source_offline", message="Offline"))
            return page.model_copy(update={"next_cursor": "second"})
        self.h.source.hook = pages
        result = await self.run_engine()
        self.assertFalse(result.context.live.complete)
        for observed in result.context.live.observations:
            receipt = CollectionReceipt.model_validate_json((await self.h.services.artifacts.read(result.scope, observed.raw)).encoded)
            self.assertFalse(receipt.complete)
            self.assertEqual(len(receipt.pages), 2)

    async def test_missing_facts_do_not_become_success_from_tool_status(self):
        self.h.source.hook = lambda call, page: page.model_copy(update={"facts": ()})
        result = await self.run_engine()
        self.assertFalse(result.context.live.complete)
        self.assertEqual({o.status for o in result.context.live.observations}, {"unresolved"})

    async def test_one_host_success_cannot_cover_another_host(self):
        def fail_b(call, page):
            if call.targets[0].target_id == "host:B":
                return SourcePage(request_digest=call.fingerprint(), status="error", problem=Problem(code="offline", message="Offline"))
            return page
        self.h.source.hook = fail_b
        result = await self.run_engine()
        values = {o.key.target_id: o.status for o in result.context.live.observations}
        self.assertEqual(values, {"host:A": "present", "host:B": "source_failed"})
        self.assertEqual(len(result.context.live.missing_required_ids), 1)

    async def test_wrong_target_or_window_from_adapter_is_rejected(self):
        def wrong(call, page):
            fact = page.facts[0]
            return page.model_copy(update={"facts": (fact.model_copy(update={"key": fact.key.model_copy(update={
                "window": TimeWindow(start=NOW-timedelta(hours=1), end=NOW)})}),)})
        self.h.source.hook = wrong
        result = await self.run_engine()
        self.assertFalse(result.context.live.complete)
        self.assertTrue(all(s.problem.code == "source_evidence_scope_changed" for s in result.steps))

    async def test_stale_and_future_observations_are_not_live(self):
        self.h.source.hook = lambda call, page: page.model_copy(update={"facts": tuple(f.model_copy(update={
            "observed_at": NOW-timedelta(seconds=61), "fresh_until": NOW-timedelta(seconds=1)}) for f in page.facts)})
        result = await self.run_engine()
        self.assertEqual({o.status for o in result.context.live.observations}, {"stale"})
        # A separate operation is necessary; prior results are immutable.
        self.h.request = self.h.request.model_copy(update={"operation_key": "execute:future"})
        self.h.source.hook = lambda call, page: page.model_copy(update={"facts": tuple(f.model_copy(update={
            "observed_at": NOW+timedelta(seconds=1)}) for f in page.facts)})
        result = await self.run_engine()
        self.assertTrue(all(s.problem.code == "source_observation_from_future" for s in result.steps))

    async def test_explicit_absence_only_satisfies_permitted_status(self):
        self.h.source.hook = lambda call, page: page.model_copy(update={"facts": tuple(
            f.model_copy(update={"status": "absent_by_state"}) for f in page.facts)})
        result = await self.run_engine()
        self.assertFalse(result.context.live.complete)
        plan = self.h.plan.model_copy(update={"evidence": tuple(r.model_copy(update={
            "acceptable_statuses": ("present", "absent_by_state")}) for r in self.h.plan.evidence)})
        self.h.request = self.h.request.model_copy(update={"plan": plan, "operation_key": "execute:absence"})
        result = await self.run_engine()
        self.assertTrue(result.context.live.complete)

    async def test_permission_revocation_prevents_all_collection(self):
        self.h.current.grant = self.h.authority.model_copy(update={"permission_ids": ()})
        result = await self.run_engine()
        self.assertFalse(self.h.source.calls)
        self.assertTrue(all(s.problem.code == "current_permission_revoked" for s in result.steps))

    async def test_replay_still_checks_current_authority(self):
        await self.run_engine()
        calls = len(self.h.source.calls)
        self.h.current.grant = self.h.authority.model_copy(update={"targets": ()})
        result = await self.run_engine()
        self.assertEqual(len(self.h.source.calls), calls)
        self.assertTrue(all(s.problem.code == "current_target_not_authorized" for s in result.steps))

    async def test_reopen_replays_durable_receipt_without_new_calls(self):
        original = await self.run_engine()
        wire(self.h, self.temp.name)
        restored = await self.run_engine()
        self.assertEqual(original, restored)
        self.assertEqual(len(self.h.source.calls), 2)

    async def test_freshness_is_evaluated_again_at_execution_completion(self):
        await self.run_engine()
        self.h.now[0] = NOW + timedelta(seconds=61)
        result = await self.run_engine()
        self.assertFalse(result.context.live.complete)
        self.assertEqual(len(self.h.source.calls), 2)

    async def test_plain_conversation_does_not_invoke_acquisition(self):
        replan(self.h, intent=self.h.intent.model_copy(update={"kind": "conversation", "targets": ()}))
        wire(self.h, self.temp.name)
        result = await self.run_engine()
        self.assertEqual(result.status, "completed")
        self.assertFalse(self.h.source.calls)

    async def test_operational_concurrency_limits_never_drop_work(self):
        self.h.source.delay = .02
        self.h.acquisition_policy = self.h.acquisition_policy.model_copy(update={"concurrency": 1})
        wire(self.h, self.temp.name)
        result = await self.run_engine()
        self.assertTrue(result.context.live.complete)
        self.assertEqual(len(self.h.source.calls), 2)
        self.assertEqual(self.h.source.peak, 1)

    async def test_known_transient_read_failure_uses_declared_retry_policy(self):
        seen = set()
        def transient(call, page):
            if call.invocation.invocation_id not in seen:
                seen.add(call.invocation.invocation_id)
                return SourcePage(request_digest=call.fingerprint(), status="error", problem=Problem(
                    code="source_timeout", message="Temporary", retryable=True))
            return page
        self.h.source.hook = transient
        result = await self.run_engine()
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(self.h.source.calls), 4)

    async def test_unknown_source_exception_is_not_retried(self):
        def unknown(call, page):
            raise RuntimeError("private connection details must not escape")
        self.h.source.hook = unknown
        result = await self.run_engine()
        self.assertEqual(len(self.h.source.calls), 2)
        self.assertTrue(all(s.problem.code == "source_outcome_unknown" for s in result.steps))
        self.assertNotIn("private", result.canonical_json())
        await self.run_engine()
        self.assertEqual(len(self.h.source.calls), 2)

    async def test_cancellation_drains_workers_and_leaves_unknown_claims(self):
        self.h.source.delay = 10
        call = AcquisitionRequest(execution=self.h.request, step_ids=tuple(s.step_id for s in self.h.plan.steps))
        task = asyncio.create_task(self.h.services.broker.acquire(call))
        while not self.h.source.calls:
            await asyncio.sleep(.005)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.h.source.active, 0)
        self.assertFalse(self.h.services.tools.flight.pending)
        self.assertFalse(self.h.services.tools.scheduler._targets)
        count = len(self.h.source.calls)
        self.h.source.delay = 0
        await self.h.services.broker.acquire(call)
        self.assertEqual(len(self.h.source.calls), count)
