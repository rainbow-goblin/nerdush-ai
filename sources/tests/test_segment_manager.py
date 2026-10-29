"""Real v2 transactions, lifecycle, reducer and history contracts (Redis Lua)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fakeredis.aioredis import FakeRedis

from nerdush.agent.runtime_context import AgentRuntimeContext
from nerdush.agent.segment_tools import build_conversation_segment_tools
from nerdush.config import ConversationSegmentSettings, SessionLifecycleSettings
from nerdush.memory.conversation_segments import (
    ConversationEventDraft,
    ConversationSegmentStore,
    SegmentConflictError,
    SegmentSummary,
    SessionPassportStore,
    SummaryBase,
    build_passport,
    reduce_passports,
)
from nerdush.memory.outbox import PersistenceOutbox, PersistenceWorker, OutboxJob
from nerdush.memory.segment_manager import (
    ConversationSegmentManager,
    SessionLifecycleRace,
)
from nerdush.memory.session_records import SessionMessageRecord
from nerdush.memory.sessions import SessionRepository

pytestmark = pytest.mark.asyncio


async def system():
    raw, vectors = FakeRedis(decode_responses=True), FakeRedis()
    settings = ConversationSegmentSettings(automatic_retrieval_k=0)
    lifecycle = SessionLifecycleSettings(retention_cleanup_enabled=False)
    sessions = SessionRepository(raw, ttl_seconds=3600, lifecycle=lifecycle)
    embeddings = SimpleNamespace(
        descriptor=lambda **_: SimpleNamespace(
            index_suffix="test-embedding", identity="test", dimensions=2
        )
    )
    store = ConversationSegmentStore(
        vectors, embeddings, settings, canonical_redis=raw, sessions=sessions
    )
    passports = SessionPassportStore(vectors, embeddings, settings, canonical_redis=raw)
    outbox = PersistenceOutbox(raw, done_ttl_seconds=3600)
    summarizer = SimpleNamespace(
        summarize=AsyncMock(
            return_value=(
                SegmentSummary(
                    title="Conversation", summary="Referenced conversation."
                ),
                "test_llm",
                "complete",
            )
        )
    )
    manager = ConversationSegmentManager(
        sessions=sessions,
        store=store,
        summarizer=summarizer,
        settings=settings,
        lifecycle=lifecycle,
        session_passport_store=passports,
        outbox=outbox,
    )
    conversation = "telegram:1:0:42"
    thread = await sessions.new_thread(conversation)
    return SimpleNamespace(
        raw=raw,
        vectors=vectors,
        settings=settings,
        sessions=sessions,
        store=store,
        passports=passports,
        outbox=outbox,
        manager=manager,
        summarizer=summarizer,
        thread=thread,
        conversation=conversation,
    )


async def turn(s, number, user=None):
    await s.sessions.persist_turn(
        s.thread,
        user or f"question {number}",
        f"answer {number}",
        context_state={},
        request_id=f"request-{number}",
    )


async def freeze(s):
    return await s.sessions.freeze_segment(
        s.thread, reason="context_budget", outbox=s.outbox
    )


async def switch(s, job, *, overlap_turns=1):
    """Install the exact prepared prefix through the repository's atomic CAS."""
    meta = await s.sessions.metadata(s.thread)
    chunks = await s.store.session_chunks("telegram", "42", s.thread.rsplit(":", 1)[-1])
    prefix = [chunk for chunk in chunks if chunk.message_seq_to <= job["message_seq_to"]]
    state = reduce_passports(prefix)
    state.revision = int(meta.get("active_capsule_revision", 0)) + 1
    return await s.sessions.switch_segment(
        s.thread, message_seq_to=state.message_seq_to, chunk_no=prefix[-1].chunk_no,
        capsule=state.continuity_capsule(8192, 3), revision=state.revision,
        epoch=meta["epoch"], expected_window_start_seq=int(meta["window_start_seq"]),
        overlap_turns=overlap_turns,
    )


