"""One conversation lifecycle: freeze, publish, switch and background finalization."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from nerdush.context_budget import InputBudget, input_budget_utilization, prompt_fits
from .conversation_segments import (
    SegmentSummarizer,
    TopologyReference,
    build_passport,
    message_reference,
    reduce_passports,
    transcript_content_hash,
)
from .outbox import OutboxJob

logger = logging.getLogger(__name__)
_held_lifecycle_locks: ContextVar[dict[str, str]] = ContextVar(
    "held_session_locks", default={}
)


class SessionLifecycleRace(RuntimeError):
    pass


class ConversationContinuityUnavailable(RuntimeError):
    """The source window is preserved; retry can resume once extraction is ready."""


@dataclass(frozen=True, slots=True)
class SessionIdentity:
    tenant_id: str
    user_id: str
    session_id: str
    conversation_id: str


def session_identity(thread_id: str, metadata: dict[str, str]) -> SessionIdentity:
    conversation_id = metadata.get("conversation_id") or thread_id.rsplit(":", 1)[0]
    parts = conversation_id.split(":")
    return SessionIdentity(
        tenant_id=parts[0],
        user_id=parts[-1],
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
    def __init__(
        self,
        *,
        sessions,
        store,
        summarizer,
        settings,
        lifecycle,
        session_passport_store=None,
        outbox=None,
        topology=None,
    ):
        self.sessions, self.store, self.summarizer = sessions, store, summarizer
        self.settings, self.lifecycle = settings, lifecycle
        self.session_passport_store, self.outbox, self.topology = (
            session_passport_store,
            outbox,
            topology,
        )

    @staticmethod
    def lock_token(thread_id):
        return _held_lifecycle_locks.get().get(thread_id)

    @asynccontextmanager
    async def session_operation(self, thread_id: str):
        """Renew the existing distributed lease and cancel a writer that loses it."""
        held = _held_lifecycle_locks.get()
        if thread_id in held:
            yield
            return
        token = uuid.uuid4().hex
        if not await self.sessions.acquire_lifecycle_lock(
            thread_id, token, seconds=self.lifecycle.session_lock_seconds
        ):
            raise SessionLifecycleRace("conversation_operation_already_running")
        context_token = _held_lifecycle_locks.set({**held, thread_id: token})
        stop, owner, lost = asyncio.Event(), asyncio.current_task(), asyncio.Event()

        async def renew():
            interval = max(0.1, self.lifecycle.session_lock_seconds / 3)
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), interval)
                except TimeoutError:
                    try:
                        valid = await self.sessions.renew_lifecycle_lock(
                            thread_id,
                            token,
                            seconds=self.lifecycle.session_lock_seconds,
                        )
                    except Exception:
                        valid = False
                    if not valid:
                        lost.set()
                        owner.cancel()
                        return

        renewal = asyncio.create_task(renew())
        try:
            meta = await self.sessions.metadata(thread_id)
            identity = session_identity(thread_id, meta)
            if (
                await self.sessions.current_thread(identity.conversation_id)
                != thread_id
            ):
                raise SessionLifecycleRace("conversation_ended_before_lock_acquisition")
            try:
                yield
            except asyncio.CancelledError:
                if lost.is_set():
                    raise SessionLifecycleRace(
                        "conversation_lifecycle_lease_lost"
                    ) from None
                raise
        finally:
            stop.set()
            await renewal
            _held_lifecycle_locks.reset(context_token)
            await self.sessions.release_lifecycle_lock(thread_id, token)

    async def _create_thread(self, conversation_id):
        token = uuid.uuid4().hex
        if not await self.sessions.acquire_creation_lock(
            conversation_id, token, seconds=self.lifecycle.session_lock_seconds
        ):
            raise SessionLifecycleRace("conversation_creation_already_running")
        try:
            return await self.sessions.current_thread(
                conversation_id
            ) or await self.sessions.new_thread(conversation_id)
        finally:
            await self.sessions.release_creation_lock(conversation_id, token)

    async def active_thread(self, conversation_id):
        thread_id = await self.sessions.current_thread(conversation_id)
        if thread_id:
            meta = await self.sessions.metadata(thread_id)
            # Old active windows have no v2 manifest. Begin a new session; never
            # interpret v1 summaries as a v2 ledger or run a migration.
            if meta.get("schema_version") != "v2":
                await self.sessions.end_thread_cas(
                    conversation_id, thread_id, reason="new_session"
                )
                thread_id = None
            elif (
                time.time()
                - float(meta.get("last_user_at", meta.get("created_at", time.time())))
                >= self.lifecycle.inactivity_timeout_seconds
            ):
                await self.close_session(
                    conversation_id, expected_thread_id=thread_id, reason="inactivity"
                )
                thread_id = None
        return thread_id or await self._create_thread(conversation_id)

    async def new_session(self, conversation_id):
        current = await self.sessions.current_thread(conversation_id)
        if current:
            await self.close_session(
                conversation_id, expected_thread_id=current, reason="new_session"
            )
        return await self._create_thread(conversation_id)

    async def close_session(
        self, conversation_id, *, expected_thread_id=None, reason="explicit_end"
    ):
        thread_id = expected_thread_id or await self.sessions.current_thread(
            conversation_id
        )
        if not thread_id:
            return None

        async def close():
            result = await self.sessions.seal_session(
                conversation_id,
                thread_id,
                reason=reason,
                outbox=self.outbox,
                lock_token=self.lock_token(thread_id),
            )
            if result and self.outbox is None:
                meta = await self.sessions.metadata(thread_id)
                await self.process_session_finalize(
                    {
                        "schema_version": "v2",
                        "epoch": meta.get("epoch", ""),
                        "thread_id": thread_id,
                        "message_seq_to": int(meta.get("sealed_seq_to", 0)),
                        "reason": reason,
                    }
                )
            return thread_id if result else None

        if self.lock_token(thread_id):
            return await close()
        async with self.session_operation(thread_id):
            return await close()

    async def resume_session(self, conversation_id, session_id):
        """All resume paths use the same lifecycle and latest reducer revision."""
        candidates = await self.sessions.list_threads(conversation_id, limit=1000)
        candidate = next(
            (m for m in candidates if m.get("session_id") == session_id), None
        )
        if not candidate or candidate.get("schema_version") != "v2":
            return False
        current = await self.sessions.current_thread(conversation_id)
        if current == candidate["thread_id"]:
            return True
        token = uuid.uuid4().hex
        if not await self.sessions.acquire_creation_lock(
            conversation_id, token, seconds=self.lifecycle.session_lock_seconds
        ):
            raise SessionLifecycleRace("conversation_resume_already_running")
        try:
            candidates = await self.sessions.list_threads(conversation_id, limit=1000)
            candidate = next(
                (m for m in candidates if m.get("session_id") == session_id), None
            )
            if not candidate or candidate.get("schema_version") != "v2":
                return False
            current = await self.sessions.current_thread(conversation_id)
            if current and current != candidate["thread_id"]:
                await self.close_session(
                    conversation_id, expected_thread_id=current, reason="new_session"
                )
            thread_id = candidate["thread_id"]
            state = (
                await self.session_passport_store.get(session_id)
                if self.session_passport_store
                else None
            )
            if state and state.archive_status == "complete":
                capsule = state.continuity_capsule(
                    self.settings.continuity.max_prompt_tokens,
                    self.settings.chars_per_token,
                )
                await self.sessions.redis.hset(
                    self.sessions._meta_key(thread_id),
                    mapping={
                        "active_capsule": capsule,
                        "active_capsule_hash": hashlib.sha256(
                            capsule.encode()
                        ).hexdigest(),
                        "active_capsule_revision": str(state.revision),
                        "window_start_seq": str(
                            max(
                                1,
                                state.message_seq_to
                                - 2 * self.settings.overlap_turns
                                + 1,
                            )
                        ),
                        "segment_state": candidate.get("segment_state", "OPEN"),
                    },
                )
            return await self.sessions.resume_thread(conversation_id, session_id)
        finally:
            await self.sessions.release_creation_lock(conversation_id, token)

    @staticmethod
    def _capsule(meta):
        value = meta.get("active_capsule", "")
        if value and hashlib.sha256(value.encode()).hexdigest() != meta.get(
            "active_capsule_hash"
        ):
            raise ConversationContinuityUnavailable(
                "continuity_capsule_integrity_failed"
            )
        return value

    async def prepare(
        self, thread_id, user_text, *, current_messages, dynamic_context, budget
    ):
        meta = await self.sessions.metadata(thread_id)
        identity = session_identity(thread_id, meta)
        capsule = self._capsule(meta)
        retrieval = await self._automatic_retrieval(
            user_text=user_text, identity=identity
        )
        user_message = HumanMessage(content=user_text)
        proposed = [*current_messages, user_message]
        extras = [dynamic_context, capsule, retrieval]
        usage = input_budget_utilization(
            proposed, extras, budget=budget, settings=self.settings
        )
        await self.sessions.redis.hset(
            self.sessions._meta_key(thread_id),
            mapping={
                "effective_input_budget": str(budget.effective_input_budget),
                "input_utilization_ratio": str(usage),
            },
        )
        if current_messages and usage >= self.settings.freeze_utilization_ratio:
            if meta.get("segment_state", "OPEN") == "OPEN":
                if self.outbox:
                    payload = await self.sessions.queue_segment_archive(
                        thread_id,
                        reason="context_budget",
                        outbox=self.outbox,
                        lock_token=self.lock_token(thread_id),
                    )
                    if payload:
                        logger.info(
                            "SEGMENT_FREEZE_STARTED chunk_id=%s seq_to=%s",
                            payload["chunk_id"],
                            payload["message_seq_to"],
                        )
                else:
                    await self.archive_open_segment(thread_id, reason="context_budget")
        meta = await self.sessions.metadata(thread_id)
        if (
            usage >= self.settings.hard_limit_ratio
            and meta.get("segment_state") == "FREEZING"
        ):
            deadline = time.monotonic() + self.settings.continuity.hard_wait_seconds
            while (
                time.monotonic() < deadline and meta.get("segment_state") == "FREEZING"
            ):
                await asyncio.sleep(0.05)
                meta = await self.sessions.metadata(thread_id)
        rolled = False
        if (
            usage >= self.settings.rollover_utilization_ratio
            and meta.get("segment_state") == "READY"
        ):
            rolled = await self.sessions.switch_segment(
                thread_id,
                overlap_turns=self.settings.overlap_turns,
                lock_token=self.lock_token(thread_id),
            )
            if rolled:
                # Reload the committed window. This includes EVERY post-freeze
                # message; two-turn overlap is merely an additional prefix.
                proposed = [*await self.working_messages(thread_id), user_message]
                meta = await self.sessions.metadata(thread_id)
                capsule = self._capsule(meta)
                extras = [dynamic_context, capsule, retrieval]
                logger.info(
                    "SEGMENT_SWITCHED thread_id=%s freeze_seq=%s switch_seq=%s revision=%s",
                    thread_id,
                    meta.get("last_freeze_seq"),
                    meta.get("last_switch_seq"),
                    meta.get("active_capsule_revision"),
                )
        if not prompt_fits(proposed, extras, budget=budget, settings=self.settings):
            # Query-specific excerpts may be postponed; canonical state and the
            # current working history cannot be silently removed to make it fit.
            retrieval = ""
            extras = [dynamic_context, capsule]
        if not prompt_fits(proposed, extras, budget=budget, settings=self.settings):
            raise ConversationContinuityUnavailable(
                "continuity_replacement_not_ready_or_current_turn_too_large; history_preserved"
            )
        return PreparedConversation(proposed, capsule, retrieval, rolled, budget)

    async def _topology_refs(self, records):
        if not self.topology or not self.topology.ready:
            return []
        refs = []
        for record in records:
            found = await self.topology.find_host_references(record.content)
            for reference in found.get("references", []):
                selector = reference.get("reference", reference.get("text", ""))
                if not selector:
                    continue
                resolved = await self.topology.resolve_host_identity(selector)
                if resolved.get("status") != "verified":
                    continue
                names = {"name": resolved["canonical_name"]}
                hardware = resolved.get("identity", {})
                if hardware.get("product_uuid"):
                    names["product_uuid"] = hardware["product_uuid"]
                if hardware.get("serial"):
                    names["serial"] = hardware["serial"]
                refs.append(
                    TopologyReference(
                        reference=selector,
                        entity_kind="host"
                        if resolved.get("asset_id")
                        else "monitoring_target",
                        graph_generation=resolved["generation"],
                        asset_id=resolved.get("asset_id", ""),
                        locators=names,
                        message_refs=[message_reference(record)],
                    )
                )
        return refs

    async def _queue_projection(self, store, passport, *, kind):
        if not self.outbox:
            await store._project(passport)
            return
        identity = getattr(passport, "chunk_id", passport.session_id)
        job = OutboxJob(
            job_id=f"passport-index:{kind}:{identity}:{passport.revision}:{store._descriptor().index_suffix}",
            kind="passport_index",
            payload={"schema_version": "v2", "kind": kind, "identity": identity},
        )
        async with self.sessions.redis.pipeline(transaction=True) as pipe:
            self.outbox.enqueue(pipe, job)
            await pipe.execute()

    async def process_passport_index(self, payload):
        if payload.get("schema_version") != "v2":
            return
        store = (
            self.store if payload["kind"] == "segment" else self.session_passport_store
        )
        passport = await store.get(payload["identity"])
        if passport and not await store._project(passport):
            raise RuntimeError("passport_search_projection_unavailable")

    async def _refresh_state(self, identity, *, closed=False):
        chunks = await self.store.session_chunks(
            identity.tenant_id, identity.user_id, identity.session_id
        )
        if not chunks:
            return None
        previous = (
            await self.session_passport_store.get(identity.session_id)
            if self.session_passport_store
            else None
        )
        meta = await self.sessions.metadata(chunks[0].thread_id)
        state = reduce_passports(
            chunks, previous, closed=closed or meta.get("state") == "ended"
        )
        if self.session_passport_store:
            state = await self.session_passport_store.upsert(state)
        return state

    async def process_segment_archive(self, payload):
        if payload.get("schema_version") != "v2":
            logger.info("LEGACY_CONVERSATION_JOB_RETIRED")
            return
        thread_id = payload["thread_id"]
        meta = await self.sessions.metadata(thread_id)
        if meta.get("epoch", "") != payload.get("epoch", ""):
            return
        identity = session_identity(thread_id, meta)
        seq_from, seq_to, chunk_no = (
            int(payload[k]) for k in ("message_seq_from", "message_seq_to", "chunk_no")
        )
        if int(meta.get("archived_seq_to", 0)) < seq_from - 1:
            raise RuntimeError("previous_segment_archive_pending")
        records = await self.sessions.load_records(thread_id, seq_from - 1, seq_to - 1)
        if not records or [r.seq for r in records] != list(range(seq_from, seq_to + 1)):
            raise RuntimeError("frozen_segment_source_range_incomplete")
        chunk_id = f"{identity.session_id}:{chunk_no:04d}"
        if payload["chunk_id"] != chunk_id:
            raise RuntimeError("segment_archive_identity_mismatch")
        existing = await self.store.get(chunk_id)
        previous = (
            await self.session_passport_store.get(identity.session_id)
            if self.session_passport_store
            else None
        )
        # A retry must see only the earlier prefix, not its own provisional events.
        if previous and any(
            s["chunk_id"] == chunk_id for s in previous.source_segments
        ):
            prefix = [
                p
                for p in await self.store.session_chunks(
                    identity.tenant_id, identity.user_id, identity.session_id
                )
                if p.chunk_no < chunk_no
            ]
            previous = reduce_passports(prefix) if prefix else None
        if existing and existing.content_hash != transcript_content_hash(records):
            raise RuntimeError("existing_segment_source_hash_conflict")
        if existing and existing.archive_status == "complete":
            passport = existing
        else:
            if isinstance(self.summarizer, SegmentSummarizer):
                summary, origin, status = await self.summarizer.summarize(
                    records, previous
                )
            else:
                summary, origin, status = await self.summarizer.summarize(records)
            passport = build_passport(
                records=records,
                tenant_id=identity.tenant_id,
                user_id=identity.user_id,
                session_id=identity.session_id,
                thread_id=thread_id,
                chunk_no=chunk_no,
                close_reason=payload["reason"],
                summary=summary,
                summary_origin=origin,
                archive_status=status,
                previous=previous,
                topology_refs=await self._topology_refs(records),
            )
            passport = await self.store.upsert(passport, records)
        archived_to = int(meta.get("archived_seq_to", 0))
        if archived_to < seq_to:
            committed = await self.sessions.commit_segment_archive(
                thread_id,
                expected_archived_seq_to=seq_from - 1,
                message_seq_to=seq_to,
                chunk_no=chunk_no,
                chunk_id=chunk_id,
                epoch=payload.get("epoch", ""),
            )
            if not committed:
                refreshed = await self.sessions.metadata(thread_id)
                if int(refreshed.get("archived_seq_to", 0)) < seq_to:
                    raise RuntimeError("segment_archive_cursor_cas_failed")
        state = await self._refresh_state(identity)
        if state and state.archive_status == "complete":
            capsule = state.continuity_capsule(
                self.settings.continuity.max_prompt_tokens,
                self.settings.chars_per_token,
            )
            await self.sessions.ready_segment(
                thread_id,
                chunk_id=chunk_id,
                capsule=capsule,
                revision=state.revision,
                epoch=payload.get("epoch", ""),
            )
            logger.info(
                "SEGMENT_PASSPORT_READY chunk_id=%s revision=%s seq_to=%s",
                chunk_id,
                state.revision,
                seq_to,
            )
        await self._queue_projection(self.store, passport, kind="segment")
        if state and self.session_passport_store:
            await self._queue_projection(
                self.session_passport_store, state, kind="session"
            )
        if passport.archive_status != "complete":
            raise RuntimeError("segment_extraction_retry_pending")

    async def archive_open_segment(self, thread_id, *, reason):
        """Synchronous fallback uses the same frozen-range processor."""
        meta = await self.sessions.metadata(thread_id)
        pending = json.loads(meta.get("freeze_job", "{}"))
        if not pending:
            records = await self.sessions.load_records(
                thread_id, int(meta.get("archived_seq_to", 0)), -1
            )
            if not records:
                return None
            identity = session_identity(thread_id, meta)
            chunk_no = int(meta.get("next_chunk_no", 1))
            pending = {
                "schema_version": "v2",
                "epoch": meta.get("epoch", ""),
                "thread_id": thread_id,
                "chunk_no": chunk_no,
                "chunk_id": f"{identity.session_id}:{chunk_no:04d}",
                "message_seq_from": records[0].seq,
                "message_seq_to": records[-1].seq,
                "reason": reason,
            }
            await self.sessions.redis.hset(
                self.sessions._meta_key(thread_id),
                mapping={
                    "segment_state": "FREEZING",
                    "freeze_job": json.dumps(pending),
                },
            )
        await self.process_segment_archive(pending)
        return await self.store.get(pending["chunk_id"])

    async def process_session_finalize(self, payload):
        """Seal-based finalization reuses segment extraction and the reducer."""
        if payload.get("schema_version") != "v2":
            return
        thread_id = payload["thread_id"]
        meta = await self.sessions.metadata(thread_id)
        if meta.get("epoch", "") != payload.get("epoch", ""):
            return
        sealed_to = int(payload["message_seq_to"])
        pending = json.loads(meta.get("freeze_job", "{}"))
        if pending and int(meta.get("archived_seq_to", 0)) < pending["message_seq_to"]:
            raise RuntimeError("session_finalization_waiting_for_frozen_segment")
        archived = int(meta.get("archived_seq_to", 0))
        if archived < sealed_to:
            identity = session_identity(thread_id, meta)
            chunk_no = int(meta.get("next_chunk_no", 1))
            await self.process_segment_archive(
                {
                    "schema_version": "v2",
                    "epoch": payload.get("epoch", ""),
                    "thread_id": thread_id,
                    "chunk_no": chunk_no,
                    "chunk_id": f"{identity.session_id}:{chunk_no:04d}",
                    "message_seq_from": archived + 1,
                    "message_seq_to": sealed_to,
                    "reason": payload["reason"],
                }
            )
        identity = session_identity(thread_id, meta)
        current_meta = await self.sessions.metadata(thread_id)
        closed = (
            current_meta.get("state") == "ended"
            and int(current_meta.get("sealed_seq_to", 0)) == sealed_to
        )
        state = await self._refresh_state(identity, closed=closed)
        if not state:
            return
        if (
            closed
            and self.settings.session_passport.enabled
            and isinstance(self.summarizer, SegmentSummarizer)
        ):
            try:
                summary, origin, status = await self.summarizer.summarize_session(state)
                state.title, state.summary, state.summary_origin = (
                    summary.title,
                    summary.summary,
                    origin,
                )
                if status != "complete":
                    logger.warning(
                        "SESSION_NARRATIVE_UNAVAILABLE source_ledger_complete=%s",
                        state.archive_status == "complete",
                    )
                await self.session_passport_store.upsert(state)
            except Exception:
                logger.exception("SESSION_NARRATIVE_UNAVAILABLE")
        await self.sessions.redis.hset(
            self.sessions._meta_key(thread_id),
            mapping={
                "finalization_status": state.archive_status,
                "ledger_revision": str(state.revision),
            },
        )
        await self._queue_projection(self.session_passport_store, state, kind="session")
        logger.info(
            "SESSION_PASSPORT_FINALIZED session_id=%s revision=%s status=%s",
            identity.session_id,
            state.revision,
            state.archive_status,
        )

    async def close_inactive_sessions(self):
        candidates = await self.sessions.inactive_active_threads()
        closed = 0
        for item in candidates:
            try:
                closed += bool(
                    await self.close_session(
                        item["conversation_id"],
                        expected_thread_id=item["thread_id"],
                        reason="inactivity",
                    )
                )
            except SessionLifecycleRace:
                continue
        return {
            "inactive_candidates": len(candidates),
            "inactive_closed": closed,
            "inactive_skipped": len(candidates) - closed,
        }

    async def _automatic_retrieval(self, *, user_text, identity):
        if self.settings.automatic_retrieval_k <= 0:
            return ""
        if not await self.store.session_chunks(
            identity.tenant_id, identity.user_id, identity.session_id
        ):
            return ""
        try:
            items = await self.store.search(
                user_text,
                tenant_id=identity.tenant_id,
                user_id=identity.user_id,
                session_id=identity.session_id,
                conversation_id=identity.conversation_id,
                limit=self.settings.automatic_retrieval_k,
            )
        except Exception:
            logger.exception("CONVERSATION_RETRIEVAL_UNAVAILABLE")
            return ""
        if not items:
            return ""
        excerpts = []
        max_tokens = self.settings.continuity.max_raw_excerpt_tokens
        max_tokens -= min(1024, max_tokens // 2)  # Leave space for navigation headers.
        precise = bool(
            re.search(
                r"(?i)continue|earlier|why|decision|command|error|sha|продолж|ранее|почему|решен|команд|ошиб",
                user_text,
            )
        )
        if self.settings.continuity.automatic_raw_excerpts:
            for item in items:
                if (
                    item.archive_status != "complete"
                    or precise
                    or any(
                        literal.casefold() in user_text.casefold()
                        for literal in item.exact_literals
                    )
                ):
                    refs = [ref for e in item.events for ref in e.message_refs]
                    seqs = list(dict.fromkeys(ref.seq for ref in refs)) or [
                        item.message_seq_from
                    ]
                    for seq in seqs:
                        try:
                            page = await self.sessions.read_message_page(
                                item.thread_id,
                                from_seq=seq,
                                to_seq=seq,
                                max_tokens=max_tokens,
                                chars_per_token=self.settings.chars_per_token,
                                source_hash=item.content_hash,
                            )
                        except ValueError:
                            break
                        excerpts.append(page)
                        used = (
                            len(json.dumps(page, ensure_ascii=False))
                            / self.settings.chars_per_token
                        )
                        max_tokens -= int(used)
                        if max_tokens < 512:
                            break
                if max_tokens < 512:
                    break
        await self.sessions.redis.hset(
            self.sessions._meta_key(
                identity.conversation_id + ":" + identity.session_id
            ),
            mapping={
                "retrieved_segments": str(len(items)),
                "raw_excerpt_pages": str(len(excerpts)),
            },
        )
        logger.info(
            "SEGMENT_RETRIEVAL session_id=%s segments=%s excerpts=%s",
            identity.session_id,
            len(items),
            len(excerpts),
        )
        response = {
            "schema": "conversation-retrieval/v2",
            "passports": [],
            "source_excerpts": [],
            "derived_context": True,
            "complete": False,
        }
        maximum = (
            self.settings.continuity.max_raw_excerpt_tokens
            * self.settings.chars_per_token
        )
        for item in items:
            row = {
                "chunk_id": item.chunk_id,
                "title": item.title[:120],
                "summary": item.summary[:512],
                "summary_preview": len(item.summary) > 512,
                "message_range": [item.message_seq_from, item.message_seq_to],
                "content_hash": item.content_hash,
                "archive_status": item.archive_status,
            }
            response["passports"].append(row)
            if len(json.dumps(response, ensure_ascii=False)) > maximum:
                response["passports"].pop()
                break
        for excerpt in excerpts:
            response["source_excerpts"].append(excerpt)
            if len(json.dumps(response, ensure_ascii=False)) > maximum:
                response["source_excerpts"].pop()
                break
        response["complete"] = (
            len(response["passports"]) == len(items)
            and len(response["source_excerpts"]) == len(excerpts)
            and all(e["complete"] for e in excerpts)
        )
        return json.dumps(response, ensure_ascii=False, sort_keys=True)

    async def working_messages(self, thread_id):
        """Rebuild the committed window; an unready freeze never advances this cursor."""
        meta = await self.sessions.metadata(thread_id)
        start = max(1, int(meta.get("window_start_seq", 1)))
        records = await self.sessions.load_records(thread_id, start - 1, -1)
        return [
            AIMessage(content=row.content, id=row.id)
            if row.role == "assistant"
            else HumanMessage(content=row.content, id=row.id)
            for row in records
        ]
