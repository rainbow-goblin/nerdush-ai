from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import logging
import os
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import ResponseError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OutboxJob:
    job_id: str
    kind: str
    payload: dict[str, object]


class PersistenceJobDeferred(RuntimeError):
    """A durable dependency is pending; this is not a failed job attempt."""


class PersistenceLeaseLost(RuntimeError):
    """Ownership is no longer proven; retain the job for another owner."""


class PersistenceOutbox:
    async def acquire_job_lease(self, job_id: str, token: str, *, seconds: int) -> bool:
        """Serialize duplicate deliveries, not merely already-completed jobs."""
        return bool(
            await self.redis.set(
                self._done_key(job_id) + ":lease", token, nx=True, ex=seconds
            )
        )

    async def renew_job_lease(
        self, job_id: str, token: str, *, seconds: int, stream_id: str, consumer: str
    ) -> bool:
        key = self._done_key(job_id) + ":lease"
        script = """
        if redis.call('get', KEYS[1]) ~= ARGV[1] then return 0 end
        local claimed = redis.call('xclaim', KEYS[2], ARGV[3], ARGV[4], 0, ARGV[5], 'JUSTID')
        if #claimed == 0 then return 0 end
        redis.call('expire', KEYS[1], ARGV[2])
        return 1
        """
        return bool(
            await self.redis.eval(
                script,
                2,
                key,
                self.STREAM_KEY,
                token,
                seconds,
                self.GROUP,
                consumer,
                stream_id,
            )
        )

    async def release_job_lease(self, job_id: str, token: str) -> None:
        script = """
        if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end
        return 0
        """
        await self.redis.eval(script, 1, self._done_key(job_id) + ":lease", token)

    """Durable Redis Stream for derived memory work.

    The canonical transcript and an outbox entry can be committed in the same
    Redis transaction.  Payloads contain references and bounded derived data,
    never raw evidence or provider messages.
    """

    STREAM_KEY = "nerdush:persistence:outbox"
    DEAD_STREAM_KEY = "nerdush:persistence:outbox:dead"
    ATTEMPTS_KEY = "nerdush:persistence:outbox:attempts"
    GROUP = "nerdush-persistence-v1"

    # Initialize PersistenceOutbox from the supplied settings and collaborators.
    def __init__(self, redis: Redis, *, done_ttl_seconds: int) -> None:
        self.redis = redis
        self.done_ttl_seconds = done_ttl_seconds
        self._claim_cursor = "0-0"

    # Build the done key from job_id.
    @staticmethod
    def _done_key(job_id: str) -> str:
        return f"nerdush:persistence:outbox:done:{job_id}"

    # Produce fields for conversation persistence.
    @staticmethod
    def fields(job: OutboxJob) -> dict[str, str]:
        return {
            "job_id": job.job_id,
            "kind": job.kind,
            "payload": json.dumps(
                job.payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            "created_at": str(time.time()),
        }

    # Produce enqueue for conversation persistence.
    def enqueue(self, pipeline, job: OutboxJob) -> None:
        pipeline.xadd(self.STREAM_KEY, self.fields(job))

    # Ensure group.
    async def ensure_group(self) -> None:
        try:
            await self.redis.xgroup_create(
                self.STREAM_KEY,
                self.GROUP,
                id="0-0",
                mkstream=True,
            )
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    # Check already completed for conversation persistence.
    async def already_completed(self, job_id: str) -> bool:
        return bool(await self.redis.exists(self._done_key(job_id)))

    # Produce complete for conversation persistence.
    async def complete(
        self, stream_id: str, job_id: str, *, token: str | None = None
    ) -> bool:
        if token is not None:
            # Checking ownership and acknowledging must be one Redis operation.
            # A handler may finish after expiration, cancellation or takeover.
            script = """
            if redis.call('get', KEYS[4]) ~= ARGV[1] then return 0 end
            redis.call('xack', KEYS[2], ARGV[3], ARGV[4])
            redis.call('set', KEYS[1], '1', 'EX', ARGV[2])
            redis.call('xdel', KEYS[2], ARGV[4])
            redis.call('hdel', KEYS[3], ARGV[5])
            return 1
            """
            return bool(await self.redis.eval(
                script, 4, self._done_key(job_id), self.STREAM_KEY,
                self.ATTEMPTS_KEY, self._done_key(job_id) + ":lease",
                token, self.done_ttl_seconds, self.GROUP, stream_id, job_id,
            ))
        async with self.redis.pipeline(transaction=True) as pipeline:
            pipeline.set(self._done_key(job_id), "1", ex=self.done_ttl_seconds)
            pipeline.xack(self.STREAM_KEY, self.GROUP, stream_id)
            pipeline.xdel(self.STREAM_KEY, stream_id)
            pipeline.hdel(self.ATTEMPTS_KEY, job_id)
            await pipeline.execute()
        return True

    # Produce fail for conversation persistence.
    async def fail(
        self,
        stream_id: str,
        job: OutboxJob,
        *,
        error_type: str,
        max_attempts: int,
        token: str | None = None,
    ) -> int | None:
        if token is not None:
            # An old owner must not spend attempts or dead-letter work already
            # taken over by another worker, even when its handler raises.
            fields = self.fields(job)
            script = """
            if redis.call('get', KEYS[1]) ~= ARGV[1] then return -1 end
            local attempts = redis.call('hincrby', KEYS[2], ARGV[2], 1)
            if attempts < tonumber(ARGV[3]) then return attempts end
            redis.call('xadd', KEYS[4], '*',
                'job_id', ARGV[2], 'kind', ARGV[8], 'payload', ARGV[9],
                'created_at', ARGV[10], 'attempts', tostring(attempts),
                'error_type', ARGV[7], 'failed_at', ARGV[6])
            redis.call('xack', KEYS[3], ARGV[4], ARGV[5])
            redis.call('xdel', KEYS[3], ARGV[5])
            redis.call('hdel', KEYS[2], ARGV[2])
            return attempts
            """
            attempts = int(await self.redis.eval(
                script, 4, self._done_key(job.job_id) + ":lease", self.ATTEMPTS_KEY,
                self.STREAM_KEY, self.DEAD_STREAM_KEY, token, job.job_id,
                max_attempts, self.GROUP, stream_id, str(time.time()), error_type,
                job.kind, fields["payload"], fields["created_at"],
            ))
            return attempts if attempts >= 0 else None
        attempts = int(await self.redis.hincrby(self.ATTEMPTS_KEY, job.job_id, 1))
        if attempts < max_attempts:
            return attempts
        dead_fields = self.fields(job)
        dead_fields.update(
            {
                "attempts": str(attempts),
                "error_type": error_type,
                "failed_at": str(time.time()),
            }
        )
        async with self.redis.pipeline(transaction=True) as pipeline:
            pipeline.xadd(self.DEAD_STREAM_KEY, dead_fields)
            pipeline.xack(self.STREAM_KEY, self.GROUP, stream_id)
            pipeline.xdel(self.STREAM_KEY, stream_id)
            pipeline.hdel(self.ATTEMPTS_KEY, job.job_id)
            await pipeline.execute()
        return attempts

    async def dead_jobs(self, *, min_id="-", max_id="+"):
        """Read exhausted work in bounded pages without changing unrelated jobs."""
        cursor = min_id
        while True:
            rows = await self.redis.xrange(self.DEAD_STREAM_KEY, min=cursor, max=max_id, count=128)
            if not rows:
                return
            for stream_id, fields in rows:
                try:
                    yield stream_id, self.decode(stream_id, fields)
                except (KeyError, ValueError, TypeError):
                    logger.warning("PERSISTENCE_INVALID_DEAD_JOB stream_id=%s", stream_id)
            last = rows[-1][0]
            cursor = "(" + (last.decode() if isinstance(last, bytes) else last)

    async def recover_dead(self, job: OutboxJob, *, stream_id: str | None = None) -> bool:
        """Atomically move exact exhausted work back, preserving its identity/range."""
        async for candidate_id, candidate in self.dead_jobs(min_id=stream_id or "-", max_id=stream_id or "+"):
            if candidate == job and (stream_id is None or stream_id == candidate_id):
                script = """
                if redis.call('exists', KEYS[3]) == 1 then return 0 end
                local rows = redis.call('xrange', KEYS[1], ARGV[1], ARGV[1])
                if #rows == 0 then return 0 end
                local unpack = unpack or table.unpack
                redis.call('xadd', KEYS[2], '*', unpack(rows[1][2]))
                redis.call('xdel', KEYS[1], ARGV[1])
                return 1
                """
                recovered = bool(await self.redis.eval(script, 3, self.DEAD_STREAM_KEY,
                    self.STREAM_KEY, self._done_key(job.job_id), candidate_id))
                if recovered:
                    logger.warning("PERSISTENCE_DEAD_JOB_RECOVERED job_id=%s kind=%s", job.job_id, job.kind)
                return recovered
        return False

    # Produce claim for conversation persistence.
    async def claim(
        self,
        consumer: str,
        *,
        count: int,
        reclaim_idle_ms: int,
    ) -> list[tuple[str, dict[str, str]]]:
        reclaimed = await self.redis.xautoclaim(
            self.STREAM_KEY,
            self.GROUP,
            consumer,
            min_idle_time=reclaim_idle_ms,
            start_id=self._claim_cursor,
            count=count,
        )
        messages = list(reclaimed[1]) if len(reclaimed) > 1 else []
        self._claim_cursor = reclaimed[0]
        if messages:
            return messages
        streams = await self.redis.xreadgroup(
            self.GROUP,
            consumer,
            {self.STREAM_KEY: ">"},
            count=count,
        )
        if not streams:
            return []
        return list(streams[0][1])

    # Decode the requested value.
    @staticmethod
    def decode(stream_id: str, fields: dict[str, str]) -> OutboxJob:
        payload = json.loads(fields.get("payload", "{}"))
        if not isinstance(payload, dict):
            raise TypeError("outbox payload must be an object")
        job_id = str(fields.get("job_id", "")).strip()
        kind = str(fields.get("kind", "")).strip()
        if not job_id or not kind:
            raise ValueError(f"invalid outbox record: {stream_id}")
        return OutboxJob(job_id=job_id, kind=kind, payload=payload)


JobHandler = Callable[[dict[str, object]], Awaitable[None]]


class PersistenceWorker:
    # Initialize PersistenceWorker from the supplied settings and collaborators.
    def __init__(
        self,
        outbox: PersistenceOutbox,
        handlers: dict[str, JobHandler],
        *,
        batch_size: int,
        reclaim_idle_seconds: int,
        max_attempts: int,
    ) -> None:
        self.outbox = outbox
        self.handlers = handlers
        self.batch_size = batch_size
        self.reclaim_idle_ms = reclaim_idle_seconds * 1000
        self.max_attempts = max_attempts
        self.consumer = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.running = False
        self.last_poll_at = 0.0
        self.last_completed_at = 0.0
        self.active_job = ""
        self.last_error = ""
        self.last_stats: dict[str, int] = {}

    # Initialize the requested value.
    async def initialize(self) -> None:
        await self.outbox.ensure_group()

    # Run once.
    async def run_once(self) -> dict[str, int]:
        """Poll exclusively; expose recovery health on the existing worker."""
        if self.running:
            return {"claimed": 0, "completed": 0, "retried": 0, "dead": 0,
                    "deferred": 0, "lease_lost": 0}
        self.running = True
        self.last_poll_at = time.time()
        try:
            self.last_stats = await self._run_once()
            self.last_error = (
                "dead_letter" if self.last_stats["dead"] else
                "lease_lost" if self.last_stats["lease_lost"] else
                "job_failed" if self.last_stats["retried"] else ""
            )
            return self.last_stats
        except Exception as exc:
            self.last_error = type(exc).__name__
            raise
        finally:
            self.last_completed_at = time.time()
            self.active_job = ""
            self.running = False

    def health(self) -> dict[str, object]:
        """Return content-free scheduler/queue progress without another store."""
        return {"running": self.running, "last_poll_at": self.last_poll_at,
                "last_completed_at": self.last_completed_at, "active_job": self.active_job,
                "last_error": self.last_error, "last_stats": dict(self.last_stats)}

    async def _run_once(self) -> dict[str, int]:
        """Claim new or abandoned stream jobs using the existing leases."""
        rows = await self.outbox.claim(
            self.consumer,
            count=self.batch_size,
            reclaim_idle_ms=self.reclaim_idle_ms,
        )
        stats = {"claimed": len(rows), "completed": 0, "retried": 0, "dead": 0,
                 "deferred": 0, "lease_lost": 0}
        for stream_id, fields in rows:
            job: OutboxJob | None = None
            lease_token = uuid.uuid4().hex
            leased = False
            try:
                job = self.outbox.decode(stream_id, fields)
                self.active_job = job.kind
                if await self.outbox.already_completed(job.job_id):
                    await self.outbox.complete(stream_id, job.job_id)
                    stats["completed"] += 1
                    continue
                if job.kind == "l2_profile_update":
                    logger.info("LEGACY_L2_PROFILE_JOB_RETIRED")
                    await self.outbox.complete(stream_id, job.job_id)
                    stats["completed"] += 1
                    continue
                lease_seconds = max(1, self.reclaim_idle_ms // 1000)
                leased = await self.outbox.acquire_job_lease(
                    job.job_id, lease_token, seconds=lease_seconds
                )
                if not leased:
                    stats["deferred"] += 1
                    continue
                # Another delivery can complete between the first check and
                # lease acquisition. Do not execute that derived work again.
                if await self.outbox.already_completed(job.job_id):
                    if not await self.outbox.complete(stream_id, job.job_id, token=lease_token):
                        raise PersistenceLeaseLost("persistence_job_lease_lost")
                    stats["completed"] += 1
                    continue
                handler = self.handlers.get(job.kind)
                if handler is None:
                    raise ValueError(f"unsupported persistence job kind: {job.kind}")
                await self._run_with_lease(
                    handler, job, stream_id, lease_token, lease_seconds
                )
                stats["completed"] += 1
            except PersistenceJobDeferred as exc:
                logger.info(
                    "PERSISTENCE_JOB_DEFERRED stream_id=%s job_id=%s kind=%s reason=%s",
                    stream_id, job.job_id, job.kind, exc,
                )
                stats["deferred"] += 1
            except PersistenceLeaseLost as exc:
                logger.warning(
                    "PERSISTENCE_JOB_LEASE_LOST stream_id=%s job_id=%s kind=%s "
                    "lease_seconds=%s cause=%s",
                    stream_id, job.job_id, job.kind, lease_seconds,
                    type(exc.__cause__).__name__ if exc.__cause__ else "ownership_changed_or_expired",
                    exc_info=exc.__cause__ is not None,
                )
                stats["lease_lost"] += 1
            except Exception as exc:
                if job is None:
                    job = OutboxJob(
                        job_id=f"invalid:{stream_id}",
                        kind="invalid",
                        payload={},
                    )
                attempts = await self.outbox.fail(
                    stream_id,
                    job,
                    error_type=type(exc).__name__,
                    max_attempts=self.max_attempts,
                    token=lease_token if leased else None,
                )
                if attempts is None:
                    logger.warning(
                        "PERSISTENCE_JOB_LEASE_LOST stream_id=%s job_id=%s kind=%s "
                        "lease_seconds=%s cause=ownership_changed_during_failure",
                        stream_id, job.job_id, job.kind, lease_seconds, exc_info=True,
                    )
                    stats["lease_lost"] += 1
                else:
                    logger.exception(
                        "Persistence outbox job failed stream_id=%s job_id=%s kind=%s error_type=%s",
                        stream_id, job.job_id, job.kind, type(exc).__name__,
                    )
                    stats["dead" if attempts >= self.max_attempts else "retried"] += 1
            finally:
                if leased and job:
                    await self.outbox.release_job_lease(job.job_id, lease_token)
        return stats

    async def _run_with_lease(self, handler, job, stream_id, token, seconds):
        """Renew stream idle time while a long extraction is actually running."""
        work = asyncio.create_task(handler(job.payload))
        stop, lost = asyncio.Event(), asyncio.Event()
        renewal_error = None

        async def renew():
            nonlocal renewal_error
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), seconds / 3)
                except TimeoutError:
                    try:
                        valid = await self.outbox.renew_job_lease(
                            job.job_id,
                            token,
                            seconds=seconds,
                            stream_id=stream_id,
                            consumer=self.consumer,
                        )
                    except Exception as exc:
                        renewal_error = exc
                        valid = False
                    if not valid:
                        lost.set()
                        work.cancel()
                        return

        heartbeat = asyncio.create_task(renew())
        try:
            try:
                await work
            except (Exception, asyncio.CancelledError):
                if lost.is_set():
                    raise PersistenceLeaseLost("persistence_job_lease_lost") from renewal_error
                raise
        finally:
            stop.set()
            if not work.done():
                work.cancel()
                with suppress(asyncio.CancelledError):
                    await work
            await heartbeat
        # Some handlers/providers consume cancellation. Such a return does not
        # restore ownership and must never produce a completion marker.
        if lost.is_set():
            raise PersistenceLeaseLost("persistence_job_lease_lost") from renewal_error
        if not await self.outbox.complete(stream_id, job.job_id, token=token):
            raise PersistenceLeaseLost("persistence_job_lease_lost")