async def test_prepared_prefix_switch_preserves_entire_tail_and_fixed_capsule():
    s = await system()
    for number in range(4):
        await turn(s, number)
    job = await freeze(s)
    meta = await s.sessions.metadata(s.thread)
    assert meta["archived_seq_to"] == "0" and meta["window_start_seq"] == "1"
    assert meta["archive_status"] == "queued" and "segment_state" not in meta
    assert await freeze(s) == job
    assert await s.raw.xlen(s.outbox.STREAM_KEY) == 1
    for number in range(4, 9):
        await turn(s, number)
    await s.manager.process_segment_archive(job)
    assert "freeze_job" not in await s.sessions.metadata(s.thread)
    assert len(await s.manager.working_messages(s.thread)) == 18
    assert await switch(s, job)
    assert [m.content for m in await s.manager.working_messages(s.thread)] == [
        text for n in range(3, 9) for text in (f"question {n}", f"answer {n}")
    ]
    switched = await s.sessions.metadata(s.thread)
    assert switched["last_freeze_seq"] == "8" and switched["last_switch_seq"] == "18"
    await turn(s, 9)
    assert (await s.sessions.metadata(s.thread))["active_capsule"] == switched[
        "active_capsule"
    ]
    assert len(await s.manager.working_messages(s.thread)) == 14
    await s.manager.process_segment_archive(job)
    assert "freeze_job" not in await s.sessions.metadata(s.thread)
    assert s.summarizer.summarize.await_count == 1


async def test_extraction_failure_archives_source_preserves_hot_window_and_repairs_same_range():
    s = await system()
    await turn(s, 1)
    s.summarizer.summarize.return_value = (
        SegmentSummary(title="Unavailable", summary="Use source"),
        "deterministic_fallback", "summary_unavailable")
    job = await freeze(s)
    await s.manager.process_segment_archive(job)
    failed = await s.sessions.metadata(s.thread)
    assert failed["archive_status"] == "committed" and failed["archived_seq_to"] == "2"
    assert failed["passport_status"] == "partial" and "freeze_job" not in failed
    assert "passport_ready_at" not in failed
    assert len(await s.manager.working_messages(s.thread)) == 2
    assert (await s.store.get(job["chunk_id"])).archive_status == "summary_unavailable"
    repairs = [fields for _, fields in await s.raw.xrange(s.outbox.STREAM_KEY) if fields["kind"] == "segment_extract"]
    assert len(repairs) == 1 and json.loads(repairs[0]["payload"]) == job
    # A later segment can be archived while this passport remains incomplete.
    await turn(s, 2)
    next_job = await freeze(s)
    assert next_job["message_seq_from"] == 3
    s.summarizer.summarize.return_value = (
        SegmentSummary(title="Available", summary="hello"), "test_llm", "complete")
    await s.manager.process_segment_archive(next_job)
    assert (await s.sessions.metadata(s.thread))["archived_seq_to"] == "4"
    assert (await s.passports.get(job["chunk_id"].rsplit(":", 1)[0])).archive_status == "partial"
    # Partial source prefixes are retained raw rather than silently summarized away.
    assert len(await s.manager.working_messages(s.thread)) == 4
    await s.manager.process_segment_extract(job)
    meta = await s.sessions.metadata(s.thread)
    assert meta["archived_seq_to"] == "4" and meta["passport_status"] == "complete"
    assert (await s.store.get(job["chunk_id"])).revision == 2
    assert len(await s.sessions.load_records(s.thread, 0, -1)) == 4


async def test_old_epoch_and_v1_jobs_cannot_publish_or_move_cursor():
    s = await system()
    await turn(s, 1)
    job = await freeze(s)
    await s.manager.process_segment_archive({**job, "epoch": "obsolete"})
    await s.manager.process_segment_archive({**job, "schema_version": "v1"})
    assert await s.store.get(job["chunk_id"]) is None
    assert (await s.sessions.metadata(s.thread))["archived_seq_to"] == "0"
    s.summarizer.summarize.assert_not_awaited()


async def test_request_retry_is_atomic_and_lease_is_fenced():
    s = await system()
    await asyncio.gather(*(turn(s, 1) for _ in range(3)))
    records = await s.sessions.load_records(s.thread)
    assert len(records) == 2
    assert tuple(r.id for r in records) == s.sessions.message_ids(s.thread, "request-1")
    assert (
        await s.sessions.completed_turn(s.thread, "request-1", "question 1")
        == "answer 1"
    )
    with pytest.raises(ValueError, match="other_input"):
        await turn(s, 1, "different")
    with pytest.raises(RuntimeError, match="lease_lost"):
        await s.sessions.persist_turn(
            s.thread,
            "another",
            "answer",
            context_state={},
            request_id="lost",
            lock_token="expired-token",
        )
    assert len(await s.sessions.load_records(s.thread)) == 2


