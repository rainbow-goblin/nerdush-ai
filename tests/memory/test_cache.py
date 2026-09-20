from tests.redis_support import redis_backend
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, IsolatedAsyncioTestCase

from nerdush.contracts.base import digest
from nerdush.contracts.models import ModelUsage
from nerdush.models.answer import ModelJournal
from tests.contracts.fixtures import fixture
from tests.composition.fixtures import composed, fixture as answer_fixture


class CacheTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.journal = ModelJournal(redis_backend(Path(self.tmp.name) / 'models.redis'))
        self.cache = self.journal.cache
        self.f = fixture()

    def task(self, key):
        return SimpleNamespace(scope=self.f.scope, operation_key=key)

    def test_unknown_usage_is_not_reported_as_zero_hit_rate(self):
        task = self.task('unknown')
        self.cache.start(task, self.f.prompt, 0)
        self.cache.finish(task, 0, 'completed', ModelUsage())
        report = self.cache.report(self.f.scope)
        self.assertEqual((report.attempts, report.reported_samples, report.unknown_usage_samples), (1, 0, 1))
        self.assertIsNone(report.cached_fraction)
        second = self.task('measured')
        self.cache.start(second, self.f.prompt, 0)
        self.cache.finish(second, 0, 'completed', ModelUsage(input_tokens=100, cached_input_tokens=40))
        report = self.cache.report(self.f.scope)
        self.assertEqual((report.attempts, report.reported_samples, report.unknown_usage_samples), (2, 1, 1))
        self.assertEqual(report.cached_fraction, 0.4)

    def test_f_changes_preserve_prefix_but_model_or_segment_changes_reset_lineage(self):
        first = self.f.prompt
        self.cache.start(self.task('a'), first, 0)
        second = first.model_copy(update={'current_user_text': 'Different E', 'dynamic_suffix': ()})
        self.cache.start(self.task('b'), second, 0)
        events = self.cache.observations(self.f.scope)
        self.assertEqual(events[0].logical_prefix_digest, events[1].logical_prefix_digest)
        self.assertEqual(events[1].common_prefix_parts, len(events[1].prefix_parts))
        for index, field in enumerate(('provider_id', 'model_id', 'system_version', 'tool_surface_version', 'segment_id', 'stable_snapshot_id')):
            self.cache.start(self.task('different:' + str(index)), first.model_copy(update={
                'lineage': first.lineage.model_copy(update={field: 'different'})}), 0)
            self.assertEqual(self.cache.observations(self.f.scope)[-1].common_prefix_parts, 0)

    def test_prefix_digest_also_detects_content_change_without_version_bump(self):
        self.cache.start(self.task('a'), self.f.prompt, 0)
        changed = self.f.prompt.model_copy(update={'system_text': 'Changed policy'})
        self.cache.start(self.task('b'), changed, 0)
        events = self.cache.observations(self.f.scope)
        self.assertNotEqual(events[0].logical_prefix_digest, events[1].logical_prefix_digest)
        self.assertEqual(events[1].common_prefix_parts, 0)

    def test_restart_persists_measurements_and_scope_isolation(self):
        self.cache.start(self.task('a'), self.f.prompt, 0)
        other = ModelJournal(redis_backend(self.journal.backend)).cache
        self.assertEqual(other.observations(self.f.scope), self.cache.observations(self.f.scope))
        for field in ('tenant_id', 'thread_id', 'session_id'):
            self.assertEqual(other.report(self.f.scope.model_copy(update={field: 'other'})).attempts, 0)


class CacheRuntimeTests(IsolatedAsyncioTestCase):
    async def test_completed_model_operation_replay_does_not_double_count_usage(self):
        with TemporaryDirectory() as directory:
            h = await answer_fixture(directory)
            request, response, _ = await composed(h)
            report = h.answers.models.journal.cache.report(h.turn.scope)
            self.assertEqual(report.attempts, 1)
            again = await h.answers.composer.compose(request)
            self.assertEqual(again, response)
            self.assertEqual(len(h.provider.calls), 1)
            self.assertEqual(h.answers.models.journal.cache.report(h.turn.scope), report)

    async def test_cancelled_provider_dispatch_remains_unknown_and_is_not_replayed(self):
        with TemporaryDirectory() as directory:
            h = await answer_fixture(directory)
            async def cancelled(*_):
                raise asyncio.CancelledError()
            h.provider.complete = cancelled
            with self.assertRaises(asyncio.CancelledError):
                await composed(h)
            observations = h.answers.models.journal.cache.observations(h.turn.scope)
            self.assertEqual(len(observations), 1)
            self.assertEqual(observations[0].status, 'unknown')
            self.assertIsNone(observations[0].usage.cached_input_tokens)
            with self.assertRaisesRegex(ValueError, 'outcome_unknown'):
                await composed(h)
            self.assertEqual(len(h.answers.models.journal.cache.observations(h.turn.scope)), 1)
