import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langchain_core.messages import AIMessage, HumanMessage

from nerdush.config import ConversationSegmentSettings, SessionLifecycleSettings
from nerdush.context_budget import InputBudget
from nerdush.memory.conversation_segments import SegmentSummary, build_passport
from nerdush.memory.segment_manager import ConversationSegmentManager
from nerdush.memory.session_records import SessionMessageRecord


# Set up the test scenario for records.
def _records():
    return [
        SessionMessageRecord(id="m1", seq=1, role="user", content="hello", created_at=10),
        SessionMessageRecord(id="m2", seq=2, role="assistant", content="hi", created_at=11),
    ]


# Regression case: retry after archive write does not resummarize.
def test_retry_after_archive_write_does_not_resummarize() -> None:
    records = _records()
    passport = build_passport(
        records=records,
        tenant_id="telegram",
        user_id="42",
        session_id="sess",
        thread_id="telegram:1:0:42:sess",
        chunk_no=1,
        close_reason="context_budget",
        summary=SegmentSummary(title="Greeting", summary="A greeting."),
        summary_origin="local_llm",
        archive_status="complete",
    )
    sessions = SimpleNamespace(
        acquire_lifecycle_lock=AsyncMock(return_value=True),
        release_lifecycle_lock=AsyncMock(),
        renew_lifecycle_lock=AsyncMock(return_value=True),
        current_thread=AsyncMock(return_value="telegram:1:0:42:sess"),
        metadata=AsyncMock(
            return_value={
                "conversation_id": "telegram:1:0:42",
                "session_id": "sess",
                "archived_seq_to": "0",
                "next_chunk_no": "1",
            }
        ),
        load_records=AsyncMock(return_value=records),
        commit_segment_archive=AsyncMock(return_value=True),
    )
    store = SimpleNamespace(get=AsyncMock(return_value=passport))
    summarizer = SimpleNamespace(summarize=AsyncMock())
    manager = ConversationSegmentManager(
        sessions=sessions,
        store=store,
        summarizer=summarizer,
        settings=ConversationSegmentSettings(),
        lifecycle=SessionLifecycleSettings(),
    )

    result = asyncio.run(
        manager.archive_open_segment(
            "telegram:1:0:42:sess", reason="context_budget"
        )
    )

    assert result.chunk_id == "sess:0001"
    summarizer.summarize.assert_not_awaited()
    sessions.commit_segment_archive.assert_awaited_once()


# Regression case: summarizer failure fallback can still be archived.
def test_summarizer_failure_fallback_can_still_be_archived() -> None:
    records = _records()
    sessions = SimpleNamespace(
        acquire_lifecycle_lock=AsyncMock(return_value=True),
        release_lifecycle_lock=AsyncMock(),
        renew_lifecycle_lock=AsyncMock(return_value=True),
        current_thread=AsyncMock(return_value="telegram:1:0:42:sess"),
        metadata=AsyncMock(
            return_value={
                "conversation_id": "telegram:1:0:42",
                "session_id": "sess",
                "archived_seq_to": "0",
                "next_chunk_no": "1",
            }
        ),
        load_records=AsyncMock(return_value=records),
        commit_segment_archive=AsyncMock(return_value=True),
    )
    stored = []

    # Set up the test scenario for upsert.
    async def upsert(passport, raw):
        stored.append((passport, raw))
        return passport

    store = SimpleNamespace(get=AsyncMock(return_value=None), upsert=upsert)
    summarizer = SimpleNamespace(
        summarize=AsyncMock(
            return_value=(
                SegmentSummary(
                    title="hello",
                    summary="Summary backend unavailable. Use raw transcript.",
                ),
                "deterministic_fallback",
                "summary_unavailable",
            )
        )
    )
    manager = ConversationSegmentManager(
        sessions=sessions,
        store=store,
        summarizer=summarizer,
        settings=ConversationSegmentSettings(),
        lifecycle=SessionLifecycleSettings(),
    )

    result = asyncio.run(
        manager.archive_open_segment(
            "telegram:1:0:42:sess", reason="explicit_end"
        )
    )

    assert result.archive_status == "summary_unavailable"
    assert stored[0][1] == records
    assert stored[0][0].resolution_state == "unknown"