async def test_huge_unicode_pages_reconstruct_exact_source_and_reject_cursor_scope():
    s = await system()
    source = 'Ошибка 😺 שלום \\"/dev/da7"\n' * 9000
    await turn(s, 1, source)
    cursor, pieces = None, []
    while True:
        page = await s.sessions.read_message_page(
            s.thread,
            from_seq=1,
            to_seq=1,
            cursor=cursor,
            max_tokens=512,
            chars_per_token=3,
            source_hash="frozen-hash",
        )
        assert len(json.dumps(page, ensure_ascii=False)) <= 1536
        pieces.extend(row["content"] for row in page["messages"])
        if page["complete"]:
            break
        assert page["next_cursor"] and page["next_cursor"] != cursor
        cursor = page["next_cursor"]
    assert "".join(pieces) == source
    with pytest.raises(ValueError, match="scope"):
        await s.sessions.read_message_page(
            "telegram:other:0:42:session",
            from_seq=1,
            to_seq=1,
            cursor=cursor,
            max_tokens=512,
            source_hash="frozen-hash",
        )
    with pytest.raises(ValueError):
        await s.sessions.read_message_page(
            s.thread, from_seq=1, to_seq=1, cursor="invalid!", max_tokens=512
        )


async def test_canonical_archive_survives_embedding_failure_and_route_change():
    s = await system()
    await turn(s, 1, "Use /dev/da7 on 192.0.2.7")
    job = await freeze(s)
    await s.manager.process_segment_archive(job)
    p = await s.store.get(job["chunk_id"])
    assert not await s.store._project(p)
    s.store.embeddings.descriptor = lambda **_: SimpleNamespace(
        index_suffix="new-embedding", identity="new", dimensions=4
    )
    assert (await s.store.get(job["chunk_id"])).content_hash == p.content_hash
    results = await s.store.search(
        "/dev/da7",
        tenant_id="telegram",
        user_id="42",
        session_id=p.session_id,
        conversation_id=s.conversation,
    )
    assert results[0].chunk_id == p.chunk_id
    assert "transcript_json" not in await s.raw.hgetall(s.store._key(p.chunk_id))
    changed = await s.sessions.load_records(s.thread)
    changed[0].content = "changed source"
    with pytest.raises(SegmentConflictError):
        await s.store.upsert(p, changed)


def passport(number, seq, draft, previous=None):
    record = SessionMessageRecord(
        id=f"m{seq}", seq=seq, role="user", content=draft.text, created_at=seq
    )
    return build_passport(
        records=[record],
        tenant_id="telegram",
        user_id="42",
        session_id="sess",
        thread_id="telegram:1:0:42:sess",
        chunk_no=number,
        close_reason="context_budget",
        summary=SummaryBase(title="State", summary="State", events=[draft]),
        summary_origin="test",
        archive_status="complete",
        previous=previous,
    )


async def test_reducer_conflicts_corrections_provenance_and_revision():
    a = passport(
        1,
        1,
        ConversationEventDraft(
            kind="constraint",
            text="Use Python",
            subject="language",
            status="active",
            message_seqs=[1],
        ),
    )
    state = reduce_passports([a])
    b = passport(
        2,
        2,
        ConversationEventDraft(
            kind="constraint",
            text="Use Rust",
            subject="language",
            status="active",
            message_seqs=[2],
        ),
        state,
    )
    conflicted = reduce_passports([a, b], state)
    assert len(conflicted.conflicts) == 1
    assert {e.status for e in conflicted.events} == {"conflicting"}
    c = passport(
        3,
        3,
        ConversationEventDraft(
            kind="constraint",
            text="Use Go instead",
            subject="language",
            status="active",
            message_seqs=[3],
            supersedes=[e.event_id for e in conflicted.events],
        ),
        conflicted,
    )
    corrected = reduce_passports([a, b, c], conflicted)
    assert [e.status for e in corrected.events] == [
        "superseded",
        "superseded",
        "active",
    ]
    assert corrected.conflicts == [] and corrected.revision == 3
    assert reduce_passports([a, b, c], corrected).revision == 3
    assert reduce_passports([a, b, c]).events == corrected.events
    assert corrected.events[-1].message_refs[0].message_id == "m3"
    with pytest.raises(ValueError, match="gap"):
        reduce_passports([a, c])


async def test_unknown_refs_and_assistant_proposals_are_not_confirmed():
    row = SessionMessageRecord(
        id="assistant", seq=1, role="assistant", content="I deployed it", created_at=1
    )
    p = build_passport(
        records=[row],
        tenant_id="t",
        user_id="u",
        session_id="s",
        thread_id="t:1:u:s",
        chunk_no=1,
        close_reason="context_budget",
        summary=SummaryBase(
            title="t",
            summary="s",
            events=[
                ConversationEventDraft(
                    kind="action", text="Deployed", status="completed", message_seqs=[1]
                ),
                ConversationEventDraft(
                    kind="decision",
                    text="Use Rust",
                    status="active",
                    message_seqs=[999],
                ),
            ],
        ),
        summary_origin="test",
        archive_status="complete",
    )
    assert p.events[0].status == "proposed" and p.archive_status == "partial"
    assert p.extraction_errors == ["unknown_event_message_reference"]


