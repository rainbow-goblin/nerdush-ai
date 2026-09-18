import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from nerdush.contracts.composition import ModelProfile, SemanticReview
from nerdush.models.answer import RetryableModelFailure
from tests.composition.fixtures import Provider, composed, fixture, wire


class ModelTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def fallback(self, h, **updates):
        profile = h.answer_policy.profiles[0]
        secondary = profile.candidates[0].model_copy(update={"candidate_id": "secondary", "provider_id": "second", **updates})
        h.extra_providers = {"second": Provider()}
        h.answer_policy = h.answer_policy.model_copy(update={"profiles": (
            profile.model_copy(update={"candidates": (*profile.candidates, secondary)}),)})
        wire(h, self.temp.name)
        return h.extra_providers["second"]

    async def test_candidate_overflow_rechecks_budget_without_calling_small_candidate(self):
        h = await fixture(self.temp.name)
        secondary = self.fallback(h)
        h.provider.counter = lambda _: 400001
        _, response, validation = await composed(h)
        outcome = await h.answers.validator.validate(validation)
        self.assertEqual(outcome.verdict.status, "accepted")
        self.assertEqual(response.used.calls, 1)
        self.assertFalse(h.provider.calls)
        self.assertEqual(len(h.provider.counts), 2)
        self.assertEqual(len(secondary.calls), 2)
        self.assertEqual(secondary.calls[0][0].lineage.provider_id, "second")

    async def test_every_candidate_overflows_without_truncating_evidence(self):
        h = await fixture(self.temp.name)
        secondary = self.fallback(h)
        h.provider.counter = secondary.counter = lambda _: 400001
        request, response, validation = await composed(h)
        outcome = await h.answers.validator.validate(validation)
        self.assertEqual((response.draft.outcome, outcome.verdict.status), ("failure", "accepted"))
        self.assertFalse(h.provider.calls or secondary.calls)
        material = await h.answers.composer.loader.load(h.plan, request.execution)
        self.assertEqual(sum(i.reference.data_type == "evidence_projection" for i in material.items), 2)

    async def test_retryable_failure_uses_next_candidate_with_exact_e4_profile(self):
        h = await fixture(self.temp.name, "consultation", "E4")
        second = self.fallback(h)
        def fail(*_): raise RetryableModelFailure("Synthetic known rejection")
        h.provider.hook = fail
        _, response, validation = await composed(h)
        verdict = await h.answers.validator.validate(validation)
        self.assertEqual(response.used.calls, 2)
        self.assertEqual(verdict.used.calls, 2)
        self.assertEqual(verdict.verdict.status, "accepted")
        self.assertEqual(len(h.provider.calls), 2)
        self.assertEqual(len(second.calls), 2)
        for provider in (h.provider, second):
            self.assertTrue(all('"consultation_level":"E4"' in c[0].dynamic_suffix[-2].text for c in provider.calls))

    async def test_wrong_consultation_level_profile_is_never_used(self):
        h = await fixture(self.temp.name, "consultation", "E4")
        profile = h.answer_policy.profiles[0].model_copy(update={"consultation_level": "E2"})
        h.answer_policy = h.answer_policy.model_copy(update={"profiles": (profile,)})
        wire(h, self.temp.name)
        _, response, validation = await composed(h)
        result = await h.answers.validator.validate(validation)
        self.assertEqual(response.draft.outcome, "failure")
        self.assertEqual(result.verdict.status, "accepted")
        self.assertFalse(h.provider.calls)

    async def test_retry_attempts_debit_budget_and_leave_review_reservation(self):
        h = await fixture(self.temp.name, "investigation")
        profile = h.answer_policy.profiles[0]
        h.answer_policy = h.answer_policy.model_copy(update={"profiles": (profile.model_copy(update={
            "candidates": (profile.candidates[0].model_copy(update={"attempts": 20}),)}),)})
        wire(h, self.temp.name)
        def fail(*_): raise RetryableModelFailure("known failure")
        h.provider.hook = fail
        _, response, validation = await composed(h)
        self.assertEqual(response.used.calls, 3)
        result = await h.answers.validator.validate(validation)
        self.assertEqual(result.used.calls, 0)
        self.assertEqual(result.verdict.status, "accepted")
        self.assertEqual(len(h.provider.calls), 3)

    async def test_unknown_provider_outcome_does_not_failover(self):
        h = await fixture(self.temp.name, "investigation")
        second = self.fallback(h)
        def fail(*_): raise OSError("unknown network result")
        h.provider.hook = fail
        request, response, validation = await composed(h)
        result = await h.answers.validator.validate(validation)
        self.assertEqual(response.draft.outcome, "failure")
        self.assertEqual(result.verdict.status, "accepted")
        self.assertEqual(response.used.calls, 1)
        self.assertFalse(second.calls)
        replay = await h.answers.composer.compose(request)
        self.assertEqual(replay, response)
        self.assertEqual(len(h.provider.calls), 1)

    async def test_timeout_is_unknown_and_does_not_start_fallback(self):
        h = await fixture(self.temp.name, "investigation")
        second = self.fallback(h)
        profile = h.answer_policy.profiles[0]
        h.answer_policy = h.answer_policy.model_copy(update={"profiles": (profile.model_copy(update={
            "candidates": (profile.candidates[0].model_copy(update={"timeout_ms": 10}), profile.candidates[1])}),)})
        wire(h, self.temp.name)
        cancelled = []
        async def slow(value, _):
            try: await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
            return value
        h.provider.hook = slow
        _, response, _ = await composed(h)
        self.assertEqual(response.draft.outcome, "failure")
        self.assertEqual(response.used.calls, 1)
        self.assertEqual(cancelled, [True])
        self.assertFalse(second.calls)

    async def test_cancelled_claim_requires_reconciliation_after_restart(self):
        h = await fixture(self.temp.name)
        from nerdush.contracts.lifecycle import CompositionRequest
        result = (await h.runtime.execute_round(h.request)).result
        request = CompositionRequest(input=h.turn, plan=h.plan, execution=result, attempt=0,
            operation_key="cancelled", model_remaining=h.request.model_remaining)
        entered = asyncio.Event()
        async def slow(value, _):
            entered.set()
            await asyncio.sleep(10)
            return value
        h.provider.hook = slow
        task = asyncio.create_task(h.answers.composer.compose(request))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        wire(h, self.temp.name)
        with self.assertRaisesRegex(ValueError, "outcome_unknown"):
            await h.answers.composer.compose(request)
        self.assertEqual(len(h.provider.calls), 1)

    async def test_policy_change_conflicts_with_previous_model_operation(self):
        h = await fixture(self.temp.name)
        request, _, _ = await composed(h)
        h.answer_policy = h.answer_policy.model_copy(update={"revision": "different"})
        wire(h, self.temp.name)
        with self.assertRaisesRegex(ValueError, "operation_conflict"):
            await h.answers.composer.compose(request)
        self.assertEqual(len(h.provider.calls), 1)

    async def test_semantic_review_unavailable_never_accepts_unreviewed_answer(self):
        h = await fixture(self.temp.name)
        def fail(value, _):
            if isinstance(value, SemanticReview): raise OSError("provider lost reply")
            return value
        h.provider.hook = fail
        _, response, validation = await composed(h)
        result = await h.answers.validator.validate(validation)
        self.assertEqual(result.verdict.status, "rejected")
        self.assertEqual(result.used.calls, 1)

    async def test_zero_review_budget_does_not_call_provider(self):
        h = await fixture(self.temp.name)
        _, _, validation = await composed(h)
        from nerdush.contracts.lifecycle import ModelCallCounts
        result = await h.answers.validator.validate(validation.model_copy(update={"model_remaining": ModelCallCounts()}))
        self.assertEqual(result.verdict.status, "rejected")
        self.assertEqual(result.verdict.problems[0].code, "answer_review_budget_exhausted")
        self.assertEqual(len(h.provider.calls), 1)