# Regression case: background archive uses frozen range and is idempotent.
def test_background_archive_uses_frozen_range_and_is_idempotent() -> None:
    records = _records()
    thread_id = "telegram:1:0:42:sess"
    passport = build_passport(
        records=records,
        tenant_id="telegram",
        user_id="42",
        session_id="sess",
        thread_id=thread_id,
        chunk_no=1,
        close_reason="context_budget",
        summary=SegmentSummary(title="Greeting", summary="A greeting."),
        summary_origin="local_llm",
        archive_status="complete",
    )
    sessions = SimpleNamespace(
        load_records=AsyncMock(return_value=records),
        metadata=AsyncMock(
            return_value={
                "conversation_id": "telegram:1:0:42",
                "session_id": "sess",
            }
        ),
        mark_segment_archive_completed=AsyncMock(),
    )
    store = SimpleNamespace(get=AsyncMock(return_value=passport), upsert=AsyncMock())
    summarizer = SimpleNamespace(summarize=AsyncMock())
    manager = ConversationSegmentManager(
        sessions=sessions,
        store=store,
        summarizer=summarizer,
        settings=ConversationSegmentSettings(),
        lifecycle=SessionLifecycleSettings(),
    )
    payload = {
        "thread_id": thread_id,
        "message_seq_from": 1,
        "message_seq_to": 2,
        "chunk_no": 1,
        "chunk_id": "sess:0001",
        "reason": "context_budget",
    }

    asyncio.run(manager.process_segment_archive(payload))

    sessions.load_records.assert_awaited_once_with(thread_id, 0, 1)
    summarizer.summarize.assert_not_awaited()
    store.upsert.assert_not_awaited()
    sessions.mark_segment_archive_completed.assert_awaited_once_with(
        thread_id,
        chunk_id="sess:0001",
    )


# Regression case: rollover queues l3 archive without waiting for summary.
def test_rollover_queues_l3_archive_without_waiting_for_summary() -> None:
    thread_id = "telegram:1:0:42:sess"
    sessions = SimpleNamespace(
        metadata=AsyncMock(
            return_value={
                "conversation_id": "telegram:1:0:42",
                "session_id": "sess",
            }
        ),
        queue_segment_archive=AsyncMock(return_value={"chunk_id": "sess:0001"}),
    )
    store = SimpleNamespace(session_chunks=AsyncMock(return_value=[]))
    summarizer = SimpleNamespace(summarize=AsyncMock())
    outbox = SimpleNamespace()
    settings = ConversationSegmentSettings(
        automatic_retrieval_k=0,
        rollover_utilization_ratio=0.5,
        overlap_turns=1,
        chars_per_token=1.0,
    )
    manager = ConversationSegmentManager(
        sessions=sessions,
        store=store,
        summarizer=summarizer,
        settings=settings,
        lifecycle=SessionLifecycleSettings(),
        outbox=outbox,
    )
    current = [
        HumanMessage(content="x" * 80),
        AIMessage(content="y" * 80),
    ]
    budget = InputBudget(
        model_context_length=240,
        system_prompt_tokens=0,
        tool_schema_tokens=0,
        max_output_tokens=0,
        tool_result_reserve_tokens=0,
        safety_margin_tokens=0,
    )

    prepared = asyncio.run(
        manager.prepare(
            thread_id,
            "next",
            current_messages=current,
            dynamic_context="",
            budget=budget,
        )
    )

    assert prepared.rolled_over is True
    sessions.queue_segment_archive.assert_awaited_once_with(
        thread_id,
        reason="context_budget",
        outbox=outbox,
    )
    summarizer.summarize.assert_not_awaited()


@pytest.mark.parametrize("has_archive", [False, True])
def test_prepare_searches_only_when_session_archive_exists(has_archive):
    """Empty sessions avoid embedding; archived sessions keep scoped retrieval."""
    passport = build_passport(records=_records(), tenant_id="telegram", user_id="42",
        session_id="sess", thread_id="telegram:1:0:42:sess", chunk_no=1,
        close_reason="context_budget", summary=SegmentSummary(title="Greeting", summary="hello"),
        summary_origin="local_llm", archive_status="complete")
    sessions = SimpleNamespace(metadata=AsyncMock(return_value={"session_id": "sess"}))
    store = SimpleNamespace(session_chunks=AsyncMock(return_value=[passport] if has_archive else []),
        search=AsyncMock(return_value=[passport]))
    manager = ConversationSegmentManager(sessions=sessions, store=store, summarizer=SimpleNamespace(),
        settings=ConversationSegmentSettings(automatic_retrieval_k=3), lifecycle=SessionLifecycleSettings())
    budget = InputBudget(model_context_length=196608, system_prompt_tokens=0, tool_schema_tokens=0,
        max_output_tokens=0, tool_result_reserve_tokens=0, safety_margin_tokens=0)
    prepared = asyncio.run(manager.prepare("telegram:1:0:42:sess", "hello",
        current_messages=[], dynamic_context="", budget=budget))
    assert prepared.messages[-1].content == "hello"
    if has_archive:
        store.search.assert_awaited_once_with("hello", tenant_id="telegram", user_id="42",
            session_id="sess", limit=3)
        assert "Greeting" in prepared.retrieval_context
    else:
        store.search.assert_not_awaited()
        assert prepared.catalog_context == prepared.retrieval_context == ""