async def test_close_is_nonblocking_resume_validates_and_old_finalizer_cannot_close():
    s = await system()
    await turn(s, 1)
    assert not await s.manager.resume_session(s.conversation, "unknown")
    assert await s.sessions.current_thread(s.conversation) == s.thread
    assert await s.manager.close_session(s.conversation) == s.thread
    s.summarizer.summarize.assert_not_awaited()
    assert await s.sessions.current_thread(s.conversation) is None
    jobs = await s.raw.xrange(s.outbox.STREAM_KEY)
    payload = json.loads(jobs[0][1]["payload"])
    await s.manager.process_session_finalize(payload)
    session_id = s.thread.rsplit(":", 1)[-1]
    assert (await s.passports.get(session_id)).closed
    assert await s.manager.resume_session(s.conversation, session_id)
    await turn(s, 2)
    await s.manager.process_session_finalize(payload)
    assert not (await s.passports.get(session_id)).closed
    assert (await s.sessions.metadata(s.thread))["state"] == "active"


async def test_history_tools_enforce_chat_scope_before_read_and_return_exact_messages():
    s = await system()
    await turn(s, 1, "Exact command: zpool status -v")
    job = await freeze(s)
    await s.manager.process_segment_archive(job)
    tools = build_conversation_segment_tools(
        s.store, s.sessions, s.passports, s.settings
    )
    context = AgentRuntimeContext(
        "telegram", "42", s.thread.rsplit(":", 1)[-1], s.thread
    )
    read = tools[1].coroutine
    response = json.loads(
        await read(chunk_id=job["chunk_id"], runtime=SimpleNamespace(context=context))
    )
    assert response["messages"][0]["content"] == "Exact command: zpool status -v"
    denied = await read(
        chunk_id=job["chunk_id"],
        runtime=SimpleNamespace(
            context=AgentRuntimeContext(
                "telegram",
                "42",
                context.session_id,
                "telegram:2:0:42:" + context.session_id,
            )
        ),
    )
    assert "not found" in denied


async def test_worker_renews_long_handler_and_rejects_duplicate_delivery():
    s = await system()
    await s.outbox.ensure_group()
    async with s.raw.pipeline() as pipe:
        s.outbox.enqueue(pipe, OutboxJob("long-job", "slow", {}))
        s.outbox.enqueue(pipe, OutboxJob("long-job", "slow", {}))
        await pipe.execute()
    entered, release, calls = asyncio.Event(), asyncio.Event(), []

    async def handler(_):
        calls.append(True)
        entered.set()
        await release.wait()

    first = PersistenceWorker(
        s.outbox,
        {"slow": handler},
        batch_size=1,
        reclaim_idle_seconds=1,
        max_attempts=3,
    )
    other = PersistenceWorker(
        s.outbox,
        {"slow": handler},
        batch_size=1,
        reclaim_idle_seconds=1,
        max_attempts=3,
    )
    task = asyncio.create_task(first.run_once())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await asyncio.sleep(1.1)
        stats = await asyncio.wait_for(other.run_once(), 2)
        assert stats["completed"] == 0 and len(calls) == 1
    finally:
        release.set()
        completed = await asyncio.wait_for(task, 3)
    assert completed["completed"] == 1


async def test_lost_session_lease_cancels_writer():
    s = await system()
    s.manager.lifecycle = SimpleNamespace(session_lock_seconds=0.3)
    s.sessions.acquire_lifecycle_lock = AsyncMock(return_value=True)
    s.sessions.renew_lifecycle_lock = AsyncMock(return_value=False)
    s.sessions.release_lifecycle_lock = AsyncMock()
    with pytest.raises(SessionLifecycleRace, match="lease_lost"):
        async with s.manager.session_operation(s.thread):
            await asyncio.sleep(1)


async def test_failed_job_lease_cancels_handler_without_ack():
    s = await system()
    await s.outbox.ensure_group()
    async with s.raw.pipeline() as pipe:
        s.outbox.enqueue(pipe, OutboxJob("lost-job", "slow", {}))
        await pipe.execute()
    s.outbox.renew_job_lease = AsyncMock(return_value=False)
    cancelled = asyncio.Event()

    async def handler(_):
        try:
            await asyncio.sleep(2)
        finally:
            cancelled.set()

    worker = PersistenceWorker(
        s.outbox,
        {"slow": handler},
        batch_size=1,
        reclaim_idle_seconds=1,
        max_attempts=3,
    )
    stats = await worker.run_once()
    assert stats["lease_lost"] == 1 and stats["retried"] == stats["completed"] == 0
    assert cancelled.is_set() and not await s.outbox.already_completed("lost-job")


