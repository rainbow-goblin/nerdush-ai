"""Exercise outbox ownership and session recovery against Redis stream emulation."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from nerdush.memory.outbox import OutboxJob, PersistenceWorker
from test_segment_manager import freeze, system, turn

pytestmark = pytest.mark.asyncio


def worker(s, handlers, *, attempts=1):
    return PersistenceWorker(
        s.outbox, handlers, batch_size=8, reclaim_idle_seconds=1,
        max_attempts=attempts,
    )


async def enqueue(s, job):
    await s.outbox.ensure_group()
    async with s.raw.pipeline() as pipe:
        s.outbox.enqueue(pipe, job)
        await pipe.execute()


async def test_waiting_finalizer_survives_attempt_limit_then_finishes():
    s = await system()
    await turn(s, 1)
    frozen = await freeze(s)
    await s.manager.close_session(s.conversation)
    await s.outbox.ensure_group()
    rows = await s.outbox.claim("setup", count=8, reclaim_idle_ms=1000)
    finalizer = next(row for row in rows if row[1]["kind"] == "session_finalize")
    job_id = finalizer[1]["job_id"]
    # A second worker may own the archive while this worker sees its dependent.
    s.outbox.claim = AsyncMock(return_value=[finalizer])
    w = worker(s, {"session_finalize": s.manager.process_session_finalize})
    for _ in range(3):
        stats = await w.run_once()
        assert stats["dead"] == stats["retried"] == stats["completed"] == 0
        assert stats["deferred"] == 1
    assert await s.raw.hget(s.outbox.ATTEMPTS_KEY, job_id) is None
    assert await s.raw.xlen(s.outbox.DEAD_STREAM_KEY) == 0
    assert (await s.sessions.metadata(s.thread))["finalization_status"] == "retry_pending"
    await s.manager.process_segment_archive(frozen)
    assert (await w.run_once())["completed"] == 1
    assert await s.outbox.already_completed(job_id)
    assert (await s.sessions.metadata(s.thread))["finalization_status"] == "complete"
    assert len(await s.sessions.load_records(s.thread)) == 2


@pytest.mark.parametrize("replacement_owner", [False, True])
async def test_expired_lease_before_ack_does_not_complete_or_exhaust_job(replacement_owner):
    s = await system()
    job = OutboxJob("expired-before-ack", "derived", {})
    await enqueue(s, job)
    lease_key = s.outbox._done_key(job.job_id) + ":lease"

    async def handler(_):
        await s.raw.delete(lease_key)
        if replacement_owner:
            await s.raw.set(lease_key, "replacement-owner", ex=10)

    w = worker(s, {"derived": handler})
    stats = await w.run_once()
    assert stats["completed"] == stats["dead"] == stats["retried"] == 0
    assert stats["lease_lost"] == 1
    assert w.health()["last_error"] == "lease_lost"
    assert not await s.outbox.already_completed(job.job_id)
    assert await s.raw.xlen(s.outbox.STREAM_KEY) == 1
    assert await s.raw.xlen(s.outbox.DEAD_STREAM_KEY) == 0
    assert await s.raw.get(lease_key) == ("replacement-owner" if replacement_owner else None)
    assert await s.raw.hget(s.outbox.ATTEMPTS_KEY, job.job_id) is None


@pytest.mark.parametrize("renewal_error", [False, True])
async def test_lost_lease_rejects_even_handler_that_swallows_cancellation(caplog, renewal_error):
    s = await system()
    job = OutboxJob("lost-while-working", "derived", {})
    await enqueue(s, job)
    if renewal_error:
        s.outbox.renew_job_lease = AsyncMock(side_effect=RedisConnectionError("redis unavailable"))
    else:
        s.outbox.renew_job_lease = AsyncMock(return_value=False)
    cancelled = asyncio.Event()

    async def handler(_):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()

    stats = await asyncio.wait_for(worker(s, {"derived": handler}).run_once(), 3)
    assert cancelled.is_set()
    assert stats["completed"] == stats["dead"] == stats["retried"] == 0
    assert stats["lease_lost"] == 1
    assert not await s.outbox.already_completed(job.job_id)
    assert await s.raw.xlen(s.outbox.STREAM_KEY) == 1
    if renewal_error:
        assert "ConnectionError" in caplog.text and "redis unavailable" in caplog.text


async def test_completed_while_acquiring_lease_does_not_repeat_handler():
    s = await system()
    job = OutboxJob("concurrent-completion", "derived", {})
    await enqueue(s, job)
    acquire = s.outbox.acquire_job_lease

    async def acquire_after_other_completed(job_id, token, *, seconds):
        await s.raw.set(s.outbox._done_key(job_id), "1", ex=60)
        return await acquire(job_id, token, seconds=seconds)

    s.outbox.acquire_job_lease = acquire_after_other_completed
    handler = AsyncMock()
    assert (await worker(s, {"derived": handler}).run_once())["completed"] == 1
    handler.assert_not_awaited()


async def test_real_handler_error_still_dead_letters_at_limit():
    s = await system()
    job = OutboxJob("bad-source", "derived", {})
    await enqueue(s, job)
    stats = await worker(s, {"derived": AsyncMock(side_effect=ValueError("bad source"))}).run_once()
    assert stats["dead"] == 1 and stats["completed"] == 0
    assert not await s.outbox.already_completed(job.job_id)
    rows = await s.raw.xrange(s.outbox.DEAD_STREAM_KEY)
    assert len(rows) == 1 and rows[0][1]["error_type"] == "ValueError"
    assert json.loads(rows[0][1]["payload"]) == job.payload


async def test_stale_owner_cannot_dead_letter_replacement_workers_job():
    s = await system()
    job = OutboxJob("failed-after-takeover", "derived", {})
    await enqueue(s, job)
    lease_key = s.outbox._done_key(job.job_id) + ":lease"

    async def handler(_):
        await s.raw.set(lease_key, "replacement-owner", ex=10)
        raise ValueError("stale handler failed")

    stats = await worker(s, {"derived": handler}).run_once()
    assert stats["lease_lost"] == 1 and stats["dead"] == stats["retried"] == 0
    assert await s.raw.xlen(s.outbox.STREAM_KEY) == 1
    assert await s.raw.xlen(s.outbox.DEAD_STREAM_KEY) == 0
    assert await s.raw.hget(s.outbox.ATTEMPTS_KEY, job.job_id) is None
    assert await s.raw.get(lease_key) == "replacement-owner"


async def test_renewal_does_not_keep_running_job_whose_stream_entry_disappeared():
    s = await system()
    job = OutboxJob("missing-delivery", "derived", {})
    await enqueue(s, job)
    row = (await s.outbox.claim("owner", count=1, reclaim_idle_ms=1000))[0]
    assert await s.outbox.acquire_job_lease(job.job_id, "owner-token", seconds=1)
    await s.raw.xdel(s.outbox.STREAM_KEY, row[0])
    assert not await s.outbox.renew_job_lease(
        job.job_id, "owner-token", seconds=1, stream_id=row[0], consumer="owner",
    )
