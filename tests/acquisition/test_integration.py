"""Real broker/tools/storage in the Action DSL and common lifecycle."""
from tests.redis_support import redis_backend

import asyncio
from datetime import timedelta
from pathlib import Path
import tempfile
from unittest import IsolatedAsyncioTestCase

from nerdush.app.acquisition import prepare_acquisition
from nerdush.app.engines import prepare_engines
from nerdush.capabilities.registration import HandlerBinding
from nerdush.contracts.acquisition import EvidenceIndex, EvidenceProjection, ToolExecutionRequest
from nerdush.contracts.base import JsonObject
from nerdush.contracts.execution import ToolInvocation
from nerdush.planning.compiler import PlanCompiler
from nerdush.tools.journal import OperationConflict, RedisOperationJournal
from tests.acquisition.fixtures import Authority, Source, fixture, wire
from tests.contracts.fixtures import NOW
from tests.engines.fixtures import replan
from tests.engines.test_lifecycle import graph, lifecycle, mutation
from tests.planning.fixtures import changed_catalog
from tests.turn.fixtures import resume_reply, Understanding


def mutation_services(directory):
    h = mutation(independent_second_step=True)
    source = Source()
    handlers = tuple(HandlerBinding(b.spec, source) if b.spec.kind == "tool" else b for b in h.f.registration.handlers)
    catalog, turn, _, authority = changed_catalog(h.f, resources=h.f.catalog.manifest.resources[0].model_copy(
        update={"schemas": (), "handlers": ()}), handlers=handlers)
    h.f.catalog, h.f.turn = catalog, turn
    h.f.authority = authority.model_copy(update={"allow_mutations": True})
    h.f.compiler = PlanCompiler(catalog, h.f.policy)
    h.intent = h.intent.model_copy(update={"input_digest": turn.fingerprint()})
    h.understanding = Understanding(h.intent)
    h.request = h.request.model_copy(update={"input": turn, "authority": h.f.authority})
    current = Authority(h.f.authority)
    policy = fixture(str(Path(directory)/"policy")).acquisition_policy.model_copy(update={"page_mergers": ()})
    services = prepare_acquisition(catalog, storage=redis_backend(Path(directory)), authority=current, policy=policy, clock=lambda: NOW)
    h.executor = prepare_engines(catalog, acquisition=services.broker, tools=services.tools,
        artifacts=services.artifacts, policy=fixture(str(Path(directory)/"engine-policy")).policy, clock=lambda: NOW)
    return h, source, services, current


class IntegrationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    async def test_graph_uses_real_acquisition_and_common_commit(self):
        h = fixture(self.temp.name)
        life = lifecycle(h)
        state = await graph(life).run(life.request)
        self.assertEqual((state.status, state.execution.status), ("completed", "completed"))
        self.assertEqual(len(life.composer.calls), 1)
        self.assertEqual(len(life.memory.commits), 1)
        self.assertEqual(len(h.source.calls), 2)

    async def test_tool_diagnostics_cover_call_attempt_cache_and_result_without_payloads(self):
        h = fixture(self.temp.name)
        step = h.plan.steps[0]
        call = ToolInvocation(invocation_id="diagnostic:fixture", turn_id=h.plan.turn_id,
            scope=h.plan.scope, plan_digest=h.plan.fingerprint(), tool_id=step.binding_id,
            origin="internal", arguments=step.arguments)
        request = ToolExecutionRequest(execution=h.request, invocation=call,
            target_ids=step.target_ids, requirement_ids=step.requirement_ids)
        with self.assertLogs("nerdush.tools.runtime", level="DEBUG") as captured:
            result = await h.services.tools.invoke(request)
        rendered = "\n".join(captured.output)
        self.assertEqual(result.envelope.status, "ok")
        for event in ("V2_TOOL_CALL_START", "V2_TOOL_CACHE_MISS",
                      "V2_TOOL_ATTEMPT_START", "V2_TOOL_ATTEMPT_COMPLETE",
                      "V2_TOOL_CALL_COMPLETE"):
            self.assertIn(event, rendered)
        self.assertIn("tool_name=" + step.binding_id, rendered)
        self.assertIn("tool_call_id=diagnostic:fixture", rendered)
        self.assertIn("result_bytes=", rendered)
        self.assertNotIn("arguments=", rendered)
        self.assertNotIn("UP:", rendered)

    async def test_action_reducer_and_renderer_receive_full_payload(self):
        h = fixture(self.temp.name, "action")
        long_text = "all rows:" + "x" * 80000
        def large(call, page):
            value = JsonObject.from_value("monitoring.status/v1", {"status": long_text})
            return page.model_copy(update={"value": value, "facts": tuple(f.model_copy(update={"value": value}) for f in page.facts)})
        h.source.hook = large
        state = (await h.runtime.execute_round(h.request)).result
        self.assertEqual(state.status, "completed")
        self.assertEqual([v.status for _, v in h.function_calls], [long_text, long_text])
        self.assertEqual(h.plan.model.max_calls, 0)

    async def test_projections_are_discoverable_and_do_not_replace_full_raw(self):
        h = fixture(self.temp.name)
        result = (await h.runtime.execute_round(h.request)).result
        for step in result.steps:
            index_ref = next(r for r in step.raw_refs if r.data_type == "evidence_index")
            index = EvidenceIndex.model_validate_json((await h.services.artifacts.read(result.scope, index_ref)).encoded)
            projection = EvidenceProjection.model_validate_json((await h.services.artifacts.read(result.scope, index.projections[0])).encoded)
            self.assertEqual(projection.raw_refs, (index.collection,))
            self.assertTrue(projection.complete)
            self.assertEqual(projection.fragments[0], await h.services.artifacts.read(result.scope, index.output))

    async def test_investigation_uses_new_round_to_refresh_expired_evidence(self):
        h = fixture(self.temp.name, "investigation")
        seen = set()
        def once_stale(call, page):
            if call.targets[0].target_id == "host:A" and "A" not in seen:
                seen.add("A")
                return page.model_copy(update={"facts": tuple(f.model_copy(update={"observed_at": NOW-timedelta(seconds=70),
                    "fresh_until": NOW-timedelta(seconds=10)}) for f in page.facts)})
            return page
        h.source.hook = once_stale
        life = lifecycle(h)
        state = await graph(life).run(life.request)
        self.assertEqual((state.status, state.execution.status), ("completed", "completed"))
        self.assertEqual(len(h.source.calls), 3)
        self.assertEqual(sum(t.phase == "execute_plan" for t in state.trace), 2)

    async def test_collection_scope_is_preserved_without_invented_member_coverage(self):
        h = fixture(self.temp.name)
        replan(h, intent=h.intent.model_copy(update={"targets": (h.f.fleet,)}))
        wire(h, self.temp.name)
        state = (await h.runtime.execute_round(h.request)).result
        self.assertEqual(state.status, "completed")
        self.assertEqual(len(h.source.calls), 1)
        self.assertEqual(h.source.calls[0].targets[0], h.f.fleet)
        self.assertEqual(len(state.context.live.observations), 1)
        self.assertEqual(state.context.live.observations[0].key.target_id, h.f.fleet.target_id)

    async def test_mutation_runs_only_after_approval_and_journal_claim(self):
        h, source, services, current = mutation_services(self.temp.name)
        runtime = graph(h)
        paused = await runtime.run(h.request)
        self.assertEqual(paused.status, "waiting_approval")
        self.assertFalse(source.calls)
        done = await runtime.resume(h.identity, resume_reply(paused))
        self.assertEqual((done.status, done.execution.status), ("completed", "completed"))
        self.assertEqual(len(source.calls), 2)
        self.assertEqual(await runtime.run(h.request), done)
        self.assertEqual(len(source.calls), 2)

    async def test_unknown_mutation_blocks_the_rest_and_survives_restart(self):
        h, source, services, current = mutation_services(self.temp.name)
        requests = []
        invoke = services.tools.invoke
        async def capture(request):
            requests.append(request)
            return await invoke(request)
        services.tools.invoke = capture
        source.hook = lambda call, page: (_ for _ in ()).throw(RuntimeError("unknown remote effect"))
        runtime = graph(h)
        paused = await runtime.run(h.request)
        done = await runtime.resume(h.identity, resume_reply(paused))
        self.assertEqual(done.execution.status, "failed")
        self.assertEqual(len(source.calls), 1)
        receipt_ref = next(r for s in done.execution.steps for r in s.raw_refs if r.data_type == "action_execution")
        receipt = (await services.artifacts.read(done.execution.scope, receipt_ref)).unpack()
        self.assertTrue(any(r["problem"] and r["problem"]["code"] == "action_effect_uncertain" for r in receipt["records"]))
        reopened = RedisOperationJournal(services.journal.backend)
        with self.assertRaisesRegex(OperationConflict, "requires_reconciliation"):
            await reopened.claim(requests[0], mutation=True)

    async def test_approval_cannot_be_reused_for_a_second_execution(self):
        h, source, services, current = mutation_services(self.temp.name)
        requests = []
        invoke = services.tools.invoke
        async def capture(request):
            requests.append(request)
            return await invoke(request)
        services.tools.invoke = capture
        runtime = graph(h)
        paused = await runtime.run(h.request)
        await runtime.resume(h.identity, resume_reply(paused))
        original = requests[0]
        replay = original.model_copy(update={"execution": original.execution.model_copy(update={"operation_key": "another-execution"}),
            "invocation": original.invocation.model_copy(update={"invocation_id": "another-invocation"})})
        with self.assertRaisesRegex(OperationConflict, "approval_already_claimed"):
            await services.journal.claim(replay, mutation=True)
        self.assertEqual(len(source.calls), 2)

    async def test_rejected_approval_performs_no_calls(self):
        h, source, _, _ = mutation_services(self.temp.name)
        runtime = graph(h)
        paused = await runtime.run(h.request)
        done = await runtime.resume(h.identity, resume_reply(paused, decision="rejected"))
        self.assertEqual(done.status, "cancelled")
        self.assertFalse(source.calls)

    async def test_current_mutation_revocation_wins_over_prior_approval(self):
        h, source, _, current = mutation_services(self.temp.name)
        runtime = graph(h)
        paused = await runtime.run(h.request)
        current.grant = current.grant.model_copy(update={"allow_mutations": False})
        done = await runtime.resume(h.identity, resume_reply(paused))
        self.assertEqual(done.execution.status, "failed")
        self.assertFalse(source.calls)

    async def test_cancelling_one_waiter_does_not_cancel_other_waiter(self):
        h = fixture(self.temp.name)
        step = h.plan.steps[0]
        call = ToolInvocation(invocation_id="test:shared", turn_id=h.plan.turn_id, scope=h.plan.scope,
            plan_digest=h.plan.fingerprint(), tool_id=step.binding_id, origin="internal", arguments=step.arguments)
        req = ToolExecutionRequest(execution=h.request, invocation=call, target_ids=step.target_ids, requirement_ids=step.requirement_ids)
        h.source.delay = .1
        a, b = (asyncio.create_task(h.services.tools.invoke(req)) for _ in range(2))
        while not h.source.calls:
            await asyncio.sleep(.005)
        a.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await a
        self.assertEqual((await b).envelope.status, "ok")
        self.assertEqual(len(h.source.calls), 1)
        self.assertFalse(h.services.tools.flight.pending)