async def test_scoped_reset_excludes_other_conversations_and_infrastructure():
    from scripts.reset_conversation_memory import collect_reset_keys

    s = await system()
    await turn(s, 1)
    await s.manager.process_segment_archive(await freeze(s))
    other = await s.sessions.new_thread("telegram:2:0:42")
    await s.raw.set("nerdush:semantic-cache:unrelated", "keep")
    await s.vectors.set("nerdush:topology:unrelated", "keep")
    memory = FakeRedis(decode_responses=True)
    clients = SimpleNamespace(sessions=s.raw, vectors=s.vectors, memory=memory)
    threads, plan = await collect_reset_keys(
        clients,
        SimpleNamespace(agent=SimpleNamespace(conversation_segments=s.settings)),
        s.conversation,
    )
    assert threads == [s.thread]
    for name, keys in plan.items():
        if keys:
            await getattr(clients, name).delete(*keys)
    assert await s.raw.get("nerdush:semantic-cache:unrelated") == "keep"
    assert await s.vectors.get("nerdush:topology:unrelated") == b"keep"
    assert await s.sessions.current_thread("telegram:2:0:42") == other
    assert not await s.raw.exists(s.sessions._key(s.thread))


async def test_automatic_retrieval_includes_bounded_raw_page_for_precise_question():
    from nerdush.memory.segment_manager import session_identity

    s = await system()
    source = "large conversation data " * 3000
    await turn(s, 1, source)
    await s.manager.process_segment_archive(await freeze(s))
    s.settings.automatic_retrieval_k = 3
    payload = await s.manager._automatic_retrieval(
        user_text="What did we say earlier?",
        identity=session_identity(s.thread, await s.sessions.metadata(s.thread)),
    )
    response = json.loads(payload)
    assert response["source_excerpts"]
    assert (
        response["source_excerpts"][0]["messages"][0]["content"]
        == source[: response["source_excerpts"][0]["messages"][0]["end_char"]]
    )
    assert response["source_excerpts"][0]["next_cursor"]
    assert (
        len(payload)
        <= s.settings.continuity.max_raw_excerpt_tokens * s.settings.chars_per_token
    )


async def test_large_merged_passport_still_returns_search_navigation():
    s = await system()
    await turn(s, 1)
    s.summarizer.summarize.return_value = (
        SummaryBase(title="Large archive", summary="derived " * 9000),
        "test_llm",
        "complete",
    )
    job = await freeze(s)
    await s.manager.process_segment_archive(job)
    context = AgentRuntimeContext(
        "telegram", "42", s.thread.rsplit(":", 1)[-1], s.thread
    )
    tools = build_conversation_segment_tools(
        s.store, s.sessions, s.passports, s.settings
    )
    response = json.loads(
        await tools[0].coroutine(
            query="archive", runtime=SimpleNamespace(context=context)
        )
    )
    assert response["results"][0]["chunk_id"] == job["chunk_id"]
    assert response["results"][0]["preview_omitted"]


async def test_parallel_history_pages_share_existing_turn_result_budget():
    from nerdush.tool_runtime import current_tool_state, tool_request_scope

    s = await system()
    await turn(s, 1, "large source " * 3000)
    await turn(s, 2, "second source " * 3000)
    job = await freeze(s)
    await s.manager.process_segment_archive(job)
    context = AgentRuntimeContext(
        "telegram", "42", s.thread.rsplit(":", 1)[-1], s.thread
    )
    read = build_conversation_segment_tools(
        s.store, s.sessions, s.passports, s.settings
    )[1].coroutine
    with tool_request_scope("parallel-history-pages"):
        state = current_tool_state()
        state.model_input_available_tokens = 4096
        payloads = await asyncio.gather(
            *[
                read(
                    chunk_id=job["chunk_id"],
                    from_seq=seq,
                    to_seq=seq,
                    runtime=SimpleNamespace(context=context),
                )
                for seq in (1, 3)
            ]
        )
        assert state.model_input_available_tokens >= 0
    responses = [json.loads(payload) for payload in payloads]
    assert sum("messages" in r for r in responses) == 1
    assert (
        sum(r.get("error") == "history_result_budget_unavailable" for r in responses)
        == 1
    )
    assert sum(len(p) for p in payloads) <= 4096 * s.settings.chars_per_token
