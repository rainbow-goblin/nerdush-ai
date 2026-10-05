# Persist conversation sessions and bounded turn history in Redis.

from __future__ import annotations

import json
import time
import uuid

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from redis.asyncio import Redis

from nerdush.config import SessionLifecycleSettings

from .outbox import OutboxJob, PersistenceOutbox
from .session_records import SessionMessageRecord
from .turn_receipts import (
    TurnReceipt,
    TurnReceiptDraft,
    TurnReceiptRepository,
    build_turn_receipt,
)


class SessionRepository:
    JANITOR_LOCK_KEY = "nerdush:maintenance:session-janitor:lock"

    # Bind the Redis session store and its namespace and retention policy.
    # Conversation lifecycle methods below use these keys for bounded thread history.
    def __init__(
        self,
        redis: Redis,
        *,
        ttl_seconds: int,
        lifecycle: SessionLifecycleSettings,
        turn_receipts: TurnReceiptRepository | None = None,
    ) -> None:
        self.redis = redis
        self.ttl_seconds = ttl_seconds
        self.lifecycle = lifecycle
        self.turn_receipts = turn_receipts

    # Produce touch for conversation persistence.
    async def _touch(self, key: str, seconds: int | None = None) -> None:
        if getattr(self.lifecycle, "retention_cleanup_enabled", True):
            await self.redis.expire(key, seconds or self.ttl_seconds)

    # Produce pipeline touch for conversation persistence.
    def _pipeline_touch(self, pipeline, key: str, seconds: int | None = None) -> None:
        if getattr(self.lifecycle, "retention_cleanup_enabled", True):
            pipeline.expire(key, seconds or self.ttl_seconds)

    # Produce key for conversation persistence.
    @staticmethod
    def _key(thread_id: str) -> str:
        return f"nerdush:session:{thread_id}:messages"

    # Build the meta key from thread_id.
    @staticmethod
    def _meta_key(thread_id: str) -> str:
        return f"nerdush:session:{thread_id}:meta"

    # Build the active key from conversation_id.
    @staticmethod
    def _active_key(conversation_id: str) -> str:
        return f"nerdush:conversation:{conversation_id}:active"

    # Build the catalog key from conversation_id.
    @staticmethod
    def _catalog_key(conversation_id: str) -> str:
        return f"nerdush:conversation:{conversation_id}:sessions"

    async def persona_preferences(self, conversation_id: str) -> dict[str, str]:
        """Read conversation-scoped choices independently of session rollover."""
        values = await self.redis.hgetall(f"nerdush:conversation:{conversation_id}:persona")
        return {(k.decode() if isinstance(k, bytes) else str(k)):
                (v.decode() if isinstance(v, bytes) else str(v)) for k, v in values.items()}

    async def set_persona_preferences(self, conversation_id: str, **choices: str) -> None:
        """Atomically update only the selected axes; callers validate catalogue IDs."""
        if choices:
            await self.redis.hset(f"nerdush:conversation:{conversation_id}:persona", mapping=choices)

    # Build the lifecycle lock key from thread_id.
    @staticmethod
    def _lifecycle_lock_key(thread_id: str) -> str:
        return f"nerdush:session:{thread_id}:lifecycle-lock"

    # Build the creation lock key from conversation_id.
    @staticmethod
    def _creation_lock_key(conversation_id: str) -> str:
        return f"nerdush:conversation:{conversation_id}:creation-lock"

    # Load the requested value.
    async def load(self, thread_id: str) -> list[BaseMessage]:
        records = await self.load_records(thread_id)
        messages: list[BaseMessage] = []
        for record in records:
            if record.role == "assistant":
                messages.append(AIMessage(content=record.content, id=record.id))
            else:
                messages.append(HumanMessage(content=record.content, id=record.id))
        return messages

    # Load records.
    async def load_records(
        self,
        thread_id: str,
        start: int = 0,
        end: int = -1,
    ) -> list[SessionMessageRecord]:
        rows = await self.redis.lrange(self._key(thread_id), start, end)
        if rows:
            await self._touch(self._key(thread_id))
        records: list[SessionMessageRecord] = []
        offset = max(start, 0)
        for index, row in enumerate(rows):
            item = json.loads(row)
            seq = offset + index + 1
            role = "assistant" if item.get("role") == "assistant" else "user"
            records.append(
                SessionMessageRecord(
                    id=str(item.get("id") or f"legacy-{seq}"),
                    seq=seq,
                    role=role,
                    content=str(item.get("content", "")),
                    created_at=item.get("created_at"),
                    turn_id=item.get("turn_id"),
                    request_id=item.get("request_id"),
                )
            )
        return records

    # Produce append turn for conversation persistence.
    async def append_turn(
        self,
        thread_id: str,
        user_text: str,
        assistant_text: str,
        *,
        user_created_at: float | None = None,
    ) -> None:
        key = self._key(thread_id)
        now = time.time()
        user_at = user_created_at or now
        turn_id = f"turn-{uuid.uuid4()}"
        payloads = [
            json.dumps(
                {
                    "id": f"msg-{uuid.uuid4()}",
                    "role": "user",
                    "content": user_text,
                    "created_at": user_at,
                    "turn_id": turn_id,
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "id": f"msg-{uuid.uuid4()}",
                    "role": "assistant",
                    "content": assistant_text,
                    "created_at": now,
                    "turn_id": turn_id,
                },
                ensure_ascii=False,
            ),
        ]
        async with self.redis.pipeline(transaction=True) as pipeline:
            pipeline.rpush(key, *payloads)
            self._pipeline_touch(pipeline, key)
            pipeline.hset(
                self._meta_key(thread_id),
                mapping={
                    "updated_at": str(now),
                    "last_user_at": str(user_at),
                    "last_user_text": user_text[:500],
                    "state": "active",
                },
            )
            pipeline.hincrby(self._meta_key(thread_id), "turn_count", 1)
            self._pipeline_touch(pipeline, self._meta_key(thread_id))
            await pipeline.execute()

    async def persist_turn(
        self,
        thread_id: str,
        user_text: str,
        assistant_text: str,
        *,
        context_state: dict,
        outbox: PersistenceOutbox | None = None,
        outbox_jobs: tuple[OutboxJob, ...] = (),
        llm_usage: dict[str, object] | None = None,
        user_created_at: float | None = None,
        turn_receipt: TurnReceiptDraft | None = None,
    ) -> TurnReceipt | None:
        """Atomically append the canonical turn, context and derived-work jobs."""

        key = self._key(thread_id)
        meta_key = self._meta_key(thread_id)
        now = time.time()
        user_at = user_created_at or now
        turn_id = f"turn-{uuid.uuid4()}"
        user_message_record_id = f"msg-{uuid.uuid4()}"
        assistant_message_record_id = f"msg-{uuid.uuid4()}"
        payloads = [
            json.dumps(
                {
                    "id": user_message_record_id,
                    "role": "user",
                    "content": user_text,
                    "created_at": user_at,
                    "turn_id": turn_id,
                    "request_id": (
                        turn_receipt.request_id if turn_receipt is not None else None
                    ),
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "id": assistant_message_record_id,
                    "role": "assistant",
                    "content": assistant_text,
                    "created_at": now,
                    "turn_id": turn_id,
                    "request_id": (
                        turn_receipt.request_id if turn_receipt is not None else None
                    ),
                },
                ensure_ascii=False,
            ),
        ]
        if outbox_jobs and outbox is None:
            raise ValueError("outbox is required when persistence jobs are registered")
        receipt: TurnReceipt | None = None
        if turn_receipt is not None:
            if self.turn_receipts is None:
                raise ValueError("turn receipt repository is not configured")
            receipt = build_turn_receipt(
                turn_receipt,
                thread_id=thread_id,
                turn_id=turn_id,
                user_message_record_id=user_message_record_id,
                assistant_message_record_id=assistant_message_record_id,
                ttl_seconds=self.turn_receipts.ttl_seconds,
                created_at=now,
            )
        async with self.redis.pipeline(transaction=True) as pipeline:
            pipeline.rpush(key, *payloads)
            self._pipeline_touch(pipeline, key)
            pipeline.hset(
                meta_key,
                mapping={
                    "updated_at": str(now),
                    "last_user_at": str(user_at),
                    "last_user_text": user_text[:500],
                    "state": "active",
                    "conversation_state": json.dumps(
                        context_state,
                        ensure_ascii=False,
                    ),
                },
            )
            pipeline.hincrby(meta_key, "turn_count", 1)
            self._pipeline_record_llm_usage(
                pipeline,
                meta_key,
                llm_usage or {},
                updated_at=now,
            )
            self._pipeline_touch(pipeline, meta_key)
            for job in outbox_jobs:
                outbox.enqueue(pipeline, job)
            if receipt is not None:
                self.turn_receipts.enqueue_create(pipeline, receipt)
            await pipeline.execute()
        return receipt

    async def queue_segment_archive(
        self,
        thread_id: str,
        *,
        reason: str,
        outbox: PersistenceOutbox,
    ) -> dict[str, object] | None:
        """Freeze the current transcript range and durably enqueue its archive."""

        meta_key = self._meta_key(thread_id)
        meta = await self.redis.hgetall(meta_key)
        archived_to = int(meta.get("archived_seq_to", "0") or 0)
        message_seq_to = int(await self.redis.llen(self._key(thread_id)))
        if message_seq_to <= archived_to:
            return None
        chunk_no = int(meta.get("next_chunk_no", "1") or 1)
        session_id = str(meta.get("session_id") or thread_id.rsplit(":", 1)[-1])
        chunk_id = f"{session_id}:{chunk_no:04d}"
        payload: dict[str, object] = {
            "thread_id": thread_id,
            "message_seq_from": archived_to + 1,
            "message_seq_to": message_seq_to,
            "chunk_no": chunk_no,
            "chunk_id": chunk_id,
            "reason": reason,
        }
        job = OutboxJob(
            job_id=f"segment-archive:{chunk_id}",
            kind="segment_archive",
            payload=payload,
        )
        async with self.redis.pipeline(transaction=True) as pipeline:
            pipeline.hset(
                meta_key,
                mapping={
                    "archived_seq_to": str(message_seq_to),
                    "last_archived_chunk_id": chunk_id,
                    "next_chunk_no": str(chunk_no + 1),
                    "archive_status": "queued",
                },
            )
            self._pipeline_touch(pipeline, meta_key)
            outbox.enqueue(pipeline, job)
            await pipeline.execute()
        return payload

    # Mark segment archive completed.
    async def mark_segment_archive_completed(
        self, thread_id: str, *, chunk_id: str
    ) -> None:
        script = """
        if redis.call('hget', KEYS[1], 'last_archived_chunk_id') == ARGV[1] then
            redis.call('hset', KEYS[1], 'archive_status', 'committed')
            if ARGV[2] ~= '0' then redis.call('expire', KEYS[1], ARGV[2]) end
            return 1
        end
        return 0
        """
        await self.redis.eval(
            script,
            1,
            self._meta_key(thread_id),
            chunk_id,
            self.ttl_seconds
            if getattr(self.lifecycle, "retention_cleanup_enabled", True)
            else 0,
        )

    # Produce current thread for conversation persistence.
    async def current_thread(self, conversation_id: str) -> str | None:
        thread_id = await self.redis.get(self._active_key(conversation_id))
        if thread_id and await self.redis.exists(self._meta_key(thread_id)):
            return thread_id
        if thread_id:
            await self.redis.delete(self._active_key(conversation_id))
        return None

    # Produce active thread for conversation persistence.
    async def active_thread(self, conversation_id: str) -> str:
        thread_id = await self.current_thread(conversation_id)
        if thread_id:
            return thread_id
        return await self.new_thread(conversation_id)

    # Produce new thread for conversation persistence.
    async def new_thread(self, conversation_id: str) -> str:
        previous_thread = await self.current_thread(conversation_id)
        session_id = str(uuid.uuid4())
        thread_id = f"{conversation_id}:{session_id}"
        now = time.time()
        async with self.redis.pipeline(transaction=True) as pipeline:
            if previous_thread:
                pipeline.hset(
                    self._meta_key(previous_thread),
                    mapping={"state": "ended", "updated_at": str(now)},
                )
                self._pipeline_touch(pipeline, self._meta_key(previous_thread))
            pipeline.set(self._active_key(conversation_id), thread_id)
            pipeline.zadd(self._catalog_key(conversation_id), {thread_id: now})
            pipeline.hset(
                self._meta_key(thread_id),
                mapping={
                    "session_id": session_id,
                    "created_at": str(now),
                    "updated_at": str(now),
                    "state": "active",
                    "turn_count": "0",
                    "conversation_id": conversation_id,
                    "next_chunk_no": "1",
                    "archived_seq_to": "0",
                },
            )
            self._pipeline_touch(pipeline, self._meta_key(thread_id))
            self._pipeline_touch(pipeline, self._active_key(conversation_id))
            self._pipeline_touch(pipeline, self._catalog_key(conversation_id))
            await pipeline.execute()
        return thread_id

    # Produce end thread for conversation persistence.
    async def end_thread(self, conversation_id: str) -> str | None:
        thread_id = await self.current_thread(conversation_id)
        if thread_id is None:
            return None
        now = time.time()
        async with self.redis.pipeline(transaction=True) as pipeline:
            pipeline.hset(
                self._meta_key(thread_id),
                mapping={"state": "ended", "updated_at": str(now)},
            )
            self._pipeline_touch(pipeline, self._meta_key(thread_id))
            pipeline.delete(self._active_key(conversation_id))
            await pipeline.execute()
        return thread_id

    async def end_thread_cas(
        self, conversation_id: str, thread_id: str, *, reason: str
    ) -> bool:
        """End only if the active pointer still refers to this exact session."""

        now = time.time()
        script = """
        if redis.call('get', KEYS[1]) ~= ARGV[1] then
            return 0
        end
        redis.call('hset', KEYS[2],
            'state', 'ended',
            'ended_at', ARGV[2],
            'end_reason', ARGV[3],
            'updated_at', ARGV[2])
        if ARGV[4] ~= '0' then redis.call('expire', KEYS[2], ARGV[4]) end
        redis.call('del', KEYS[1])
        return 1
        """
        return bool(
            await self.redis.eval(
                script,
                2,
                self._active_key(conversation_id),
                self._meta_key(thread_id),
                thread_id,
                str(now),
                reason,
                self.ttl_seconds
                if getattr(self.lifecycle, "retention_cleanup_enabled", True)
                else 0,
            )
        )

    # Acquire lifecycle lock.
    async def acquire_lifecycle_lock(
        self, thread_id: str, token: str, *, seconds: int
    ) -> bool:
        return bool(
            await self.redis.set(
                self._lifecycle_lock_key(thread_id), token, nx=True, ex=seconds
            )
        )

    # Acquire creation lock.
    async def acquire_creation_lock(
        self, conversation_id: str, token: str, *, seconds: int
    ) -> bool:
        return bool(
            await self.redis.set(
                self._creation_lock_key(conversation_id), token, nx=True, ex=seconds
            )
        )

    # Release creation lock.
    async def release_creation_lock(self, conversation_id: str, token: str) -> None:
        script = """
        if redis.call('get', KEYS[1]) == ARGV[1] then
            return redis.call('del', KEYS[1])
        end
        return 0
        """
        await self.redis.eval(
            script, 1, self._creation_lock_key(conversation_id), token
        )

    # Release lifecycle lock.
    async def release_lifecycle_lock(self, thread_id: str, token: str) -> None:
        script = """
        if redis.call('get', KEYS[1]) == ARGV[1] then
            return redis.call('del', KEYS[1])
        end
        return 0
        """
        await self.redis.eval(script, 1, self._lifecycle_lock_key(thread_id), token)

    # Check renew lifecycle lock for conversation persistence.
    async def renew_lifecycle_lock(
        self, thread_id: str, token: str, *, seconds: int
    ) -> bool:
        script = """
        if redis.call('get', KEYS[1]) == ARGV[1] then
            return redis.call('expire', KEYS[1], ARGV[2])
        end
        return 0
        """
        return bool(
            await self.redis.eval(
                script,
                1,
                self._lifecycle_lock_key(thread_id),
                token,
                seconds,
            )
        )

    async def commit_segment_archive(
        self,
        thread_id: str,
        *,
        expected_archived_seq_to: int,
        message_seq_to: int,
        chunk_no: int,
        chunk_id: str,
    ) -> bool:
        """CAS the archive cursor after the immutable archive record is durable."""

        script = """
        local current = tonumber(redis.call('hget', KEYS[1], 'archived_seq_to') or '0')
        if current ~= tonumber(ARGV[1]) then
            return 0
        end
        redis.call('hset', KEYS[1],
            'archived_seq_to', ARGV[2],
            'last_archived_chunk_id', ARGV[3],
            'next_chunk_no', ARGV[4],
            'archive_status', 'committed')
        if ARGV[5] ~= '0' then redis.call('expire', KEYS[1], ARGV[5]) end
        return 1
        """
        return bool(
            await self.redis.eval(
                script,
                1,
                self._meta_key(thread_id),
                expected_archived_seq_to,
                message_seq_to,
                chunk_id,
                chunk_no + 1,
                self.ttl_seconds
                if getattr(self.lifecycle, "retention_cleanup_enabled", True)
                else 0,
            )
        )

    # Produce inactive active threads for conversation persistence.
    async def inactive_active_threads(self, *, now: float | None = None) -> list[dict]:
        now = now or time.time()
        threshold = now - self.lifecycle.inactivity_timeout_seconds
        result: list[dict] = []
        async for active_key in self.redis.scan_iter(
            match="nerdush:conversation:*:active",
            count=self.lifecycle.janitor_scan_count,
        ):
            conversation_id = active_key.removeprefix(
                "nerdush:conversation:"
            ).removesuffix(":active")
            thread_id = await self.redis.get(active_key)
            if not thread_id:
                continue
            meta = await self.redis.hgetall(self._meta_key(thread_id))
            last_user_at = float(meta.get("last_user_at", meta.get("created_at", now)))
            if meta and last_user_at <= threshold:
                result.append(
                    {
                        "conversation_id": conversation_id,
                        "thread_id": thread_id,
                        **meta,
                    }
                )
        return result

    # List threads.
    async def list_threads(self, conversation_id: str, limit: int = 10) -> list[dict]:
        rows = await self.redis.zrevrange(
            self._catalog_key(conversation_id), 0, limit - 1
        )
        result = []
        orphaned = []
        for thread_id in rows:
            meta = await self.redis.hgetall(self._meta_key(thread_id))
            if meta:
                result.append({"thread_id": thread_id, **meta})
            else:
                orphaned.append(thread_id)
        if orphaned:
            await self.redis.zrem(self._catalog_key(conversation_id), *orphaned)
        return result

    # Check resume thread for conversation persistence.
    async def resume_thread(self, conversation_id: str, session_id: str) -> bool:
        matches = await self.redis.zrange(self._catalog_key(conversation_id), 0, -1)
        suffix = f":{session_id}"
        thread_id = next((item for item in matches if item.endswith(suffix)), None)
        if not thread_id or not await self.redis.exists(self._meta_key(thread_id)):
            return False
        previous_thread = await self.current_thread(conversation_id)
        now = time.time()
        async with self.redis.pipeline(transaction=True) as pipeline:
            if previous_thread and previous_thread != thread_id:
                pipeline.hset(
                    self._meta_key(previous_thread),
                    mapping={"state": "ended", "updated_at": str(now)},
                )
                self._pipeline_touch(pipeline, self._meta_key(previous_thread))
            if getattr(self.lifecycle, "retention_cleanup_enabled", True):
                pipeline.set(
                    self._active_key(conversation_id),
                    thread_id,
                    ex=self.ttl_seconds,
                )
            else:
                pipeline.set(self._active_key(conversation_id), thread_id)
            pipeline.hset(
                self._meta_key(thread_id),
                mapping={"state": "active", "updated_at": str(now)},
            )
            self._pipeline_touch(pipeline, self._meta_key(thread_id))
            pipeline.zadd(self._catalog_key(conversation_id), {thread_id: now})
            self._pipeline_touch(pipeline, self._catalog_key(conversation_id))
            await pipeline.execute()
        return True

    # Produce last turn for conversation persistence.
    async def last_turn(self, thread_id: str) -> tuple[str, str] | None:
        rows = await self.redis.lrange(self._key(thread_id), -2, -1)
        if len(rows) != 2:
            return None
        user = json.loads(rows[0]).get("content", "")
        assistant = json.loads(rows[1]).get("content", "")
        return user, assistant

    # Produce metadata for conversation persistence.
    async def metadata(self, thread_id: str) -> dict[str, str]:
        key = self._meta_key(thread_id)
        meta = await self.redis.hgetall(key)
        if meta:
            await self._touch(key)
        return meta

    async def record_llm_usage(self, thread_id: str, usage: dict[str, object]) -> None:
        """Persist interactive provider usage without storing prompt contents."""

        key = self._meta_key(thread_id)
        now = time.time()
        async with self.redis.pipeline(transaction=True) as pipeline:
            self._pipeline_record_llm_usage(
                pipeline,
                key,
                usage,
                updated_at=now,
            )
            self._pipeline_touch(pipeline, key)
            await pipeline.execute()

    # Produce pipeline record llm usage for conversation persistence.
    @staticmethod
    def _pipeline_record_llm_usage(
        pipeline,
        key: str,
        usage: dict[str, object],
        *,
        updated_at: float,
    ) -> None:
        counters = (
            "calls",
            "prompt_tokens",
            "cached_prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "stable_prompt_bytes",
            "dynamic_prompt_bytes",
            "prompt_size_measured_calls",
        )
        for name in counters:
            value = int(usage.get(name, 0) or 0)
            if value:
                pipeline.hincrby(key, f"llm_{name}", value)
        for name in ("understanding_requests", "understanding_cache_hits"):
            value = int(usage.get(name, 0) or 0)
            if value:
                pipeline.hincrby(key, name, value)
        delegation_usage = usage.get("delegation_usage", {})
        if isinstance(delegation_usage, dict):
            for bucket in delegation_usage.values():
                if not isinstance(bucket, dict):
                    continue
                level = str(bucket.get("level", "") or "unknown")
                model = str(bucket.get("model", "") or "unknown")
                for name in counters:
                    value = int(bucket.get(name, 0) or 0)
                    if value:
                        pipeline.hincrby(
                            key,
                            f"llm_delegation:{level}:{model}:{name}",
                            value,
                        )
        pipeline.hset(
            key,
            mapping={
                "llm_last_prompt_tokens": str(
                    int(usage.get("last_prompt_tokens", 0) or 0)
                ),
                "llm_last_cached_prompt_tokens": str(
                    int(usage.get("last_cached_prompt_tokens", 0) or 0)
                ),
                "llm_last_completion_tokens": str(
                    int(usage.get("last_completion_tokens", 0) or 0)
                ),
                "llm_last_total_tokens": str(
                    int(usage.get("last_total_tokens", 0) or 0)
                ),
                "llm_last_stable_prompt_bytes": str(
                    int(usage.get("last_stable_prompt_bytes", 0) or 0)
                ),
                "llm_last_dynamic_prompt_bytes": str(
                    int(usage.get("last_dynamic_prompt_bytes", 0) or 0)
                ),
                "llm_last_model": str(usage.get("last_model", "") or ""),
                "understanding_last_source": str(
                    usage.get("last_understanding_source", "") or ""
                ),
                "llm_last_delegation_usage": json.dumps(
                    delegation_usage,
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                "llm_last_updated_at": str(updated_at),
            },
        )

    # Clear the requested value.
    async def clear(self, thread_id: str) -> None:
        await self.redis.delete(
            self._key(thread_id),
            self._meta_key(thread_id),
        )

    # Save context.
    async def save_context(self, thread_id: str, state: dict) -> None:
        key = self._meta_key(thread_id)
        await self.redis.hset(
            key, "conversation_state", json.dumps(state, ensure_ascii=False)
        )
        await self._touch(key)

    # Load context.
    async def load_context(self, thread_id: str) -> dict:
        raw = await self.redis.hget(self._meta_key(thread_id), "conversation_state")
        return json.loads(raw) if raw else {}

    # Produce retention seconds for conversation persistence.
    def _retention_seconds(self, turn_count: int) -> int:
        if turn_count == 0:
            return self.lifecycle.empty_ttl_seconds
        if turn_count <= self.lifecycle.short_max_turns:
            return self.lifecycle.short_ttl_seconds
        return self.lifecycle.regular_ttl_seconds

    # Expire inactive conversation records according to the configured retention policy.
    # The janitor is session maintenance, separate from live monitoring evidence.
    async def run_janitor(self) -> dict[str, int | bool]:
        lock_token = str(uuid.uuid4())
        acquired = await self.redis.set(
            self.JANITOR_LOCK_KEY,
            lock_token,
            ex=self.lifecycle.janitor_lock_seconds,
            nx=True,
        )
        if not acquired:
            return {"lock_acquired": False, "catalogs": 0, "sessions": 0, "orphans": 0}

        stats: dict[str, int | bool] = {
            "lock_acquired": True,
            "catalogs": 0,
            "sessions": 0,
            "orphans": 0,
            "active_pointers_removed": 0,
        }
        try:
            async for catalog_key in self.redis.scan_iter(
                match="nerdush:conversation:*:sessions",
                count=self.lifecycle.janitor_scan_count,
            ):
                stats["catalogs"] += 1
                conversation_id = catalog_key.removeprefix(
                    "nerdush:conversation:"
                ).removesuffix(":sessions")
                active_key = self._active_key(conversation_id)
                active_thread = await self.redis.get(active_key)
                thread_ids = await self.redis.zrange(catalog_key, 0, -1)
                live_sessions = 0

                for thread_id in thread_ids:
                    meta_key = self._meta_key(thread_id)
                    meta = await self.redis.hgetall(meta_key)
                    if not meta:
                        await self.redis.zrem(catalog_key, thread_id)
                        stats["orphans"] += 1
                        if active_thread == thread_id:
                            await self.redis.delete(active_key)
                            stats["active_pointers_removed"] += 1
                        continue

                    live_sessions += 1
                    stats["sessions"] += 1
                    turn_count = int(meta.get("turn_count", "0") or 0)
                    retention = self._retention_seconds(turn_count)
                    updated_at = float(
                        meta.get("updated_at", meta.get("created_at", time.time()))
                    )
                    remaining = max(1, int(updated_at + retention - time.time()))
                    message_key = self._key(thread_id)

                    if getattr(self.lifecycle, "retention_cleanup_enabled", True):
                        async with self.redis.pipeline(transaction=True) as pipeline:
                            pipeline.expire(meta_key, remaining)
                            if await self.redis.exists(message_key):
                                pipeline.expire(message_key, remaining)
                            await pipeline.execute()
                    else:
                        # Temporary preservation mode: undo legacy TTLs instead of
                        # deleting or shortening any conversation history.
                        await self.redis.persist(meta_key)
                        if await self.redis.exists(message_key):
                            await self.redis.persist(message_key)

                if live_sessions and getattr(
                    self.lifecycle, "retention_cleanup_enabled", True
                ):
                    await self.redis.expire(
                        catalog_key,
                        max(self.lifecycle.regular_ttl_seconds, self.ttl_seconds),
                    )
                elif not live_sessions and getattr(
                    self.lifecycle, "retention_cleanup_enabled", True
                ):
                    await self.redis.delete(catalog_key, active_key)
                elif live_sessions:
                    await self.redis.persist(catalog_key)
                    if active_thread:
                        await self.redis.persist(active_key)
            return stats
        finally:
            release_script = """
            if redis.call('get', KEYS[1]) == ARGV[1] then
                return redis.call('del', KEYS[1])
            end
            return 0
            """
            await self.redis.eval(release_script, 1, self.JANITOR_LOCK_KEY, lock_token)
