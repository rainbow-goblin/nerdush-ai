"""Conversation availability while the real archive pipeline is delayed or fails."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from nerdush.config import ConversationSegmentSettings
from nerdush.context_budget import ModelInputBudgetExceeded, calculate_input_budget, prompt_fits
from nerdush.memory.conversation_segments import ConversationEventDraft, SummaryBase
from nerdush.memory.outbox import PersistenceWorker
from test_segment_manager import system, turn, freeze

pytestmark = pytest.mark.asyncio


def policy(s, *, segment=500, hot=4000):
    s.settings.segment_target_tokens = segment
    s.settings.hot_history_target_tokens = hot
    s.settings.chars_per_token = 1
    s.settings.per_message_overhead_tokens = 0
    s.settings.max_output_tokens = 256
    s.settings.tool_result_reserve_tokens = 0
    s.settings.safety_margin_tokens = 0
    s.settings.overlap_turns = 1


async def prepare(s, text="next question", *, context_length=1_000_000):
    budget = calculate_input_budget(
        s.settings, system_prompt="", tools=[], model_context_length=context_length,
    )
    return await s.manager.prepare(
        s.thread, text, current_messages=await s.manager.working_messages(s.thread),
        dynamic_context="", budget=budget,
    )


@pytest.mark.parametrize("fail", [False, True])
async def test_paused_or_failed_worker_does_not_hold_conversation_lease(fail):
    s = await system()
    policy(s, hot=1000)
    await turn(s, 0, "original " + "x" * 1200)
    job = await s.manager.queue_completed_turn(s.thread)
    entered, release = asyncio.Event(), asyncio.Event()
    result = s.summarizer.summarize.return_value

    async def extract(_):
        entered.set()
        await release.wait()
        if fail:
            raise RuntimeError("backend temporarily unavailable")
        return result

    s.summarizer.summarize.side_effect = extract
    worker = PersistenceWorker(
        s.outbox, {"segment_archive": s.manager.process_segment_archive},
        batch_size=1, reclaim_idle_seconds=1, max_attempts=3,
    )
    await worker.initialize()
    task = asyncio.create_task(worker.run_once())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        for number in range(1, 4):
            # Acquire the same lease used by an actual interactive request.
            async with s.manager.session_operation(s.thread):
                prompt = await asyncio.wait_for(prepare(s, f"question {number}"), 1)
                assert not prompt.rolled_over
                assert prompt.messages[0].content.startswith("original ")
                await turn(s, number, "tail " + "y" * 500)
                await s.manager.queue_completed_turn(s.thread)
        meta = await s.sessions.metadata(s.thread)
        assert meta["window_start_seq"] == "1" and meta["archived_seq_to"] == "0"
        assert json.loads(meta["freeze_job"]) == job
        assert "segment_state" not in meta
    finally:
        release.set()
        stats = await asyncio.wait_for(task, 3)
    assert stats["retried" if fail else "completed"] == 1
    assert len(await s.sessions.load_records(s.thread)) == 8
    if fail:
        assert (await s.sessions.metadata(s.thread))["archived_seq_to"] == "0"
        # A subsequent successful delivery archives the identical frozen source.
        s.summarizer.summarize.side_effect = None
        await s.manager.process_segment_archive(job)
    meta = await s.sessions.metadata(s.thread)
    next_job = json.loads(meta["freeze_job"])
    assert next_job["chunk_no"] == 2 and next_job["message_seq_from"] == 3
    assert next_job["message_seq_to"] == 4  # One complete turn, not the whole backlog.
    assert meta["window_start_seq"] == "1"


async def test_multiple_archived_segments_stay_hot_then_evict_only_required_prefix():
    s = await system()
    policy(s, hot=13_000)

    async def extract(records):
        return (SummaryBase(title="Goals", summary="Recorded goals", events=[
            ConversationEventDraft(kind="goal", text=f"goal-{records[0].seq}",
                                   status="active", message_seqs=[records[0].seq])
        ]), "test_llm", "complete")

    s.summarizer.summarize.side_effect = extract
    jobs = []
    for number in range(6):
        await turn(s, number, f"source-{number} " + "x" * 2000)
        job = await s.manager.queue_completed_turn(s.thread)
        jobs.append(job)
        await s.manager.process_segment_archive(job)
    first = await prepare(s)
    assert not first.rolled_over and first.catalog_context == ""
    assert len(first.messages) == 13
    assert (await s.sessions.metadata(s.thread))["window_start_seq"] == "1"
    await turn(s, 6, "source-6 " + "x" * 2000)
    await s.manager.process_segment_archive(await s.manager.queue_completed_turn(s.thread))
    prompt = await prepare(s)
    meta = await s.sessions.metadata(s.thread)
    capsule = json.loads(prompt.catalog_context)
    assert prompt.rolled_over and meta["window_start_seq"] == "3"
    assert capsule["covered_seq_to"] == 4 and capsule["source_segment_count"] == 2
    assert {e["text"] for e in capsule["events"]} == {"goal-1", "goal-3"}
    assert prompt.messages[0].content.startswith("source-1 ")  # Whole-turn overlap.
    assert prompt.messages[-2].content == "answer 6"
    assert len(await s.sessions.load_records(s.thread)) == 14
    # A completed old job cannot retire a newer in-flight range.
    await turn(s, 7, "new source " + "z" * 2000)
    pending = await s.manager.queue_completed_turn(s.thread)
    await s.manager.process_segment_archive(jobs[0])
    assert json.loads((await s.sessions.metadata(s.thread))["freeze_job"]) == pending
    assert (await s.sessions.metadata(s.thread))["active_capsule"] == prompt.catalog_context


async def test_archive_failure_and_oversized_capsule_keep_raw_source_available():
    s = await system()
    policy(s, hot=1500)
    s.settings.continuity.max_prompt_tokens = 512
    for number in range(3):
        await turn(s, number, "source " + "x" * 1000)
    s.summarizer.summarize.return_value = (
        SummaryBase(title="Large mandatory state", summary="Preserve source", events=[
            ConversationEventDraft(kind="constraint", text="constraint " * 100,
                                   message_seqs=[1], status="active")
        ]), "test_llm", "complete",
    )
    await s.manager.process_segment_archive(await freeze(s))
    prompt = await prepare(s)
    assert not prompt.rolled_over and prompt.catalog_context == ""
    assert len(prompt.messages) == 7
    assert (await s.sessions.metadata(s.thread))["archived_seq_to"] == "6"
    s.store.session_chunks = AsyncMock(side_effect=RuntimeError("archive temporarily unavailable"))
    again = await prepare(s)
    assert [m.content for m in again.messages] == [m.content for m in prompt.messages]


async def test_completed_job_retry_ignores_later_partial_segment_and_keeps_its_pending_reference():
    s = await system()
    policy(s)
    await turn(s, 0, "first " + "x" * 600)
    first = await s.manager.queue_completed_turn(s.thread)
    await s.manager.process_segment_archive(first)
    await turn(s, 1, "second " + "y" * 600)
    second = await s.manager.queue_completed_turn(s.thread)
    s.summarizer.summarize.return_value = (
        SummaryBase(title="Unavailable", summary="Read original source"),
        "deterministic_fallback", "summary_unavailable",
    )
    with pytest.raises(RuntimeError, match="retry_pending"):
        await s.manager.process_segment_archive(second)
    calls = s.summarizer.summarize.await_count
    await s.manager.process_segment_archive(first)
    meta = await s.sessions.metadata(s.thread)
    assert meta["archived_seq_to"] == "2" and meta["window_start_seq"] == "1"
    assert json.loads(meta["freeze_job"]) == second
    assert s.summarizer.summarize.await_count == calls
    assert (await s.store.get(second["chunk_id"])).archive_status == "summary_unavailable"
    assert len((await prepare(s)).messages) == 5


async def test_real_window_pressure_can_evict_before_soft_history_target():
    s = await system()
    policy(s, hot=100_000)
    for number in range(3):
        await turn(s, number, "source " + "x" * 1200)
        await s.manager.process_segment_archive(await s.manager.queue_completed_turn(s.thread))
    prompt = await prepare(s, "new " + "y" * 1500, context_length=5000)
    assert prompt.rolled_over
    assert prompt_fits(prompt.messages, [prompt.catalog_context], budget=prompt.budget, settings=s.settings)


async def test_pending_archive_is_not_a_budget_error_until_actual_window_is_exceeded():
    s = await system()
    policy(s, hot=1000)
    await turn(s, 1, "x" * 3000)
    await s.manager.queue_completed_turn(s.thread)
    assert len((await asyncio.wait_for(prepare(s), 1)).messages) == 3
    with pytest.raises(ModelInputBudgetExceeded, match="selected model window"):
        await asyncio.wait_for(prepare(s, context_length=2048), 1)
    assert len(await s.sessions.load_records(s.thread)) == 2


async def test_real_pressure_schedules_under_target_history_without_waiting():
    s = await system()
    policy(s, segment=15_000, hot=100_000)
    for number in range(2):
        await turn(s, number, "source " + "x" * 800)
    assert await s.manager.queue_completed_turn(s.thread) is None
    with pytest.raises(ModelInputBudgetExceeded):
        await prepare(s, "y" * 700, context_length=2400)
    meta = await s.sessions.metadata(s.thread)
    job = json.loads(meta["freeze_job"])
    assert job["message_seq_to"] == 4 and meta["archived_seq_to"] == "0"
    await s.manager.process_segment_archive(job)
    result = await prepare(s, "y" * 700, context_length=2400)
    assert result.rolled_over and result.messages[-1].content == "y" * 700


async def test_restart_retires_legacy_ready_marker_without_shortening_hot_history():
    s = await system()
    await turn(s, 1)
    job = await freeze(s)
    await s.manager.process_segment_archive(job)
    await s.raw.hset(s.sessions._meta_key(s.thread), mapping={
        "segment_state": "READY", "freeze_job": json.dumps(job),
        "pending_capsule": "obsolete pending projection",
    })
    prompt = await prepare(s)
    meta = await s.sessions.metadata(s.thread)
    assert len(prompt.messages) == 3 and not prompt.rolled_over
    assert meta["window_start_seq"] == "1"
    assert not {"segment_state", "freeze_job", "pending_capsule"} & meta.keys()


async def test_resume_preserves_committed_capsule_and_raw_hot_segments():
    from test_segment_manager import switch

    s = await system()
    for number in range(4):
        await turn(s, number)
    job = await freeze(s)
    await s.manager.process_segment_archive(job)
    await switch(s, job)
    for number in range(4, 7):
        await turn(s, number)
    await s.manager.process_segment_archive(await freeze(s))
    before = await s.sessions.metadata(s.thread)
    raw = await s.manager.working_messages(s.thread)
    await s.manager.new_session(s.conversation)
    assert await s.manager.resume_session(s.conversation, s.thread.rsplit(":", 1)[-1])
    after = await s.sessions.metadata(s.thread)
    assert after["active_capsule"] == before["active_capsule"]
    assert after["window_start_seq"] == before["window_start_seq"]
    assert await s.manager.working_messages(s.thread) == raw


async def test_disabled_worker_never_uses_synchronous_model_fallback_on_request_or_close():
    s = await system()
    policy(s, hot=1000)
    s.manager.outbox = None
    await turn(s, 1, "source " + "x" * 1500)
    await prepare(s)
    await s.manager.close_session(s.conversation)
    s.summarizer.summarize.assert_not_awaited()
    assert len(await s.sessions.load_records(s.thread)) == 2


async def test_finalizer_drains_complete_turn_segments_and_closes_only_at_sealed_watermark():
    s = await system()
    policy(s)
    for number in range(5):
        await turn(s, number, f"source-{number} " + "x" * 600)
    await s.manager.close_session(s.conversation)
    payload = json.loads((await s.raw.xrange(s.outbox.STREAM_KEY))[0][1]["payload"])
    writes = []
    save = s.passports.upsert

    async def observe(state):
        writes.append((state.message_seq_to, state.closed))
        return await save(state)

    s.passports.upsert = observe
    await s.manager.process_session_finalize(payload)
    chunks = await s.store.session_chunks("telegram", "42", s.thread.rsplit(":", 1)[-1])
    assert [(p.message_seq_from, p.message_seq_to) for p in chunks] == [
        (1, 2), (3, 4), (5, 6), (7, 8), (9, 10)]
    assert writes and all(closed == (seq == 10) for seq, closed in writes)
    assert (await s.sessions.metadata(s.thread))["finalization_status"] == "complete"


async def test_automatic_retrieval_does_not_repeat_archived_segments_still_raw():
    s = await system()
    await turn(s, 1)
    await s.manager.process_segment_archive(await freeze(s))
    s.settings.automatic_retrieval_k = 3
    s.store.search = AsyncMock(side_effect=AssertionError("hot source must not need archive search"))
    result = await prepare(s)
    assert result.retrieval_context == "" and len(result.messages) == 3
    s.store.search.assert_not_awaited()


async def test_soft_history_targets_are_independent_of_model_window():
    settings = ConversationSegmentSettings(context_length=24_576)
    assert settings.segment_target_tokens == 15_000
    assert settings.hot_history_target_tokens == 100_000
    with pytest.raises(ValueError, match="smaller"):
        ConversationSegmentSettings(segment_target_tokens=200_000)
