# Manage conversation segment lifecycle, rollups, and archived references.

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from nerdush.config import ConversationSegmentSettings, SessionLifecycleSettings
from nerdush.context_budget import (
    InputBudget,
    complete_turn_overlap,
    estimate_tokens,
    fit_fifo_catalog,
    input_budget_utilization,
    prompt_fits,
)

from .conversation_segments import (
    CloseReason,
    ConversationSegmentStore,
    SegmentPassport,
    SegmentSummarizer,
    SessionPassport,
    SessionPassportStore,
    build_passport,
    build_session_passport,
    build_summary_schema,
    transcript_content_hash,
)
from .outbox import PersistenceOutbox
from .sessions import SessionRepository

logger = logging.getLogger(__name__)

_held_lifecycle_locks: ContextVar[dict[str, str]] = ContextVar(
    "nerdush_held_lifecycle_locks", default={}
)


class SessionLifecycleRace(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class SessionIdentity:
    tenant_id: str
    user_id: str
    session_id: str
    conversation_id: str


# Produce session identity for conversation persistence.
def session_identity(thread_id: str, metadata: dict[str, str]) -> SessionIdentity:
    conversation_id = metadata.get("conversation_id") or thread_id.rsplit(":", 1)[0]
    parts = conversation_id.split(":")
    tenant_id = parts[0] if parts else "unknown"
    user_id = parts[-1] if len(parts) > 1 else conversation_id
    return SessionIdentity(
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=metadata.get("session_id") or thread_id.rsplit(":", 1)[-1],
        conversation_id=conversation_id,
    )


@dataclass(slots=True)
class PreparedConversation:
    messages: list[BaseMessage]
    catalog_context: str
    retrieval_context: str
    rolled_over: bool
    budget: InputBudget


class ConversationSegmentManager:
    # Initialize ConversationSegmentManager from the supplied settings and collaborators.
    def __init__(
        self,
        *,
        sessions: SessionRepository,
        store: ConversationSegmentStore,
        summarizer: SegmentSummarizer,
        settings: ConversationSegmentSettings,
        lifecycle: SessionLifecycleSettings,
        session_passport_store: SessionPassportStore | None = None,
        outbox: PersistenceOutbox | None = None,
    ) -> None:
        self.sessions = sessions
        self.store = store
        self.summarizer = summarizer
        self.settings = settings
        self.lifecycle = lifecycle
        # Patch 3: optional so existing wiring (e.g. bootstrap.py) that has
        # not been updated yet keeps constructing this manager without
        # error. When absent, session-close finalization is skipped with a
        # warning instead of raising — the rest of the lifecycle (segment
        # rollover, thread rotation) is unaffected.
        self.session_passport_store = session_passport_store
        self.outbox = outbox

    @asynccontextmanager
    async def session_operation(self, thread_id: str):
        """Hold and renew the distributed lock for one complete user turn."""

        held = _held_lifecycle_locks.get()
        if thread_id in held:
            yield
            return
        token = uuid.uuid4().hex
        acquired = await self.sessions.acquire_lifecycle_lock(
            thread_id, token, seconds=self.lifecycle.session_lock_seconds
        )
        if not acquired:
            raise SessionLifecycleRace(
                f"session lifecycle operation is already running: {thread_id}"
            )
        state_token = _held_lifecycle_locks.set({**held, thread_id: token})
        stop = asyncio.Event()

        # Produce renew for conversation persistence.
        async def renew() -> None:
            interval = max(1.0, self.lifecycle.session_lock_seconds / 3)
            while True:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=interval)
                    return
                except TimeoutError:
                    if not await self.sessions.renew_lifecycle_lock(
                        thread_id,
                        token,
                        seconds=self.lifecycle.session_lock_seconds,
                    ):
                        logger.error(
                            "Lost session lifecycle lock while request was active thread_id=%s",
                            thread_id,
                        )
                        return

        renewal = asyncio.create_task(renew())
        try:
            meta = await self.sessions.metadata(thread_id)
            identity = session_identity(thread_id, meta)
            if await self.sessions.current_thread(identity.conversation_id) != thread_id:
                raise SessionLifecycleRace(
                    f"session ended before request lock was acquired: {thread_id}"
                )
            yield
        finally:
            stop.set()
            await renewal
            _held_lifecycle_locks.reset(state_token)
            await self.sessions.release_lifecycle_lock(thread_id, token)

    # Produce active thread for conversation persistence.
    async def active_thread(self, conversation_id: str) -> str:
        thread_id = await self.sessions.current_thread(conversation_id)
        if thread_id is None:
            return await self._create_thread(conversation_id)
        meta = await self.sessions.metadata(thread_id)
        last_user_at = float(
            meta.get("last_user_at", meta.get("created_at", time.time()))
        )
        if time.time() - last_user_at < self.lifecycle.inactivity_timeout_seconds:
            return thread_id
        await self.close_session(
            conversation_id, expected_thread_id=thread_id, reason="inactivity"
        )
        current = await self.sessions.current_thread(conversation_id)
        return current or await self._create_thread(conversation_id)

    # Create thread.
    async def _create_thread(self, conversation_id: str) -> str:
        token = uuid.uuid4().hex
        acquired = await self.sessions.acquire_creation_lock(
            conversation_id, token, seconds=self.lifecycle.session_lock_seconds
        )
        if not acquired:
            raise SessionLifecycleRace(
                f"session creation is already running: {conversation_id}"
            )
        try:
            existing = await self.sessions.current_thread(conversation_id)
            return existing or await self.sessions.new_thread(conversation_id)
        finally:
            await self.sessions.release_creation_lock(conversation_id, token)

    # Produce new session for conversation persistence.
    async def new_session(self, conversation_id: str) -> str:
        current = await self.sessions.current_thread(conversation_id)
        if current is not None:
            await self.close_session(
                conversation_id,
                expected_thread_id=current,
                reason="new_session",
            )
        return await self._create_thread(conversation_id)

    # Prepare the requested value.
    async def prepare(
        self,
        thread_id: str,
        user_text: str,
        *,
        current_messages: list[BaseMessage],
        dynamic_context: str,
        budget: InputBudget,
    ) -> PreparedConversation:
        meta = await self.sessions.metadata(thread_id)
        identity = session_identity(thread_id, meta)
        passports = await self.store.session_chunks(
            identity.tenant_id, identity.user_id, identity.session_id
        )
        catalog_header = (
            "CLOSED SEGMENT PASSPORT CATALOG (derived navigation, not evidence)"
        )
        rendered = ["\n" + item.compact_prompt() for item in passports]
        catalog_limit = int(
            budget.effective_input_budget * self.settings.catalog_budget_ratio
        )
        catalog_items = fit_fifo_catalog(
            rendered,
            max_tokens=max(
                0,
                catalog_limit
                - estimate_tokens(
                    catalog_header,
                    chars_per_token=self.settings.chars_per_token,
                ),
            ),
            chars_per_token=self.settings.chars_per_token,
        )
        catalog = ""
        if catalog_items:
            catalog = catalog_header + "".join(catalog_items)

        # Retrieval is scoped to this session. An empty catalogue means there
        # are no archived segments to search; avoid an external embedding call.
        retrieval = (
            await self._automatic_retrieval(user_text=user_text, identity=identity)
            if passports else ""
        )
        user_message = HumanMessage(content=user_text)
        proposed = [*current_messages, user_message]
        extras = [dynamic_context, catalog, retrieval]
        rolled = False
        if current_messages and (
            input_budget_utilization(proposed, extras, budget=budget, settings=self.settings)
            >= self.settings.rollover_utilization_ratio
        ):
            if self.outbox is None:
                await self.archive_open_segment(thread_id, reason="context_budget")
            else:
                await self.sessions.queue_segment_archive(
                    thread_id,
                    reason="context_budget",
                    outbox=self.outbox,
                )
            overlap = complete_turn_overlap(current_messages, self.settings.overlap_turns)
            proposed = [*overlap, user_message]
            rolled = True
            # Last-resort safety net below is unchanged: it catches
            # pathological cases (e.g. one oversized single turn) that the
            # proactive threshold above does not prevent by itself.
            if not prompt_fits(proposed, extras, budget=budget, settings=self.settings):
                catalog = ""
                retrieval = ""
                extras = [dynamic_context]
            if not prompt_fits(proposed, extras, budget=budget, settings=self.settings):
                proposed = [user_message]
            if not prompt_fits(proposed, extras, budget=budget, settings=self.settings):
                raise RuntimeError(
                    "current user turn exceeds the effective model input budget"
                )

        return PreparedConversation(
            messages=proposed,
            catalog_context=catalog,
            retrieval_context=retrieval,
            rolled_over=rolled,
            budget=budget,
        )

    async def process_segment_archive(self, payload: dict[str, object]) -> None:
        """Build one immutable L3 segment from an outbox-frozen audit range."""

        thread_id = str(payload["thread_id"])
        seq_from = int(payload["message_seq_from"])
        seq_to = int(payload["message_seq_to"])
        chunk_no = int(payload["chunk_no"])
        chunk_id = str(payload["chunk_id"])
        reason = str(payload["reason"])
        if reason not in {
            "context_budget",
            "explicit_end",
            "inactivity",
            "new_session",
        }:
            raise ValueError(f"invalid segment close reason: {reason}")
        records = await self.sessions.load_records(
            thread_id,
            seq_from - 1,
            seq_to - 1,
        )
        if not records or records[0].seq != seq_from or records[-1].seq != seq_to:
            raise RuntimeError("frozen segment transcript range is incomplete")
        meta = await self.sessions.metadata(thread_id)
        identity = session_identity(thread_id, meta)
        expected_chunk_id = f"{identity.session_id}:{chunk_no:04d}"
        if chunk_id != expected_chunk_id:
            raise RuntimeError("segment archive chunk identity mismatch")
        existing = await self.store.get(chunk_id)
        if existing is not None:
            if existing.content_hash != transcript_content_hash(records):
                raise RuntimeError(
                    f"existing chunk content hash conflicts with audit range: {chunk_id}"
                )
            await self.sessions.mark_segment_archive_completed(
                thread_id,
                chunk_id=chunk_id,
            )
            return
        summary, origin, archive_status = await self.summarizer.summarize(records)
        passport = build_passport(
            records=records,
            tenant_id=identity.tenant_id,
            user_id=identity.user_id,
            session_id=identity.session_id,
            thread_id=thread_id,
            chunk_no=chunk_no,
            close_reason=reason,
            summary=summary,
            summary_origin=origin,
            archive_status=archive_status,
        )
        await self.store.upsert(passport, records)
        await self.sessions.mark_segment_archive_completed(
            thread_id,
            chunk_id=chunk_id,
        )
        logger.info(
            "CONVERSATION_SEGMENT_ARCHIVED_BACKGROUND %s",
            json.dumps(
                {
                    "chunk_id": chunk_id,
                    "thread_id": thread_id,
                    "message_seq_from": seq_from,
                    "message_seq_to": seq_to,
                    "reason": reason,
                    "content_hash": passport.content_hash,
                },
                ensure_ascii=False,
            ),
        )

    # Produce archive open segment for conversation persistence.
    async def archive_open_segment(
        self, thread_id: str, *, reason: CloseReason
    ) -> SegmentPassport | None:
        held = _held_lifecycle_locks.get()
        if thread_id in held:
            return await self._archive_locked(thread_id, reason=reason)
        async with self.session_operation(thread_id):
            return await self._archive_locked(thread_id, reason=reason)

    # Produce archive locked for conversation persistence.
    async def _archive_locked(
        self, thread_id: str, *, reason: CloseReason
    ) -> SegmentPassport | None:
        meta = await self.sessions.metadata(thread_id)
        archived_to = int(meta.get("archived_seq_to", "0") or 0)
        records = await self.sessions.load_records(thread_id, archived_to, -1)
        if not records:
            return None
        chunk_no = int(meta.get("next_chunk_no", "1") or 1)
        identity = session_identity(thread_id, meta)
        chunk_id = f"{identity.session_id}:{chunk_no:04d}"
        existing = await self.store.get(chunk_id)
        if existing is not None:
            if existing.content_hash != transcript_content_hash(records):
                raise RuntimeError(
                    f"existing chunk content hash conflicts with audit range: {chunk_id}"
                )
            committed = await self.sessions.commit_segment_archive(
                thread_id,
                expected_archived_seq_to=archived_to,
                message_seq_to=records[-1].seq,
                chunk_no=chunk_no,
                chunk_id=chunk_id,
            )
            if not committed:
                refreshed = await self.sessions.metadata(thread_id)
                if int(refreshed.get("archived_seq_to", "0") or 0) < records[-1].seq:
                    raise RuntimeError("segment archive cursor CAS failed on retry")
            return existing
        summary, origin, archive_status = await self.summarizer.summarize(records)
        passport = build_passport(
            records=records,
            tenant_id=identity.tenant_id,
            user_id=identity.user_id,
            session_id=identity.session_id,
            thread_id=thread_id,
            chunk_no=chunk_no,
            close_reason=reason,
            summary=summary,
            summary_origin=origin,
            archive_status=archive_status,
        )
        stored = await self.store.upsert(passport, records)
        committed = await self.sessions.commit_segment_archive(
            thread_id,
            expected_archived_seq_to=archived_to,
            message_seq_to=records[-1].seq,
            chunk_no=chunk_no,
            chunk_id=passport.chunk_id,
        )
        if not committed:
            refreshed = await self.sessions.metadata(thread_id)
            if int(refreshed.get("archived_seq_to", "0") or 0) < records[-1].seq:
                raise RuntimeError("segment archive cursor CAS failed")
        logger.info(
            "CONVERSATION_SEGMENT_ARCHIVED %s",
            json.dumps(
                {
                    "chunk_id": passport.chunk_id,
                    "thread_id": thread_id,
                    "message_seq_from": records[0].seq,
                    "message_seq_to": records[-1].seq,
                    "reason": reason,
                    "content_hash": passport.content_hash,
                },
                ensure_ascii=False,
            ),
        )
        return stored

    # Close session.
    async def close_session(
        self,
        conversation_id: str,
        *,
        expected_thread_id: str | None = None,
        reason: Literal["explicit_end", "inactivity", "new_session"] = "explicit_end",
    ) -> str | None:
        thread_id = expected_thread_id or await self.sessions.current_thread(conversation_id)
        if thread_id is None:
            return None
        held = _held_lifecycle_locks.get()
        if thread_id in held:
            await self._archive_locked(thread_id, reason=reason)
            await self._finalize_session_passport(thread_id, reason=reason)
            ended = await self.sessions.end_thread_cas(
                conversation_id, thread_id, reason=reason
            )
            return thread_id if ended else None
        async with self.session_operation(thread_id):
            await self._archive_locked(thread_id, reason=reason)
            await self._finalize_session_passport(thread_id, reason=reason)
            ended = await self.sessions.end_thread_cas(
                conversation_id, thread_id, reason=reason
            )
            return thread_id if ended else None

    async def _finalize_session_passport(
        self, thread_id: str, *, reason: CloseReason
    ) -> SessionPassport | None:
        """Patch 3: one full-transcript synthesis pass, run once at session
        close — never chained from intermediate SegmentPassport summaries.
        Additive: never overwrites or reads from SegmentPassport records.
        """

        options = self.settings.session_passport
        if not options.enabled:
            return None
        if self.session_passport_store is None:
            logger.warning(
                "Session passport finalization skipped: no store configured "
                "thread_id=%s", thread_id,
            )
            return None
        records = await self.sessions.load_records(thread_id, 0, -1)
        if not records:
            return None
        meta = await self.sessions.metadata(thread_id)
        identity = session_identity(thread_id, meta)

        input_tokens = estimate_tokens(
            self.summarizer.transcript(records),
            chars_per_token=self.settings.chars_per_token,
        )
        if input_tokens > options.max_input_tokens:
            # Guard: an anomalously long session must not silently fail the
            # single full-transcript call. Degrade to a deterministic
            # placeholder instead, and say so in the archive status.
            logger.warning(
                "SESSION_PASSPORT_TRUNCATED_FALLBACK thread_id=%s input_tokens=%d "
                "limit=%d",
                thread_id, input_tokens, options.max_input_tokens,
            )
            first_user = next((row.content for row in records if row.role == "user"), "")
            first_line = first_user.strip().splitlines()
            schema = build_summary_schema("SessionSummary", options.summary_schema)
            summary = schema(
                title=(
                    first_line[0][: options.fallback_title_max_chars]
                    if first_line
                    else ""
                )
                or options.fallback_title,
                summary=options.truncated_summary,
            )
            origin, status = "deterministic_fallback", "truncated_input"
        else:
            summary, origin, status = await self.summarizer.summarize_session(records)

        passport = build_session_passport(
            records=records,
            tenant_id=identity.tenant_id,
            user_id=identity.user_id,
            session_id=identity.session_id,
            thread_id=thread_id,
            close_reason=reason,
            summary=summary,
            summary_origin=origin,
            archive_status=status,
        )
        stored = await self.session_passport_store.upsert(passport)
        logger.info(
            "SESSION_PASSPORT_FINALIZED %s",
            json.dumps(
                {
                    "session_id": identity.session_id,
                    "thread_id": thread_id,
                    "message_seq_from": records[0].seq,
                    "message_seq_to": records[-1].seq,
                    "reason": reason,
                    "summary_origin": origin,
                    "archive_status": status,
                },
                ensure_ascii=False,
            ),
        )
        return stored

    # Close inactive sessions.
    async def close_inactive_sessions(self) -> dict[str, int]:
        candidates = await self.sessions.inactive_active_threads()
        closed = 0
        skipped = 0
        for item in candidates:
            try:
                value = await self.close_session(
                    str(item["conversation_id"]),
                    expected_thread_id=str(item["thread_id"]),
                    reason="inactivity",
                )
                closed += int(value is not None)
                skipped += int(value is None)
            except RuntimeError:
                skipped += 1
                logger.info(
                    "Inactive session close skipped because lifecycle lock is held thread_id=%s",
                    item["thread_id"],
                )
        return {"inactive_candidates": len(candidates), "inactive_closed": closed, "inactive_skipped": skipped}

    # Produce automatic retrieval for conversation persistence.
    async def _automatic_retrieval(
        self, *, user_text: str, identity: SessionIdentity
    ) -> str:
        if self.settings.automatic_retrieval_k <= 0:
            return ""
        try:
            items = await self.store.search(
                user_text,
                tenant_id=identity.tenant_id,
                user_id=identity.user_id,
                session_id=identity.session_id,
                limit=self.settings.automatic_retrieval_k,
            )
        except Exception:
            logger.exception("Automatic conversation segment retrieval failed")
            return ""
        if not items:
            return ""
        return (
            "RETRIEVED CONVERSATION SEGMENTS (derived context; verify against transcript when material)\n"
            + "\n".join(item.compact_prompt() for item in items)
        )

    async def working_messages(self, thread_id: str) -> list[BaseMessage]:
        """Seed/mend checkpoint state from the unarchived audit range."""

        meta = await self.sessions.metadata(thread_id)
        archived_to = int(meta.get("archived_seq_to", "0") or 0)
        records = await self.sessions.load_records(thread_id, archived_to, -1)
        return [
            AIMessage(content=row.content, id=row.id)
            if row.role == "assistant"
            else HumanMessage(content=row.content, id=row.id)
            for row in records
        ]
