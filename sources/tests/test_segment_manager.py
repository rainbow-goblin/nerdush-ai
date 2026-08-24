import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.config import ConversationSegmentSettings, SessionLifecycleSettings
from nerdush.memory.session_records import SessionMessageRecord
from nerdush.memory.conversation_segments import SegmentSummary, build_passport
from nerdush.memory.segment_manager import ConversationSegmentManager


def _records():
    return [
        SessionMessageRecord(id="m1", seq=1, role="user", content="hello", created_at=10),
        SessionMessageRecord(id="m2", seq=2, role="assistant", content="hi", created_at=11),
    ]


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
