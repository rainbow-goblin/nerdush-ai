"""Incomplete derived passports cannot strand durable source ranges."""
import asyncio
import traceback
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from nerdush.config import ConversationSegmentSettings
from nerdush.models.registry import ResolvedChatCandidate
from nerdush.memory.conversation_segments import (
    ConversationEventDraft, SegmentSummarizer, SummaryBase, build_passport, reduce_passports,
)
from nerdush.memory.outbox import OutboxJob, PersistenceWorker
from nerdush.memory.session_records import SessionMessageRecord
from test_segment_manager import system, turn, freeze


def records(start=11):
    return [SessionMessageRecord(id=f"source-{seq}", seq=seq, role=role, content=f"source text {seq}")
            for seq, role in ((start, "user"), (start + 1, "assistant"))]


def passport(rows, summary, **extra):
    return build_passport(records=rows, tenant_id="t", user_id="u", session_id="s", thread_id="thread",
        chunk_no=1, close_reason="context_budget", summary=summary, summary_origin="test_llm", **extra)


class Models:
    def __init__(self, responses, *, parse=True):
        self.responses, self.parse, self.prompts, self.schemas = list(responses), parse, [], []

    def resolve_chat_candidates(self, *_args, **_kwargs):
        return [ResolvedChatCandidate("test", "connection")]

    def chat(self, *_args, **_kwargs):
        return self

    def connection(self, _name):
        return SimpleNamespace(driver="openai")

    def with_structured_output(self, schema):
        self.schemas.append(schema)
        return self

    async def ainvoke(self, prompt):
        self.prompts.append(prompt)
        value = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return self.schemas[-1].model_validate(value) if self.parse else SummaryBase.model_validate(value)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_refs", [[5], [], [9, 10]])
async def test_page_schema_rejects_old_or_empty_references_and_repairs_with_feedback(bad_refs):
    bad = {"title": "Page", "summary": "Derived", "events": [
        {"kind": "goal", "text": "Keep source", "message_seqs": bad_refs}]}
    good = {**bad, "events": [{**bad["events"][0], "message_seqs": [11]}]}
    models = Models([bad, good])
    summary, _, status = await SegmentSummarizer(models, ConversationSegmentSettings()).summarize(records())
    assert status == "complete" and summary.events[0].message_seqs == [11]
    assert len(models.prompts) == 2 and "REPAIR REQUIRED" in models.prompts[1]
    with pytest.raises(ValidationError):
        models.schemas[0].model_validate(bad)


@pytest.mark.asyncio
async def test_assistant_correction_is_repaired_without_promoting_assistant_authority():
    earlier = passport(records(1), SummaryBase(title="Earlier", summary="Source", events=[
        ConversationEventDraft(kind="constraint", text="Keep source", status="active", message_seqs=[1])]), archive_status="complete")
    previous = reduce_passports([earlier])
    event = {"kind": "constraint", "text": "Correction", "message_seqs": [12],
             "supersedes": [previous.events[0].event_id]}
    bad = {"title": "Page", "summary": "Derived", "events": [event]}
    models = Models([bad, {**bad, "events": [{**event, "message_seqs": [11]}]}])
    summary, _, status = await SegmentSummarizer(models, ConversationSegmentSettings()).summarize(records(), previous)
    assert status == "complete" and summary.events[0].message_seqs == [11]
    assert "unconfirmed_event_correction" in models.prompts[1]


@pytest.mark.asyncio
async def test_wrong_scope_correction_is_repaired_or_partial_before_reduction():
    earlier = passport(records(1), SummaryBase(title="Earlier", summary="Source", events=[
        ConversationEventDraft(kind="constraint", text="Keep source", status="active",
                               scope="active_thread", message_seqs=[1])]), archive_status="complete")
    previous = reduce_passports([earlier])
    event = {"kind": "constraint", "text": "Correction", "message_seqs": [11],
             "scope": "session", "supersedes": [previous.events[0].event_id]}
    bad = {"title": "Page", "summary": "Derived", "events": [event]}
    models = Models([bad, {**bad, "events": [{**event, "scope": "active_thread"}]}])
    summary, _, status = await SegmentSummarizer(models, ConversationSegmentSettings()).summarize(records(), previous)
    assert status == "complete" and summary.events[0].scope == "active_thread"
    assert "correction_scope_mismatch" in models.prompts[1]
    rejected = passport(records(), SummaryBase.model_validate(bad), previous=previous, archive_status="complete")
    assert rejected.archive_status == "partial" and rejected.events == []
    assert rejected.extraction_errors == ["correction_scope_mismatch"]


