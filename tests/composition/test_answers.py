import asyncio
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from nerdush.contracts.base import JsonObject
from nerdush.contracts.composition import AnswerDocument, CompositionReceipt, SemanticReview
from nerdush.contracts.engines import ArtifactWrite
from nerdush.contracts.identity import Problem
from nerdush.contracts.invariants import check_prompt
from nerdush.contracts.lifecycle import ModelCallCounts
from nerdush.contracts.models import ModelOutput, ModelUsage, ProposedToolCall
from nerdush.evidence.material import model_material
from tests.composition.fixtures import composed, fixture, validation_request, wire
from tests.engines.fixtures import replan
from tests.engines.test_lifecycle import lifecycle, graph


class AnswerTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    async def test_full_graph_acquires_composes_reviews_and_commits_once(self):
        h = await fixture(self.temp.name)
        life = lifecycle(h)
        life.composer, life.validator = h.answers.composer, h.answers.validator
        runner = graph(life)
        result = await runner.run(life.request)
        self.assertEqual((result.status, result.problem), ("completed", None))
        self.assertEqual(result.model_used, ModelCallCounts(calls=2))
        self.assertEqual(len(h.provider.calls), 2)
        self.assertEqual(len(h.source.calls), 2)
        self.assertEqual(len(life.memory.commits), 1)
        self.assertIn("hosts are up", result.receipt.canonical.assistant_text)
        again = await runner.run(life.request)
        self.assertEqual(again, result)
        self.assertEqual(len(h.provider.calls), 2)

    async def test_action_uses_full_registered_renderer_without_model(self):
        h = await fixture(self.temp.name, "action")
        request, response, validation = await composed(h)
        verdict = await h.answers.validator.validate(validation)
        self.assertEqual(verdict.verdict.status, "accepted")
        self.assertIn("Report: UP:A", response.draft.text)
        self.assertEqual(response.used, ModelCallCounts())
        self.assertFalse(h.provider.calls)
        self.assertEqual([c[0] for c in h.function_calls], ["reduce", "render"])
        receipt = CompositionReceipt.model_validate_json((await h.services.artifacts.read(h.plan.scope,
            response.draft.attachments[0])).encoded)
        self.assertEqual(receipt.kind, "action")

    async def test_missing_renderer_binding_fails_closed(self):
        h = await fixture(self.temp.name, "action")
        h.answer_policy = h.answer_policy.model_copy(update={"text_outputs": ()})
        wire(h, self.temp.name)
        with self.assertRaisesRegex(ValueError, "renderer_not_configured"):
            await composed(h)
        self.assertFalse(h.provider.calls)

    async def test_all_engines_share_composer_and_validator(self):
        for engine, level in (("conversation", None), ("provenance", None), ("clarification", None),
                              ("investigation", None), ("consultation", "E2"),
                              ("consultation", "E3"), ("consultation", "E4")):
            with self.subTest(engine=engine, level=level), TemporaryDirectory() as directory:
                h = await fixture(directory, engine, level)
                life = lifecycle(h)
                life.composer, life.validator = h.answers.composer, h.answers.validator
                result = await graph(life).run(life.request)
                self.assertEqual((result.status, result.problem), ("completed", None))
                self.assertEqual(result.plan.model.consultation_level, level)
                self.assertEqual(result.model_used.calls, 0 if engine in {"clarification", "provenance"} else 2)

    async def test_empty_model_registry_returns_honest_verified_failure(self):
        h = await fixture(self.temp.name)
        h.answer_policy = h.answer_policy.model_copy(update={"profiles": ()})
        wire(h, self.temp.name)
        _, response, validation = await composed(h)
        result = await h.answers.validator.validate(validation)
        self.assertEqual((response.draft.outcome, result.verdict.status), ("failure", "accepted"))
        self.assertEqual(response.used.calls, 0)
        self.assertFalse(h.provider.calls)

    async def test_model_cannot_execute_tools_or_return_free_text_envelope(self):
        for variant in ("tool", "text", "tokens", "provider"):
            with self.subTest(variant=variant), TemporaryDirectory() as directory:
                h = await fixture(directory)
                def bad(value, prompt):
                    values = dict(turn_id=prompt.turn_id, scope=prompt.lineage.scope, provider_id="fixture",
                        model_id="controlled", usage=ModelUsage())
                    if variant == "tool":
                        values["proposed_tools"] = (ProposedToolCall(call_id="x", tool_id="monitoring.collect",
                            arguments=JsonObject.from_value("monitoring.args/v1", {"target": "A"})),)
                    else:
                        from nerdush.turn.composition import payload
                        values["structured"] = payload(value)
                        if variant == "text": values["text"] = "unvalidated alternate answer"
                        if variant == "tokens": values["usage"] = ModelUsage(output_tokens=100000)
                        if variant == "provider": values["provider_id"] = "other"
                    return ModelOutput(**values)
                h.provider.hook = bad
                _, response, validation = await composed(h)
                result = await h.answers.validator.validate(validation)
                self.assertEqual(response.draft.outcome, "failure")
                self.assertEqual(result.verdict.status, "accepted")
                self.assertEqual(len(h.source.calls), 2)
                self.assertEqual(response.used.calls, 1)

    async def test_prompt_uses_real_frozen_catalog_and_unchanged_prefix_for_review(self):
        h = await fixture(self.temp.name)
        request, _, validation = await composed(h)
        await h.answers.validator.validate(validation)
        first, second = [call[0] for call in h.provider.calls]
        self.assertEqual(first.logical_prefix_digest, second.logical_prefix_digest)
        self.assertEqual(first.history, request.execution.context.memory.turns)
        self.assertEqual(first.current_user_text, h.turn.user_text)
        self.assertIn("Frozen archive index", first.stable_catalog_text)
        check_prompt(h.turn, h.request.memory, h.plan, first)
        self.assertFalse(first.tools)
        self.assertTrue(all(b.trust == "untrusted_data" for b in first.dynamic_suffix))
        self.assertNotEqual(first.dynamic_suffix[-1], second.dynamic_suffix[-1])

    async def test_missing_stable_catalog_is_not_silently_omitted(self):
        h = await fixture(self.temp.name)
        read = h.services.artifacts.read
        async def missing(scope, ref):
            if ref.data_type == "memory_catalog": raise KeyError("artifact_not_found")
            return await read(scope, ref)
        h.services.artifacts.read = missing
        with self.assertRaises(KeyError): await composed(h)
        self.assertFalse(h.provider.calls)

    async def test_collection_wrapper_omission_keeps_full_outputs_and_projections(self):
        h = await fixture(self.temp.name)
        result = (await h.runtime.execute_round(h.request)).result
        material = await h.answers.composer.loader.load(h.plan, result)
        packed = model_material(material)
        self.assertTrue(any(i.reference.data_type == "source_page" for i in material.items))
        self.assertFalse(any(i.reference.data_type == "source_page" for i in packed))
        self.assertEqual(sum(i.reference.data_type == "tool_raw" for i in packed), 2)
        self.assertEqual(sum(i.reference.data_type == "evidence_projection" for i in packed), 2)
        historical = next(i for i in material.items if i.reference.data_type == "evidence_index").model_copy(update={"kind": "memory"})
        self.assertEqual(model_material(material.model_copy(update={"items": (historical,)})), ())
        for item in material.items:
            stored = await h.services.artifacts.read(h.plan.scope, item.reference)
            self.assertEqual(stored, item.payload)

    async def test_output_tampering_and_missing_receipt_are_rejected_without_review(self):
        for update in ({"text": "Fabricated status"}, {"attachments": ()}, {"language": "es"}, {"evidence_refs": ()}):
            with self.subTest(update=update), TemporaryDirectory() as directory:
                h = await fixture(directory)
                request, response, validation = await composed(h)
                altered = response.draft.model_copy(update=update)
                out = await h.answers.validator.validate(validation.model_copy(update={"draft": altered}))
                self.assertEqual(out.verdict.status, "rejected")
                self.assertEqual(len(h.provider.calls), 1)

    async def test_invented_citation_coverage_language_and_leaked_reasoning_are_repairable(self):
        for update in ({"citations": ("imaginary",)}, {"covered_ids": ()}, {"language": "es"},
                       {"prose": "<analysis>private work</analysis>Answer"}):
            with self.subTest(update=update), TemporaryDirectory() as directory:
                h = await fixture(directory)
                h.provider.hook = lambda value, _: value.model_copy(update=update)
                _, _, validation = await composed(h)
                out = await h.answers.validator.validate(validation)
                self.assertIn(out.verdict.status, {"repair_required", "rejected"})
                self.assertEqual(len(h.provider.calls), 1)

    async def test_freshness_remains_bound_to_execution_completion_as_planned(self):
        h = await fixture(self.temp.name)
        _, _, validation = await composed(h)
        h.now[0] += timedelta(minutes=2)
        result = await h.answers.validator.validate(validation)
        self.assertEqual(result.verdict.status, "accepted")
        self.assertEqual(len(h.source.calls), 2)
        self.assertEqual(len(h.provider.calls), 2)

    async def test_semantic_rejection_repairs_without_reexecuting_collectors(self):
        h = await fixture(self.temp.name, "investigation")
        reviews = []
        def review(value, _):
            if isinstance(value, SemanticReview):
                reviews.append(value)
                if len(reviews) == 1:
                    return value.model_copy(update={"accepted": False, "problems": (
                        Problem(code="unsupported_claim", message="Correct the unsupported status claim.", retryable=True),)})
            return value
        h.provider.hook = review
        life = lifecycle(h)
        life.composer, life.validator = h.answers.composer, h.answers.validator
        result = await graph(life).run(life.request)
        self.assertEqual((result.status, result.problem), ("completed", None))
        self.assertEqual(result.model_used.calls, 4)
        self.assertEqual(result.repair_attempt, 1)
        self.assertEqual(len(h.source.calls), 2)
        self.assertEqual(len(life.memory.commits), 1)
        third_prompt = h.provider.calls[2][0]
        self.assertIn("unsupported_claim", third_prompt.dynamic_suffix[-1].text)
        self.assertEqual(len(third_prompt.history), 1)

    async def test_exhausted_repair_calls_end_in_honest_failure_not_unreviewed_text(self):
        h = await fixture(self.temp.name)
        h.provider.hook = lambda value, _: value.model_copy(update={"accepted": False, "problems": (
            Problem(code="unsupported", message="Unsupported claim."),)}) if isinstance(value, SemanticReview) else value
        life = lifecycle(h)
        life.composer, life.validator = h.answers.composer, h.answers.validator
        result = await graph(life).run(life.request)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.outcome.draft.outcome, "failure")
        self.assertEqual(len(h.provider.calls), 2)
        self.assertNotIn("hosts are up", result.receipt.canonical.assistant_text)

    async def test_review_wrong_draft_digest_rejects(self):
        h = await fixture(self.temp.name)
        h.provider.hook = lambda value, _: value.model_copy(update={"draft_digest": "0" * 64}) if isinstance(value, SemanticReview) else value
        _, _, validation = await composed(h)
        result = await h.answers.validator.validate(validation)
        self.assertEqual(result.verdict.status, "rejected")
        self.assertEqual(result.used.calls, 1)

    async def test_validation_budget_is_enforced_by_graph(self):
        h = await fixture(self.temp.name)
        life = lifecycle(h)
        life.composer, life.validator = h.answers.composer, h.answers.validator
        validate = life.validator.validate
        async def excess(request):
            response = await validate(request)
            return response.model_copy(update={"used": ModelCallCounts(calls=3)})
        life.validator.validate = excess
        result = await graph(life).run(life.request)
        self.assertEqual(result.status, "failed")
        self.assertFalse(life.memory.commits)

    async def test_composition_and_review_replay_after_service_restart_do_not_call_provider(self):
        h = await fixture(self.temp.name)
        request, response, validation = await composed(h)
        first = await h.answers.validator.validate(validation)
        wire(h, self.temp.name)
        second = await h.answers.composer.compose(request)
        again = await h.answers.validator.validate(validation)
        self.assertEqual(response, second)
        self.assertEqual(first, again)
        self.assertEqual(len(h.provider.calls), 2)
