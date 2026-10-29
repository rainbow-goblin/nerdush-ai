import asyncio
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

from nerdush.memory.outbox import OutboxJob, PersistenceWorker


# Regression case: worker completes claimed job once.
def test_worker_completes_claimed_job_once() -> None:
    fields = {
        "job_id": "job-1",
        "kind": "derived",
        "payload": '{"value":7}',
    }
    outbox = SimpleNamespace(
        claim=AsyncMock(return_value=[("1-0", fields)]),
        decode=lambda stream_id, row: OutboxJob(
            job_id=row["job_id"], kind=row["kind"], payload={"value": 7}
        ),
        acquire_job_lease=AsyncMock(return_value=True),
        renew_job_lease=AsyncMock(return_value=True),
        release_job_lease=AsyncMock(),
        already_completed=AsyncMock(return_value=False),
        complete=AsyncMock(return_value=True),
        fail=AsyncMock(),
    )
    handler = AsyncMock()
    worker = PersistenceWorker(
        outbox,
        {"derived": handler},
        batch_size=4,
        reclaim_idle_seconds=30,
        max_attempts=3,
    )

    stats = asyncio.run(worker.run_once())

    assert stats == {"claimed": 1, "completed": 1, "retried": 0, "dead": 0,
                     "deferred": 0, "lease_lost": 0}
    handler.assert_awaited_once_with({"value": 7})
    outbox.complete.assert_awaited_once_with("1-0", "job-1", token=ANY)
    outbox.fail.assert_not_awaited()


# Regression case: worker leaves transient failure for reclaim.
def test_worker_leaves_transient_failure_for_reclaim() -> None:
    job = OutboxJob(job_id="job-retry", kind="derived", payload={})
    outbox = SimpleNamespace(
        claim=AsyncMock(return_value=[("2-0", {})]),
        decode=lambda _stream_id, _row: job,
        acquire_job_lease=AsyncMock(return_value=True),
        renew_job_lease=AsyncMock(return_value=True),
        release_job_lease=AsyncMock(),
        already_completed=AsyncMock(return_value=False),
        complete=AsyncMock(),
        fail=AsyncMock(return_value=1),
    )
    worker = PersistenceWorker(
        outbox,
        {"derived": AsyncMock(side_effect=RuntimeError("temporary"))},
        batch_size=4,
        reclaim_idle_seconds=30,
        max_attempts=3,
    )

    stats = asyncio.run(worker.run_once())

    assert stats == {"claimed": 1, "completed": 0, "retried": 1, "dead": 0,
                     "deferred": 0, "lease_lost": 0}
    outbox.complete.assert_not_awaited()
    outbox.fail.assert_awaited_once_with(
        "2-0",
        job,
        error_type="RuntimeError",
        max_attempts=3,
        token=ANY,
    )


# Regression case: worker acknowledges duplicate without repeating handler.
def test_worker_acknowledges_duplicate_without_repeating_handler() -> None:
    job = OutboxJob(job_id="job-done", kind="derived", payload={})
    outbox = SimpleNamespace(
        claim=AsyncMock(return_value=[("3-0", {})]),
        decode=lambda _stream_id, _row: job,
        acquire_job_lease=AsyncMock(return_value=True),
        renew_job_lease=AsyncMock(return_value=True),
        release_job_lease=AsyncMock(),
        already_completed=AsyncMock(return_value=True),
        complete=AsyncMock(),
        fail=AsyncMock(),
    )
    handler = AsyncMock()
    worker = PersistenceWorker(
        outbox,
        {"derived": handler},
        batch_size=4,
        reclaim_idle_seconds=30,
        max_attempts=3,
    )

    stats = asyncio.run(worker.run_once())

    assert stats["completed"] == 1
    handler.assert_not_awaited()
    outbox.complete.assert_awaited_once_with("3-0", "job-done")
