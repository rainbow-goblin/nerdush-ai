import asyncio
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from nerdush.contracts.acquisition import ArtifactRead
from nerdush.contracts.base import digest
from nerdush.contracts.identity import ArtifactRef
from nerdush.contracts.memory_runtime import (ArchivePassport, ConversationArchive, MemoryCatalog, SegmentBudget,
    dynamics, parent_matches)
from nerdush.memory.store import MemoryConflict
from tests.memory.fixtures import append, commit_input, policy, services


class ArchiveTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = services(self.temp.name)
        self.initial = await self.h.memory.open(self.h.f.scope)

    async def test_rollover_retains_full_archive_overlap_and_new_frozen_catalog(self):
        h = self.h
        for n in range(4):
            previous, _ = await append(h, n)
        current = await h.memory.rollover(h.f.scope, expected=previous.fingerprint(), operation_key='roll:1')
        self.assertEqual(current.turns, previous.turns[-2:])
        self.assertNotEqual(current.segment_id, previous.segment_id)
        self.assertNotEqual(current.stable_catalog, previous.stable_catalog)
        catalog = MemoryCatalog.model_validate_json((await h.artifacts.read(h.f.scope, current.stable_catalog)).encoded)
        self.assertEqual(len(catalog.entries), 1)
        self.assertIsNone(catalog.entries[0].passport)
        archive = ConversationArchive.model_validate_json((await h.artifacts.read(h.f.scope, catalog.entries[0].archive)).encoded)
        self.assertEqual(archive.turns, previous.turns)
        self.assertEqual(await h.memory.rollover(h.f.scope, expected=previous.fingerprint(), operation_key='roll:1'), current)
        with self.assertRaises(MemoryConflict):
            await h.memory.rollover(h.f.scope, expected=current.fingerprint(), operation_key='roll:1')
        after, receipt = await append(h, 4)
        self.assertEqual(receipt.canonical.sequence, 4)
        self.assertEqual(after.turns[:-1], current.turns)

    async def test_async_completion_changes_neither_active_c_nor_snapshot_digest(self):
        h = self.h
        before, _ = await append(h)
        current = await h.memory.rollover(h.f.scope, expected=before.fingerprint(), operation_key='roll:1')
        frozen = await h.artifacts.read(h.f.scope, current.stable_catalog)
        job = await h.memory.run_archive_job(h.f.scope)
        passport = ArchivePassport.model_validate_json((await h.artifacts.read(h.f.scope, job.result)).encoded)
        self.assertEqual(passport.turn_ids, (before.turns[0].turn_id,))
        self.assertEqual(passport.transcript_digest, digest([t.model_dump(mode='json') for t in before.turns]))
        self.assertEqual(await h.memory.load(h.f.scope), current)
        self.assertEqual(await h.artifacts.read(h.f.scope, current.stable_catalog), frozen)
        latest, _ = await append(h, 1)
        next_segment = await h.memory.rollover(h.f.scope, expected=latest.fingerprint(), operation_key='roll:2')
        catalog = MemoryCatalog.model_validate_json((await h.artifacts.read(h.f.scope, next_segment.stable_catalog)).encoded)
        self.assertEqual(catalog.entries[0].passport, job.result)

    async def test_close_archives_session_from_canonical_commits_without_overlap_duplication(self):
        h = self.h
        for n in range(3):
            snapshot, _ = await append(h, n)
        await h.memory.rollover(h.f.scope, expected=snapshot.fingerprint(), operation_key='roll')
        for n in range(3, 6):
            snapshot, _ = await append(h, n)
        closed = await h.memory.close(h.f.scope, expected=snapshot.fingerprint(), operation_key='close')
        self.assertTrue(dynamics(closed).closed)
        self.assertEqual(await h.memory.close(h.f.scope, expected=snapshot.fingerprint(), operation_key='close'), closed)
        self.assertEqual(await h.memory.open(h.f.scope), closed)
        archives = []
        for job in await h.memory.jobs(h.f.scope, 'archive'):
            ref = ArtifactRef.model_validate(job.payload.unpack()['archive'])
            archive = ConversationArchive.model_validate_json((await h.artifacts.read(h.f.scope, ref)).encoded)
            archives.append(archive)
        session = next(a for a in archives if a.kind == 'session')
        self.assertEqual([t.sequence for t in session.turns], list(range(6)))
        self.assertEqual(len(set(t.turn_id for t in session.turns)), 6)
        commit, context = await commit_input(h, closed, 7)
        with self.assertRaisesRegex(MemoryConflict, 'session_closed'):
            await h.memory.commit(commit, context=context)
        for _ in archives:
            self.assertEqual((await h.memory.run_archive_job(h.f.scope)).status, 'done')
        self.assertIsNone(await h.memory.run_archive_job(h.f.scope))

    async def test_empty_session_close_is_idempotent_and_has_no_fake_archive(self):
        h = self.h
        closed = await h.memory.close(h.f.scope, expected=self.initial.fingerprint(), operation_key='close-empty')
        self.assertTrue(dynamics(closed).closed)
        self.assertFalse(await h.memory.jobs(h.f.scope))

    async def test_zero_overlap_keeps_global_sequence_and_canonical_follow_up_parent(self):
        with TemporaryDirectory() as directory:
            h = services(directory, config=policy(overlap_turns=0))
            await h.memory.open(h.f.scope)
            before, _ = await append(h)
            current = await h.memory.rollover(h.f.scope, expected=before.fingerprint(), operation_key='roll')
            self.assertFalse(current.turns)
            parent = dynamics(before).last_intent
            self.assertTrue(parent_matches(current, parent.turn_id, parent.fingerprint()))
            self.assertFalse(parent_matches(current, parent.turn_id, '0' * 64))
            updated, receipt = await append(h, 1)
            self.assertEqual(receipt.canonical.sequence, 1)

    async def test_budget_is_snapshot_and_candidate_specific_not_a_fixed_length_cap(self):
        h = self.h
        snapshot, _ = await append(h)
        def budget(count, limit=1000):
            return SegmentBudget(scope=h.f.scope, snapshot_digest=snapshot.fingerprint(), provider_id='p', model_id='m',
                measured_input_tokens=count, input_budget_tokens=limit)
        self.assertEqual(await h.memory.prepare_segment(budget(799), operation_key='under'), snapshot)
        rolled = await h.memory.prepare_segment(budget(800), operation_key='at-threshold')
        self.assertNotEqual(rolled.segment_id, snapshot.segment_id)
        self.assertEqual(dynamics(rolled).next_sequence, 1)
        with self.assertRaises(MemoryConflict):
            await h.memory.prepare_segment(budget(700), operation_key='stale')
        with self.assertRaisesRegex(MemoryConflict, 'no_new_turns'):
            await h.memory.prepare_segment(budget(900).model_copy(update={'snapshot_digest': rolled.fingerprint()}), operation_key='would-loop')

    async def test_archive_failure_does_not_block_turn_commit_or_mutate_c(self):
        h = self.h
        snapshot, _ = await append(h)
        rolled = await h.memory.rollover(h.f.scope, expected=snapshot.fingerprint(), operation_key='roll')
        original = h.memory.store._put
        h.memory.store._put = lambda *_: (_ for _ in ()).throw(OSError('disk failure'))
        with self.assertRaises(OSError):
            await h.memory.run_archive_job(h.f.scope)
        self.assertEqual(await h.memory.load(h.f.scope), rolled)
        h.memory.store._put = original
        updated, _ = await append(h, 1)
        self.assertEqual(updated.stable_catalog, rolled.stable_catalog)

    async def test_recall_is_explicit_scoped_dynamic_and_cleared_after_commit(self):
        h = self.h
        snapshot, _ = await append(h)
        rolled = await h.memory.rollover(h.f.scope, expected=snapshot.fingerprint(), operation_key='roll')
        self.assertFalse(rolled.retrieved_segments)
        catalog = MemoryCatalog.model_validate_json((await h.artifacts.read(h.f.scope, rolled.stable_catalog)).encoded)
        ref = catalog.entries[0].archive
        recalled = await h.memory.recall(h.f.scope, expected=rolled.fingerprint(), references=(ref,))
        self.assertEqual((recalled.turns, recalled.stable_catalog), (rolled.turns, rolled.stable_catalog))
        self.assertEqual(recalled.retrieved_segments, (ref,))
        for refs in ((ref, ref), (rolled.stable_catalog,), (ref.model_copy(update={'scope': h.f.scope.model_copy(update={'session_id': 'other'})}),)):
            with self.assertRaises(ValueError):
                await h.memory.recall(h.f.scope, expected=recalled.fingerprint(), references=refs)
        updated, _ = await append(h, 1)
        self.assertFalse(updated.retrieved_segments)
        part = await h.artifacts.read_part(ArtifactRead(scope=h.f.scope, reference=ref, offset=0, chars=20))
        all_text = (await h.artifacts.read(h.f.scope, ref)).encoded
        self.assertEqual(part.text, all_text[:20])
        self.assertEqual(part.next_offset, 20)
        with self.assertRaises(ValueError):
            await h.artifacts.read_part(ArtifactRead(scope=h.f.scope, reference=ref, offset=len(all_text) + 1, chars=20))

    async def test_concurrent_rollover_has_one_archive_and_no_duplicate_jobs(self):
        h = self.h
        snapshot, _ = await append(h)
        other = services(self.temp.name)
        results = await asyncio.gather(*(m.rollover(h.f.scope, expected=snapshot.fingerprint(), operation_key='same-roll')
                                        for m in (h.memory, other.memory)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(await h.memory.jobs(h.f.scope, 'archive')), 1)
        claims = await asyncio.gather(*(m.claim_job(h.f.scope, 'archive') for m in (h.memory, other.memory)))
        self.assertEqual(sum(c is not None for c in claims), 1)
