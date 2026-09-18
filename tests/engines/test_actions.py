"""Execute real registered recipes; verify complete payloads and failure boundaries."""

import asyncio
from datetime import timedelta
from unittest import IsolatedAsyncioTestCase

from nerdush.capabilities.registration import HandlerBinding
from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.catalog_resources import ActionArgument, ActionSpec, ActionStepSpec
from nerdush.contracts.engine_checks import EngineViolation
from nerdush.contracts.engines import ActionReceipt, ActionRunRequest
from nerdush.contracts.identity import Problem
from nerdush.contracts.intent import ActionRequest
from tests.contracts.fixtures import ACTIONS, NOW
from tests.engines.fixtures import fixture, replan, rebuild
from tests.planning.fixtures import action_intent


class ActionTests(IsolatedAsyncioTestCase):
    async def test_registered_collector_reducer_renderer_run_in_declared_order(self):
        h = fixture("action")
        response = await h.runtime.execute_round(h.request)
        self.assertEqual(response.result.status, "completed")
        self.assertEqual([name for name, _ in h.function_calls], ["reduce", "render"])
        self.assertEqual(len(h.tools.calls), 1)
        ref = next(r for r in response.result.steps[0].raw_refs if r.data_type == "action_execution")
        receipt = ActionReceipt.model_validate_json(h.artifacts.values[ref].encoded)
        self.assertEqual([r.path for r in receipt.records], [("collect",), ("reduce",), ("render",)])
        self.assertEqual(h.artifacts.values[receipt.output_ref].unpack(), {"text": "Report: UP:A"})
        self.assertEqual(response.used.calls, 0)

    async def test_all_existing_action_categories_execute_without_v1(self):
        for name in ACTIONS:
            h = fixture("action")
            if name == "compare_hosts":
                intent = action_intent(h.f, name, {"left": "A", "right": "B"}, h.f.f.targets)
            elif name in {"fleet_resources", "host_group_report", "monitoring_summary"}:
                intent = action_intent(h.f, name, {"target": "fleet:all"}, (h.f.fleet,))
            else:
                intent = action_intent(h.f, name)
            replan(h, intent=intent)
            result = await h.runtime.execute_round(h.request)
            with self.subTest(name=name):
                self.assertEqual(result.result.status, "completed")
                self.assertTrue(result.result.context.live.complete)
                self.assertFalse(h.acquisition.calls)

    async def test_nested_comparison_preserves_roles_and_both_host_evidence(self):
        h = fixture("action")
        replan(h, intent=action_intent(h.f, "compare_hosts", {"left": "B", "right": "A"}, h.f.f.targets))
        result = await h.runtime.execute_round(h.request)
        self.assertEqual([c.invocation.arguments.unpack()["target"] for c in h.tools.calls], ["B", "A"])
        self.assertEqual([c.target_ids for c in h.tools.calls], [("host:B",), ("host:A",)])
        self.assertEqual({o.key.target_id for o in result.result.context.live.observations}, {"host:A", "host:B"})
        self.assertEqual([c.path for c in h.tools.calls], [("left", "collect"), ("right", "collect")])

    async def test_full_raw_payload_reaches_reducer_and_renderer_without_model_limits(self):
        h = fixture("action")
        full = "\n".join(f"host-{i}:" + "x" * 200 for i in range(328))
        h.tools.values["A"] = full
        response = await h.runtime.execute_round(h.request)
        self.assertEqual(h.function_calls[0][1].status, full)
        self.assertEqual(h.function_calls[1][1].status, full)
        self.assertGreater(len(full), 60000)
        self.assertEqual(h.plan.model.max_output_tokens, 0)
        ref = next(r for r in response.result.steps[0].raw_refs if r.data_type == "action_execution")
        receipt = ActionReceipt.model_validate_json(h.artifacts.values[ref].encoded)
        self.assertEqual(h.artifacts.values[receipt.output_ref].unpack()["text"], "Report: " + full)

    async def test_tool_failure_blocks_dependent_reducer_and_renderer(self):
        h = fixture("action")
        issue = Problem(code="source_failed", message="Controlled failure")
        h.tools.hook = lambda _, r: r.model_copy(update={"envelope": r.envelope.model_copy(update={
            "status": "error", "problem": issue}), "observations": ()})
        response = await h.runtime.execute_round(h.request)
        self.assertEqual(response.result.status, "failed")
        self.assertFalse(h.function_calls)
        ref = next(r for r in response.result.steps[0].raw_refs if r.data_type == "action_execution")
        receipt = ActionReceipt.model_validate_json(h.artifacts.values[ref].encoded)
        self.assertEqual([r.status for r in receipt.records], ["failed", "blocked", "blocked"])

    async def test_partial_tool_data_is_retained_but_not_rendered_as_complete(self):
        h = fixture("action")
        h.tools.hook = lambda _, r: r.model_copy(update={"envelope": r.envelope.model_copy(update={
            "status": "partial", "problem": Problem(code="source_incomplete", message="Controlled partial")})})
        response = await h.runtime.execute_round(h.request)
        self.assertEqual(response.result.status, "failed")
        self.assertTrue(response.result.steps[0].raw_refs)
        self.assertFalse(h.function_calls)

    async def test_missing_action_evidence_cannot_be_inferred_from_successful_render(self):
        h = fixture("action")
        h.tools.hook = lambda _, r: r.model_copy(update={"observations": ()})
        response = await h.runtime.execute_round(h.request)
        self.assertEqual(response.result.steps[0].status, "completed")
        self.assertEqual(response.result.status, "failed")
        self.assertEqual(response.result.context.live.observations[0].problem.code, "action_evidence_missing")

    async def test_wrong_tool_binding_is_rejected_before_reducer(self):
        for field, value in (("request_digest", digest("other")), ("invocation_id", "other-call")):
            h = fixture("action")
            h.tools.hook = lambda _, r: r.model_copy(update={"request_digest": value}) if field == "request_digest" else r.model_copy(
                update={"envelope": r.envelope.model_copy(update={"invocation_id": value})})
            with self.subTest(field=field), self.assertRaises(ValueError):
                await h.runtime.execute_round(h.request)
            self.assertFalse(h.function_calls)

    async def test_wrong_evidence_target_is_rejected(self):
        h = fixture("action")
        h.tools.hook = lambda _, r: r.model_copy(update={"observations": tuple(o.model_copy(update={
            "key": o.key.model_copy(update={"target_id": "host:B"})}) for o in r.observations)})
        with self.assertRaises(EngineViolation):
            await h.runtime.execute_round(h.request)

    async def test_unknown_tool_error_is_not_retried_and_payload_not_exposed(self):
        h = fixture("action")
        calls = []
        async def fail(request):
            calls.append(request)
            raise RuntimeError("private adapter error")
        h.tools.invoke_action_tool = fail
        response = await h.runtime.execute_round(h.request)
        self.assertEqual(response.result.status, "failed")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("private", response.canonical_json())
        self.assertFalse(h.function_calls)

    async def test_untyped_function_output_is_rejected(self):
        h = fixture("action")
        handlers = tuple(HandlerBinding(s.spec, lambda _: {"status": "invented"})
            if s.spec.handler_id.endswith("reduce_handler") else s for s in h.f.registration.handlers)
        rebuild(h, handlers=handlers)
        with self.assertRaises(EngineViolation):
            await h.runtime.execute_round(h.request)

    async def test_function_failure_is_explicit_and_blocks_renderer(self):
        h = fixture("action")
        def fail(_):
            raise RuntimeError("private function details")
        handlers = tuple(HandlerBinding(s.spec, fail) if s.spec.handler_id.endswith("reduce_handler") else s
                         for s in h.f.registration.handlers)
        rebuild(h, handlers=handlers)
        response = await h.runtime.execute_round(h.request)
        self.assertEqual(response.result.status, "failed")
        self.assertNotIn("private", response.canonical_json())
        self.assertFalse(h.function_calls)

    async def test_async_registered_function_is_supported(self):
        h = fixture("action")
        async def reduce(value):
            return value
        handlers = tuple(HandlerBinding(s.spec, reduce) if s.spec.handler_id.endswith("reduce_handler") else s
                         for s in h.f.registration.handlers)
        rebuild(h, handlers=handlers)
        self.assertEqual((await h.runtime.execute_round(h.request)).result.status, "completed")

    async def test_raw_retention_digest_cannot_be_forged(self):
        h = fixture("action")
        h.artifacts.hook = lambda write, ref: ref.model_copy(update={"content_digest": digest("other")}) if write.data_type == "action_value" else ref
        with self.assertRaises(EngineViolation):
            await h.runtime.execute_round(h.request)
        self.assertEqual([name for name, _ in h.function_calls], ["reduce"])

    async def test_action_request_rejects_second_round(self):
        h = fixture("action")
        first = await h.runtime.execute_round(h.request)
        request = h.request.model_copy(update={"round_index": 1, "previous": first.result,
                                              "additional_step_ids": (h.plan.steps[0].step_id,)})
        with self.assertRaises(ValueError):
            ActionRunRequest(execution=request, step_id=h.plan.steps[0].step_id)
        with self.assertRaises(EngineViolation):
            await h.runtime.execute_round(request)
        self.assertEqual(len(h.tools.calls), 1)

    async def test_mutation_without_approval_rejected_before_tool_call(self):
        h = fixture("action")
        plan = h.plan.model_copy(update={"mutating_tools": ("monitoring.collect",), "approval_required": True})
        with self.assertRaises(EngineViolation):
            await h.runtime.execute_round(h.request.model_copy(update={"plan": plan}))
        self.assertFalse(h.tools.calls or h.artifacts.writes)

    async def test_cancellation_during_tool_does_not_continue_recipe(self):
        h = fixture("action")
        ready = asyncio.Event()
        async def wait(_):
            ready.set()
            await asyncio.Event().wait()
        h.tools.invoke_action_tool = wait
        task = asyncio.create_task(h.runtime.execute_round(h.request))
        await ready.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(h.function_calls)

    async def test_literal_target_cannot_escape_canonical_plan_scope(self):
        h = fixture("action")
        action = h.f.resources.actions[0]
        changed = action.model_copy(update={"steps": (action.steps[0].model_copy(update={"arguments": (
            ActionArgument(argument="target", source="literal", literal_json='"not-authorized"'),)}), *action.steps[1:])})
        actions = tuple(changed if a.action_id == changed.action_id else a for a in h.f.resources.actions)
        rebuild(h, resources=h.f.resources.model_copy(update={"actions": actions}))
        with self.assertRaises(EngineViolation):
            await h.runtime.execute_round(h.request)
        self.assertFalse(h.tools.calls)

    async def test_failed_first_action_blocks_later_root_action(self):
        h = fixture("action")
        args = JsonObject.from_value("monitoring.args/v1", {"target": "B"})
        replan(h, intent=h.intent.model_copy(update={"targets": h.f.f.targets,
            "actions": (*h.intent.actions, ActionRequest(action_id="monitoring.host_status", arguments=args))}))
        async def fail(_):
            raise RuntimeError("unknown")
        h.tools.invoke_action_tool = fail
        response = await h.runtime.execute_round(h.request)
        self.assertEqual([s.status for s in response.result.steps], ["failed", "blocked"])

    async def test_tool_operation_keys_distinguish_nested_calls_and_are_stable(self):
        h = fixture("action")
        replan(h, intent=action_intent(h.f, "compare_hosts", {"left": "A", "right": "B"}, h.f.f.targets))
        await h.runtime.execute_round(h.request)
        keys = tuple(r.invocation.invocation_id for r in h.tools.calls)
        self.assertEqual(len(set(keys)), 2)
        self.assertTrue(all(r.action.execution.operation_key == h.request.operation_key for r in h.tools.calls))
        # The engine does not claim a cross-process replay lock; the stable keys
        # are adapter idempotency inputs. Lifecycle replay checks are tested separately.