@pytest.mark.asyncio
async def test_exhausted_semantic_repair_preserves_valid_events_and_explicit_errors():
    bad = {"title": "Page", "summary": "Derived", "events": [
        {"kind": "goal", "text": "Valid", "message_seqs": [11]},
        {"kind": "claim", "text": "Wrong earlier source", "message_seqs": [5]}]}
    models = Models([bad], parse=False)
    summary, _, status = await SegmentSummarizer(models, ConversationSegmentSettings()).summarize(records())
    result = passport(records(), summary, archive_status=status)
    assert len(models.prompts) == 2 and result.archive_status == "partial"
    assert result.extraction_errors == ["unknown_event_message_reference"]
    assert [event.text for event in result.events] == ["Valid"]
    assert result.transcript_ref.from_seq == 11 and result.transcript_ref.to_seq == 12


@pytest.mark.asyncio
async def test_unexpected_extractor_exception_preserves_source_and_releases_archive_range():
    s = await system()
    await turn(s, 1)
    original = await s.sessions.load_records(s.thread, 0, -1)
    s.summarizer.summarize.side_effect = ValueError("critical_continuity_state_exceeds_prompt_budget")
    job = await freeze(s)
    await s.manager.process_segment_archive(job)
    meta = await s.sessions.metadata(s.thread)
    assert meta["archived_seq_to"] == "2" and "freeze_job" not in meta
    assert meta["passport_status"] == "partial"
    assert await s.sessions.load_records(s.thread, 0, -1) == original
    assert (await s.store.get(job["chunk_id"])).extraction_errors == ["extractor_exception:ValueError"]
    with pytest.raises(RuntimeError, match="segment_extraction_retry_pending:partial"):
        await s.manager.process_segment_extract(job)


@pytest.mark.asyncio
async def test_frozen_dead_job_is_recovered_once_without_resetting_transcript_or_identity():
    s = await system()
    await turn(s, 1)
    payload = await freeze(s)
    await s.outbox.ensure_group()
    stream_id, fields = (await s.outbox.claim("old", count=1, reclaim_idle_ms=30000))[0]
    original = s.outbox.decode(stream_id, fields)
    await s.outbox.fail(stream_id, original, error_type="RuntimeError", max_attempts=1)
    assert await s.raw.xlen(s.outbox.DEAD_STREAM_KEY) == 1
    await s.manager.queue_completed_turn(s.thread)
    await s.manager.queue_completed_turn(s.thread)
    assert await s.raw.xlen(s.outbox.DEAD_STREAM_KEY) == 0
    rows = await s.raw.xrange(s.outbox.STREAM_KEY)
    assert len(rows) == 1 and s.outbox.decode(*rows[0]) == original
    worker = PersistenceWorker(s.outbox, {"segment_archive": s.manager.process_segment_archive},
                               batch_size=1, reclaim_idle_seconds=30, max_attempts=5)
    assert (await worker.run_once())["completed"] == 1
    assert (await s.sessions.metadata(s.thread))["archived_seq_to"] == str(payload["message_seq_to"])
    assert len(await s.sessions.load_records(s.thread, 0, -1)) == 2


@pytest.mark.asyncio
async def test_worker_preserves_original_handler_traceback():
    async def original_handler_failure(_payload):
        await asyncio.sleep(0)
        raise RuntimeError("original failure")
    worker = PersistenceWorker(SimpleNamespace(), {}, batch_size=1, reclaim_idle_seconds=30, max_attempts=5)
    with pytest.raises(RuntimeError) as caught:
        await worker._run_with_lease(original_handler_failure, OutboxJob("j", "kind", {}), "1-0", "token", 30)
    frames = traceback.extract_tb(caught.value.__traceback__)
    assert frames[-1].name == "original_handler_failure"


