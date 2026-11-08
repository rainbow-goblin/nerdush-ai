# Persist conversation sessions and bounded turn history in Redis.

from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from redis.asyncio import Redis
from redis.exceptions import WatchError

from nerdush.images import ImageReference, image_metadata
from nerdush.config import SessionLifecycleSettings
from nerdush.observability.llm_logging import HTTP_USAGE_COUNTERS, redact_log_content

from .outbox import OutboxJob, PersistenceOutbox
from .session_records import SessionMessageRecord, validate_entity_references
from .turn_receipts import (
    TurnReceipt,
    TurnReceiptDraft,
    TurnReceiptRepository,
    build_turn_receipt,
)


class SessionRepository:
    @staticmethod
    def _request_digest(thread_id: str, request_id: str) -> str:
        return hashlib.sha256((thread_id + "\0" + request_id).encode()).hexdigest()

    @classmethod
    def message_ids(cls, thread_id: str, request_id: str) -> tuple[str, str]:
        digest = cls._request_digest(thread_id, request_id)
        return f"msg-{digest}-user", f"msg-{digest}-assistant"

    @classmethod
    def _request_key(cls, thread_id: str, request_id: str) -> str:
        return "nerdush:session-request:v2:" + cls._request_digest(
            thread_id, request_id
        )

    @staticmethod
    def input_hash(user_text: str, images=None) -> str:
        """Include attachment identity in retry leases while retaining text-only hashes."""
        text = redact_log_content(user_text, None)
        if images:
            refs = image_metadata(images)['nerdush_images']
            text += '\0' + json.dumps([{key: ref[key] for key in ('digest', 'relation', 'message_id')}
                                        for ref in refs], sort_keys=True)
        return hashlib.sha256(text.encode()).hexdigest()

    async def completed_turn(self, thread_id: str, request_id: str, user_text: str, *, images=None):
        """A retry reuses the committed answer without another model/tool execution."""
        raw = await self.redis.get(self._request_key(thread_id, request_id))
        if not raw:
            return None
        marker = json.loads(raw)
        if (
            marker["input_hash"]
            != self.input_hash(user_text, images)
        ):
            raise ValueError("request_id_reused_with_other_input")
        rows = await self.load_records(
            thread_id, marker["from_seq"] - 1, marker["to_seq"] - 1
        )
        if len(rows) != 2:
            raise RuntimeError("committed_turn_source_unavailable")
        return rows[-1].content

    async def freeze_segment(
        self,
        thread_id: str,
        *,
        reason: str,
        outbox: PersistenceOutbox,
        lock_token: str | None = None,
        to_seq: int | None = None,
    ):
        """Enqueue one immutable source range without changing the working window.

        Only the short Redis transaction is serialized with an interactive
        writer. Extraction never acquires the conversation lifecycle lease.
        One pending range reuses the existing job reference, including retries.
        """
        meta_key, messages_key = self._meta_key(thread_id), self._key(thread_id)
        for _ in range(4):
            try:
                async with self.redis.pipeline(transaction=True) as pipe:
                    keys = [meta_key, messages_key]
                    if lock_token:
                        keys.append(self._lifecycle_lock_key(thread_id))
                    await pipe.watch(*keys)
                    meta = await pipe.hgetall(meta_key)
                    if (
                        lock_token
                        and await pipe.get(self._lifecycle_lock_key(thread_id))
                        != lock_token
                    ):
                        raise RuntimeError("session_lifecycle_lease_lost")
                    pending = json.loads(meta.get("freeze_job", "{}"))
                    archived_to = int(meta.get("archived_seq_to", "0"))
                    # A pre-1.1.04 READY job may already have left the outbox.
                    # Its canonical passport is durable; retire only that old
                    # scheduling marker, never move the hot-history cursor.
                    legacy_ready = (
                        meta.get("segment_state") == "READY"
                        and pending
                        and archived_to >= pending["message_seq_to"]
                    )
                    if pending and not legacy_ready:
                        return pending
                    end = int(await pipe.llen(messages_key))
                    seq_to = min(to_seq, end) if to_seq is not None else end
                    if seq_to <= archived_to:
                        if legacy_ready:
                            pipe.multi()
                            pipe.hdel(meta_key, "freeze_job", "segment_state",
                                      "pending_capsule", "pending_capsule_hash",
                                      "pending_capsule_revision")
                            await pipe.execute()
                        return None
                    chunk_no = int(meta.get("next_chunk_no", "1"))
                    session_id = meta.get("session_id") or thread_id.rsplit(":", 1)[-1]
                    payload = {
                        "schema_version": "v3",
                        "epoch": meta.get("epoch", ""),
                        "thread_id": thread_id,
                        "chunk_no": chunk_no,
                        "chunk_id": f"{session_id}:{chunk_no:04d}",
                        "message_seq_from": archived_to + 1,
                        "message_seq_to": seq_to,
                        "reason": reason,
                    }
                    pipe.multi()
                    pipe.hset(
                        meta_key,
                        mapping={
                            "freeze_seq_to": str(seq_to),
                            "freeze_started_at": str(time.time()),
                            "freeze_job": json.dumps(payload, sort_keys=True),
                            "archive_status": "queued",
                        },
                    )
                    pipe.hdel(meta_key, "segment_state", "pending_capsule",
                              "pending_capsule_hash", "pending_capsule_revision")
                    self._pipeline_touch(pipe, meta_key)
                    outbox.enqueue(
                        pipe,
                        OutboxJob(
                            job_id="segment-archive:" + payload["chunk_id"],
                            kind="segment_archive",
                            payload=payload,
                        ),
                    )
                    await pipe.execute()
                return payload
            except WatchError:
                continue
        raise RuntimeError("segment_freeze_concurrency_limit")

    async def ready_segment(
        self, thread_id: str, *, chunk_id: str, revision: int, epoch: str,
        passport_status: str = "complete",
    ) -> bool:
        """Finish a background range independently of prompt-window eviction."""
        key = self._meta_key(thread_id)
        for _ in range(4):
            try:
                async with self.redis.pipeline(transaction=True) as pipe:
                    await pipe.watch(key)
                    meta = await pipe.hgetall(key)
                    job = json.loads(meta.get("freeze_job", "{}"))
                    if (
                        meta.get("epoch", "") != epoch
                        or job.get("chunk_id") != chunk_id
                        or int(meta.get("archived_seq_to", "0"))
                        < job.get("message_seq_to", 0)
                    ):
                        return False
                    pipe.multi()
                    pipe.hset(
                        key,
                        mapping={
                            "archive_committed_at": str(time.time()),
                            "archive_status": "committed",
                        },
                    )
                    pipe.hdel(key, "freeze_job", "segment_state", "pending_capsule",
                              "pending_capsule_hash", "pending_capsule_revision")
                    if revision >= int(meta.get("ledger_revision", 0)):
                        pipe.hset(key, mapping={"ledger_revision": str(revision), "passport_status": passport_status})
                        if passport_status == "complete":
                            pipe.hset(key, "passport_ready_at", str(time.time()))
                        else:
                            pipe.hdel(key, "passport_ready_at")
                    await pipe.execute()
                return True
            except WatchError:
                continue
        raise RuntimeError("segment_ready_concurrency_limit")

    async def record_passport_status(self, thread_id, *, revision, status, covered_seq_to, epoch):
        """Refresh derived-state health without touching the source or hot-window cursor."""
        script = """
        if redis.call('hget', KEYS[1], 'epoch') ~= ARGV[1] then return 0 end
        if tonumber(redis.call('hget', KEYS[1], 'ledger_revision') or '0') > tonumber(ARGV[2]) then return 0 end
        redis.call('hset', KEYS[1], 'ledger_revision', ARGV[2], 'passport_status', ARGV[3])
        if ARGV[3] == 'complete' then redis.call('hset', KEYS[1], 'passport_ready_at', ARGV[4])
        else redis.call('hdel', KEYS[1], 'passport_ready_at') end
        if redis.call('hget', KEYS[1], 'state') == 'ended'
            and tonumber(redis.call('hget', KEYS[1], 'sealed_seq_to') or '0') <= tonumber(ARGV[5])
            and tonumber(redis.call('hget', KEYS[1], 'archived_seq_to') or '0') >=
                tonumber(redis.call('hget', KEYS[1], 'sealed_seq_to') or '0') then
            redis.call('hset', KEYS[1], 'finalization_status', ARGV[3])
        end
        return 1
        """
        return bool(await self.redis.eval(script, 1, self._meta_key(thread_id),
            epoch, revision, status, time.time(), covered_seq_to))

    async def switch_segment(
        self, thread_id: str, *, message_seq_to: int, chunk_no: int,
        capsule: str, revision: int, epoch: str, expected_window_start_seq: int,
        overlap_turns: int, lock_token: str | None = None,
    ) -> bool:
        """Install a capsule for a verified prefix and keep the complete raw tail.

        Archive progress and window progress are separate cursors. A later
        archive job may be running while an earlier prepared prefix is evicted.
        The caller reduces only canonical, complete passports for this prefix.
        """
        key = self._meta_key(thread_id)
        for _ in range(4):
            try:
                async with self.redis.pipeline(transaction=True) as pipe:
                    keys = [key, self._key(thread_id)]
                    if lock_token:
                        keys.append(self._lifecycle_lock_key(thread_id))
                    await pipe.watch(*keys)
                    meta = await pipe.hgetall(key)
                    start = max(1, message_seq_to - 2 * overlap_turns + 1)
                    current_start = int(meta.get("window_start_seq", 1))
                    if (
                        meta.get("epoch", "") != epoch
                        or current_start != expected_window_start_seq
                        or start <= current_start
                        or int(meta.get("archived_seq_to", 0)) < message_seq_to
                    ):
                        return False
                    if (
                        lock_token
                        and await pipe.get(self._lifecycle_lock_key(thread_id))
                        != lock_token
                    ):
                        raise RuntimeError("session_lifecycle_lease_lost")
                    if not capsule:
                        raise ValueError("continuity_capsule_required")
                    switch_to = int(await pipe.llen(self._key(thread_id)))
                    pipe.multi()
                    pipe.hset(
                        key,
                        mapping={
                            "active_capsule": capsule,
                            "active_capsule_hash": hashlib.sha256(capsule.encode()).hexdigest(),
                            "active_capsule_revision": str(revision),
                            "active_capsule_seq_to": str(message_seq_to),
                            "window_start_seq": str(start),
                            "active_segment_no": str(chunk_no + 1),
                            "last_switch_seq": str(switch_to),
                            "last_freeze_seq": str(message_seq_to),
                            "last_rollover_reason": "history_target",
                            "last_rollover_at": str(time.time()),
                            "rollover_cached_tokens_before": meta.get(
                                "llm_last_cached_prompt_tokens", "0"
                            ),
                            "rollover_prompt_tokens_before": meta.get(
                                "llm_last_prompt_tokens", "0"
                            ),
                        },
                    )
                    await pipe.execute()
                return True
            except WatchError:
                continue
        raise RuntimeError("segment_switch_concurrency_limit")

    async def seal_session(
        self,
        conversation_id: str,
        thread_id: str,
        *,
        reason: str,
        outbox: PersistenceOutbox | None,
        lock_token: str | None = None,
    ):
        """Close the source range quickly; background synthesis never blocks /chat_new."""
        active, key = self._active_key(conversation_id), self._meta_key(thread_id)
        for _ in range(4):
            try:
                async with self.redis.pipeline(transaction=True) as pipe:
                    keys = [active, key, self._key(thread_id)]
                    if lock_token:
                        keys.append(self._lifecycle_lock_key(thread_id))
                    await pipe.watch(*keys)
                    if await pipe.get(active) != thread_id:
                        return False
                    if (
                        lock_token
                        and await pipe.get(self._lifecycle_lock_key(thread_id))
                        != lock_token
                    ):
                        raise RuntimeError("session_lifecycle_lease_lost")
                    meta = await pipe.hgetall(key)
                    seq_to = int(await pipe.llen(self._key(thread_id)))
                    payload = {
                        "schema_version": "v3",
                        "epoch": meta.get("epoch", ""),
                        "thread_id": thread_id,
                        "message_seq_to": seq_to,
                        "reason": reason,
                    }
                    pipe.multi()
                    pipe.hset(
                        key,
                        mapping={
                            "state": "ended",
                            "close_reason": reason,
                            "sealed_seq_to": str(seq_to),
                            "updated_at": str(time.time()),
                            "finalization_status": "retry_pending",
                        },
                    )
                    pipe.delete(active)
                    if outbox and seq_to:
                        outbox.enqueue(
                            pipe,
                            OutboxJob(
                                job_id="session-finalize:"
                                + self._request_digest(thread_id, str(seq_to)),
                                kind="session_finalize",
                                payload=payload,
                            ),
                        )
                    await pipe.execute()
                return True
            except WatchError:
                continue
        raise RuntimeError("session_seal_concurrency_limit")

    async def read_message_page(
        self,
        thread_id: str,
        *,
        from_seq: int,
        to_seq: int,
        cursor: str | None = None,
        max_tokens: int = 4096,
        chars_per_token: float = 3.0,
        source_hash: str = "",
    ) -> dict:
        """Read a fixed range, including intra-message continuation and progress."""
        if from_seq < 1 or to_seq < from_seq or max_tokens < 256:
            raise ValueError("invalid_message_page_range_or_budget")
        bound = {
            "v": 2,
            "t": hashlib.sha256(thread_id.encode()).hexdigest(),
            "f": from_seq,
            "z": to_seq,
            "h": source_hash,
        }
        seq, offset = from_seq, 0
        if cursor:
            try:
                value = json.loads(
                    base64.b64decode(
                        cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
                    )
                )
                if any(value.get(k) != v for k, v in bound.items()):
                    raise ValueError("cursor_scope_or_range_mismatch")
                seq, offset = int(value["s"]), int(value["o"])
                if not from_seq <= seq <= to_seq or offset < 0:
                    raise ValueError("cursor_position_outside_range")
            except (
                KeyError,
                TypeError,
                json.JSONDecodeError,
                UnicodeDecodeError,
            ) as exc:
                raise ValueError("invalid_message_cursor") from exc
        page = {
            "schema": "conversation-message-page/v2",
            "messages": [],
            "next_cursor": None,
            "complete": False,
            "message_range": [from_seq, to_seq],
            "content_hash": source_hash,
            "derived_context": True,
        }
        max_chars = int(max_tokens * chars_per_token)
        # Reserve the serialized continuation envelope, not merely source characters.
        available = max_chars - len(json.dumps(page, ensure_ascii=False)) - 512
        if available <= 0:
            raise ValueError("message_page_budget_too_small")
        while seq <= to_seq:
            records = await self.load_records(thread_id, seq - 1, seq - 1)
            if len(records) != 1:
                raise RuntimeError("message_page_source_range_incomplete")
            record = records[0]
            if offset > len(record.content):
                raise ValueError("cursor_offset_outside_message")
            row = record.model_dump(mode="json")
            row.update(
                start_char=offset,
                end_char=offset,
                message_complete=False,
                content_hash="sha256:"
                + hashlib.sha256(record.content.encode()).hexdigest(),
            )
            remainder = record.content[offset:]
            low, high = 0, len(remainder)
            while low < high:
                mid = (low + high + 1) // 2
                row.update(content=remainder[:mid], end_char=offset + mid)
                if len(json.dumps(row, ensure_ascii=False)) <= available:
                    low = mid
                else:
                    high = mid - 1
            if remainder and not low:
                if page["messages"]:
                    break
                raise ValueError("message_page_cannot_make_progress")
            row.update(
                content=remainder[:low],
                end_char=offset + low,
                message_complete=offset + low == len(record.content),
            )
            page["messages"].append(row)
            available -= len(json.dumps(row, ensure_ascii=False)) + 1
            offset += low
            if offset == len(record.content):
                seq, offset = seq + 1, 0
            if available < 256:
                break
        page["complete"] = seq > to_seq
        if not page["complete"]:
            page["next_cursor"] = (
                base64.urlsafe_b64encode(
                    json.dumps(
                        {**bound, "s": seq, "o": offset}, separators=(",", ":")
                    ).encode()
                )
                .decode()
                .rstrip("=")
            )
        return page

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
        if key.endswith(':messages'):
            await self.redis.expire(key.removesuffix(':messages') + ':images', seconds or self.ttl_seconds)
        if getattr(self.lifecycle, "retention_cleanup_enabled", True):
            await self.redis.expire(key, seconds or self.ttl_seconds)

    # Produce pipeline touch for conversation persistence.
    def _pipeline_touch(self, pipeline, key: str, seconds: int | None = None) -> None:
        if key.endswith(':messages'):
            pipeline.expire(key.removesuffix(':messages') + ':images', seconds or self.ttl_seconds)
        if getattr(self.lifecycle, "retention_cleanup_enabled", True):
            pipeline.expire(key, seconds or self.ttl_seconds)

    # Produce key for conversation persistence.
    @staticmethod
    def _key(thread_id: str) -> str:
        return f"nerdush:session:{thread_id}:messages"

    @staticmethod
    def _images_key(thread_id: str) -> str:
        """Keep attachment bytes under the same session boundary and expiry."""
        return f"nerdush:session:{thread_id}:images"

    async def save_image(self, thread_id: str, reference: ImageReference, data: bytes) -> None:
        """Persist validated bytes separately from the canonical transcript."""
        if hashlib.sha256(data).hexdigest() != reference.digest:
            raise ValueError('image_digest_mismatch')
        key = self._images_key(thread_id)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.hset(key, reference.digest, json.dumps({'base64': base64.b64encode(data).decode('ascii')}))
            pipe.expire(key, self.ttl_seconds)
            await pipe.execute()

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

    async def organization_preference(self, chat_id: int, user_id: int) -> str | None:
        """Routing preference only; callers revalidate membership on every update."""
        value = await self.redis.get(f"nerdush:telegram:organization:{chat_id}:{user_id}")
        return value.decode() if isinstance(value, bytes) else value

    async def set_organization_preference(self, chat_id: int, user_id: int, organization: str) -> None:
        await self.redis.set(f"nerdush:telegram:organization:{chat_id}:{user_id}", organization)

    async def persona_preferences(self, conversation_id: str) -> dict[str, str]:
        """Read conversation-scoped choices independently of session rollover."""
        values = await self.redis.hgetall(
            f"nerdush:conversation:{conversation_id}:persona"
        )
        return {
            (k.decode() if isinstance(k, bytes) else str(k)): (
                v.decode() if isinstance(v, bytes) else str(v)
            )
            for k, v in values.items()
        }

    async def set_persona_preferences(
        self, conversation_id: str, **choices: str
    ) -> None:
        """Atomically update only the selected axes; callers validate catalogue IDs."""
        if choices:
            await self.redis.hset(
                f"nerdush:conversation:{conversation_id}:persona", mapping=choices
            )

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
                messages.append(HumanMessage(content=record.content, id=record.id, additional_kwargs=image_metadata(record.images)))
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
                    images=item.get("images", []),
                    entity_references=item.get("entity_references", {}),
                    entity_locators=item.get("entity_locators", {}),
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
        # The convenience entry point shares the canonical transaction writer.
        await self.persist_turn(
            thread_id,
            user_text,
            assistant_text,
            context_state=await self.load_context(thread_id),
            user_created_at=user_created_at,
        )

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
        request_id: str | None = None,
        lock_token: str | None = None,
        entity_references: dict[str, str] | None = None,
        entity_locators: dict[str, dict[str, str]] | None = None,
        images: list | None = None,
    ) -> TurnReceipt | None:
        """Atomically append the canonical turn, context and derived-work jobs."""

        key = self._key(thread_id)
        meta_key = self._meta_key(thread_id)
        now = time.time()
        user_at = user_created_at or now
        user_text = redact_log_content(user_text, None)
        assistant_text = redact_log_content(str(assistant_text), None)
        entity_references = validate_entity_references(entity_references or {})
        turn_id = (
            "turn-" + self._request_digest(thread_id, request_id)
            if request_id
            else f"turn-{uuid.uuid4()}"
        )
        user_message_record_id, assistant_message_record_id = (
            self.message_ids(thread_id, request_id)
            if request_id
            else (f"msg-{uuid.uuid4()}", f"msg-{uuid.uuid4()}")
        )
        payloads = [
            json.dumps(
                {
                    "id": user_message_record_id,
                    "role": "user",
                    "content": user_text,
                    "images": image_metadata(images or []).get("nerdush_images", []),
                    "created_at": user_at,
                    "turn_id": turn_id,
                    "request_id": (
                        request_id
                        or (
                            turn_receipt.request_id
                            if turn_receipt is not None
                            else None
                        )
                    ),
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "id": assistant_message_record_id,
                    "role": "assistant",
                    "content": assistant_text,
                    "entity_references": entity_references,
                    "entity_locators": entity_locators or {},
                    "created_at": now,
                    "turn_id": turn_id,
                    "request_id": (
                        request_id
                        or (
                            turn_receipt.request_id
                            if turn_receipt is not None
                            else None
                        )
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
        marker = self._request_key(thread_id, request_id) if request_id else None
        for _ in range(4):
            try:
                async with self.redis.pipeline(transaction=True) as pipeline:
                    seq_to = 0
                    if marker:
                        watch_keys = [marker, key]
                        if lock_token:
                            watch_keys.append(self._lifecycle_lock_key(thread_id))
                        await pipeline.watch(*watch_keys)
                        raw = await pipeline.get(marker)
                        if raw:
                            value = json.loads(raw)
                            if (
                                value["input_hash"]
                                != self.input_hash(user_text, images)
                            ):
                                raise ValueError("request_id_reused_with_other_input")
                            return (
                                await self.turn_receipts.get(value["receipt_id"])
                                if (self.turn_receipts and value.get("receipt_id"))
                                else None
                            )
                        if (
                            lock_token
                            and await pipeline.get(self._lifecycle_lock_key(thread_id))
                            != lock_token
                        ):
                            raise RuntimeError("session_lifecycle_lease_lost")
                        seq_to = int(await pipeline.llen(key)) + 2
                        pipeline.multi()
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
                    if marker:
                        pipeline.set(
                            marker,
                            json.dumps(
                                {
                                    "input_hash": self.input_hash(user_text, images),
                                    "from_seq": seq_to - 1,
                                    "to_seq": seq_to,
                                    "receipt_id": receipt.receipt_id if receipt else "",
                                },
                                sort_keys=True,
                            ),
                        )
                        self._pipeline_touch(pipeline, marker)
                    await pipeline.execute()
                return receipt
            except WatchError:
                continue
        raise RuntimeError("turn_commit_concurrency_limit")

    async def queue_segment_archive(
        self,
        thread_id: str,
        *,
        reason: str,
        outbox: PersistenceOutbox,
        lock_token: str | None = None,
        to_seq: int | None = None,
    ):
        """The existing public entry point now performs a safe v2 freeze."""
        return await self.freeze_segment(
            thread_id, reason=reason, outbox=outbox, lock_token=lock_token,
            to_seq=to_seq,
        )

    # Mark segment archive completed.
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
                    "schema_version": "v3",
                    "epoch": uuid.uuid4().hex,
                    "active_segment_no": "1",
                    "window_start_seq": "1",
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
        epoch: str | None = None,
    ) -> bool:
        """CAS the archive cursor after the immutable archive record is durable."""

        script = """
        if ARGV[6] ~= '' and redis.call('hget', KEYS[1], 'epoch') ~= ARGV[6] then
            return 0
        end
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
                epoch or "",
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
            "cache_write_prompt_tokens",
            "cache_write_measured_calls",
            "completion_tokens",
            "total_tokens",
            "stable_prompt_bytes",
            "dynamic_prompt_bytes",
            "prompt_size_measured_calls",
            *HTTP_USAGE_COUNTERS,
        )
        for name in counters:
            value = int(usage.get(name, 0) or 0)
            if value:
                pipeline.hincrby(key, f"llm_{name}", value)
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
                "llm_last_cache_write_prompt_tokens": (
                    str(usage["last_cache_write_prompt_tokens"])
                    if usage.get("last_cache_write_prompt_tokens") is not None else ""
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
            self._images_key(thread_id),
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
                            pipeline.expire(self._images_key(thread_id), remaining)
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