@pytest.mark.asyncio
async def test_partial_prefix_stays_raw_under_pressure_until_repaired():
    from test_nonblocking_segments import policy, prepare
    s = await system()
    policy(s, hot=1500)
    s.summarizer.summarize.return_value = (SummaryBase(title="Pending", summary="Source retained"),
                                         "deterministic_fallback", "summary_unavailable")
    await turn(s, 1, "original " + "x" * 1200)
    first = await s.manager.queue_completed_turn(s.thread)
    await s.manager.process_segment_archive(first)
    s.summarizer.summarize.return_value = (SummaryBase(title="Ready", summary="Source"), "test_llm", "complete")
    for number in (2, 3):
        await turn(s, number, "later " + "y" * 1200)
        await s.manager.process_segment_archive(await s.manager.queue_completed_turn(s.thread))
    prompt = await prepare(s)
    assert not prompt.rolled_over and prompt.catalog_context == ""
    assert prompt.messages[0].content.startswith("original ")
    assert (await s.sessions.metadata(s.thread))["window_start_seq"] == "1"
    await s.manager.process_segment_extract(first)
    assert (await prepare(s)).rolled_over
    assert len(await s.sessions.load_records(s.thread, 0, -1)) == 6


@pytest.mark.asyncio
async def test_partial_sealed_archive_finishes_and_repair_updates_finalization_health():
    s = await system()
    await turn(s, 1)
    s.summarizer.summarize.return_value = (SummaryBase(title="Pending", summary="Source retained"),
                                         "deterministic_fallback", "summary_unavailable")
    await s.manager.close_session(s.conversation)
    finalizer = s.outbox.decode(*(await s.raw.xrange(s.outbox.STREAM_KEY))[0])
    await s.manager.process_session_finalize(finalizer.payload)
    meta = await s.sessions.metadata(s.thread)
    assert meta["state"] == "ended" and meta["archived_seq_to"] == meta["sealed_seq_to"] == "2"
    assert meta["finalization_status"] == "partial" and "freeze_job" not in meta
    repair = next(s.outbox.decode(*row) for row in await s.raw.xrange(s.outbox.STREAM_KEY)
                  if row[1]["kind"] == "segment_extract")
    s.summarizer.summarize.return_value = (SummaryBase(title="Ready", summary="Source"), "test_llm", "complete")
    await s.manager.process_segment_extract(repair.payload)
    meta = await s.sessions.metadata(s.thread)
    assert meta["finalization_status"] == "complete" and meta["state"] == "ended"
    assert len(await s.sessions.load_records(s.thread, 0, -1)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["store", "passports"])
async def test_canonical_write_failure_cannot_advance_archive_cursor(owner):
    s = await system()
    await turn(s, 1)
    job = await freeze(s)
    getattr(s, owner).upsert = AsyncMock(side_effect=RuntimeError("canonical storage unavailable"))
    with pytest.raises(RuntimeError, match="canonical storage unavailable"):
        await s.manager.process_segment_archive(job)
    meta = await s.sessions.metadata(s.thread)
    assert meta["archived_seq_to"] == "0" and meta["freeze_job"]
    assert len(await s.sessions.load_records(s.thread, 0, -1)) == 2


@pytest.mark.asyncio
async def test_startup_recovers_exact_frozen_archive_and_sealed_finalizer_only():
    s = await system()
    await turn(s, 1)
    frozen = await freeze(s)
    await s.manager.close_session(s.conversation)
    jobs = [s.outbox.decode(*row) for row in await s.raw.xrange(s.outbox.STREAM_KEY)]
    await s.raw.delete(s.outbox.STREAM_KEY)
    unrelated = [OutboxJob("segment-extract:" + frozen["chunk_id"], "segment_extract", frozen),
                 OutboxJob("old-epoch", "segment_archive", {**frozen, "epoch": "old"}),
                 OutboxJob("other-range", "segment_archive", {**frozen, "message_seq_to": 100})]
    for job in [*jobs, *unrelated]:
        await s.raw.xadd(s.outbox.DEAD_STREAM_KEY, s.outbox.fields(job))
    assert await s.manager.recover_stalled_archives() == 2
    assert await s.manager.recover_stalled_archives() == 0
    assert [s.outbox.decode(*row) for row in await s.raw.xrange(s.outbox.STREAM_KEY)] == jobs
    assert [s.outbox.decode(*row) for row in await s.raw.xrange(s.outbox.DEAD_STREAM_KEY)] == unrelated
    await s.manager.process_segment_archive(jobs[0].payload)
    await s.manager.process_session_finalize(jobs[1].payload)
    assert (await s.sessions.metadata(s.thread))["finalization_status"] == "complete"


@pytest.mark.asyncio
async def test_older_archive_completion_cannot_overwrite_newer_repair_health():
    s = await system()
    await turn(s, 1)
    job = await freeze(s)
    await s.raw.hset(s.sessions._meta_key(s.thread), "archived_seq_to", "2")
    await s.sessions.record_passport_status(s.thread, revision=2, status="complete", covered_seq_to=2,
                                          epoch=job["epoch"])
    assert await s.sessions.ready_segment(s.thread, chunk_id=job["chunk_id"], revision=1,
                                         epoch=job["epoch"], passport_status="partial")
    meta = await s.sessions.metadata(s.thread)
    assert meta["ledger_revision"] == "2" and meta["passport_status"] == "complete"
    assert "freeze_job" not in meta and "passport_ready_at" in meta


@pytest.mark.asyncio
async def test_exhausted_background_repair_does_not_freeze_later_source_archives():
    s = await system()
    await turn(s, 1)
    first = await freeze(s)
    await s.outbox.ensure_group()
    claimed = (await s.outbox.claim("test", count=1, reclaim_idle_ms=30000))[0]
    s.summarizer.summarize.return_value = (SummaryBase(title="Pending", summary="Source retained"),
                                         "deterministic_fallback", "summary_unavailable")
    await s.manager.process_segment_archive(first)
    await s.outbox.complete(claimed[0], s.outbox.decode(*claimed).job_id)
    worker = PersistenceWorker(s.outbox, {"segment_extract": s.manager.process_segment_extract},
                               batch_size=1, reclaim_idle_seconds=30, max_attempts=1)
    assert (await worker.run_once())["dead"] == 1
    dead = [s.outbox.decode(*row) for row in await s.raw.xrange(s.outbox.DEAD_STREAM_KEY)]
    assert len(dead) == 1 and dead[0].kind == "segment_extract"
    assert await s.manager.recover_stalled_archives() == 0
    await turn(s, 2)
    second = await freeze(s)
    s.summarizer.summarize.return_value = (SummaryBase(title="Ready", summary="Source"), "test_llm", "complete")
    await s.manager.process_segment_archive(second)
    meta = await s.sessions.metadata(s.thread)
    assert meta["archived_seq_to"] == "4" and meta["passport_status"] == "partial"
    assert "freeze_job" not in meta and len(await s.sessions.load_records(s.thread, 0, -1)) == 4


@pytest.mark.asyncio
async def test_provisional_events_cannot_become_later_correction_targets():
    s = await system()
    summarizer = SegmentSummarizer(Models([]), s.settings)
    partial = SummaryBase(title="Provisional", summary="Source", events=[
        ConversationEventDraft(kind="constraint", text="May change during repair", status="active", message_seqs=[1])])
    summarizer.summarize = AsyncMock(side_effect=[(partial, "test_llm", "partial"),
        (SummaryBase(title="Later", summary="Source"), "test_llm", "complete")])
    s.manager.summarizer = summarizer
    await turn(s, 1)
    await s.manager.process_segment_archive(await freeze(s))
    await turn(s, 2)
    await s.manager.process_segment_archive(await freeze(s))
    assert summarizer.summarize.await_args_list[1].args[1] is None
