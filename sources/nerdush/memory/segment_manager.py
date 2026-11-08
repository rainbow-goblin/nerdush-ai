"""One source journal, background segment extraction and independent hot history."""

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

from nerdush.images import image_metadata
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from nerdush.context_budget import (
    InputBudget, ModelInputBudgetExceeded, estimate_tokens,
    input_budget_utilization, messages_tokens, prompt_fits,
)
from .conversation_segments import (
    SegmentSummarizer,
    SummaryBase,
    TopologyReference,
    build_passport,
    message_reference,
    reduce_passports,
    transcript_content_hash,
)
from .outbox import OutboxJob, PersistenceJobDeferred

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
            # Old active windows have no v3 manifest. Begin a new session;
            # old summaries/passports are not reinterpreted or migrated.
            if meta.get("schema_version") != "v3":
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
        if not candidate or candidate.get("schema_version") != "v3":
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
            if not candidate or candidate.get("schema_version") != "v3":
                return False
            current = await self.sessions.current_thread(conversation_id)
            if current and current != candidate["thread_id"]:
                await self.close_session(
                    conversation_id, expected_thread_id=current, reason="new_session"
                )
            # Resuming a session restores its committed hot window, including
            # segments archived since its last switch. The latest reducer may
            # cover much more source and must not silently evict that raw tail.
            self._capsule(candidate)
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

    def _tokens(self, messages):
        """Use the shared estimate for both archive and hot-history targets."""
        return messages_tokens(
            messages, chars_per_token=self.settings.chars_per_token,
            per_message_overhead_tokens=self.settings.per_message_overhead_tokens,
        )

    def _segment_end(self, records, *, force=False):
        """Close at a complete turn; a single large turn remains indivisible."""
        used, last_complete = 0, None
        for row in records:
            used += estimate_tokens(row.content, chars_per_token=self.settings.chars_per_token)
            used += self.settings.per_message_overhead_tokens
            if row.role == "assistant":
                last_complete = row.seq
                if used >= self.settings.segment_target_tokens:
                    return row.seq
        return last_complete if force else None

    async def queue_completed_turn(self, thread_id, *, force=False):
        """Best-effort scheduling only: this path never invokes a model or worker.

        Run after persistence and again on preparation to recover a crash between
        the source commit and enqueue. The immutable journal is authoritative;
        scheduling failure cannot invalidate an already committed user answer.
        """
        if self.outbox is None:
            return None
        try:
            meta = await self.sessions.metadata(thread_id)
            if meta.get("state") != "active":
                return None
            if meta.get("segment_state") == "READY":
                await self.sessions.queue_segment_archive(
                    thread_id, reason="context_budget", outbox=self.outbox,
                    to_seq=int(meta.get("archived_seq_to", 0)),
                    lock_token=self.lock_token(thread_id),
                )
                meta = await self.sessions.metadata(thread_id)
            if meta.get("freeze_job"):
                await self._recover_frozen(meta)
                return None
            records = await self.sessions.load_records(
                thread_id, int(meta.get("archived_seq_to", 0)), -1
            )
            end = self._segment_end(records, force=force)
            if end is None:
                return None
            payload = await self.sessions.queue_segment_archive(
                thread_id, reason="context_budget", outbox=self.outbox, to_seq=end,
                lock_token=self.lock_token(thread_id),
            )
            if payload:
                logger.info("SEGMENT_ARCHIVE_QUEUED chunk_id=%s seq_from=%s seq_to=%s",
                            payload["chunk_id"], payload["message_seq_from"], payload["message_seq_to"])
            return payload
        except Exception:
            logger.exception("SEGMENT_ARCHIVE_SCHEDULING_FAILED thread_id=%s", thread_id)
            return None

    async def _evict_ready_prefix(self, thread_id, *, meta, proposed, dynamic_context, budget):
        """Reduce a complete source prefix without waiting for background work.

        Several archived segments remain raw in the hot window. Select the
        oldest prepared boundary that reaches the soft target and fits the
        actual model; never put future raw-tail events into the replacement.
        """
        identity = session_identity(thread_id, meta)
        chunks = await self.store.session_chunks(
            identity.tenant_id, identity.user_id, identity.session_id
        )
        records = await self.sessions.load_records(
            thread_id, int(meta.get("window_start_seq", 1)) - 1, -1
        )
        by_id = {row.id: row.seq for row in records}
        prefix, best = [], None
        old_cost = self._tokens(proposed) + estimate_tokens(
            self._capsule(meta), chars_per_token=self.settings.chars_per_token
        )
        best_cost = old_cost
        for chunk in chunks:
            if (chunk.chunk_no != len(prefix) + 1
                    or chunk.message_seq_from != (prefix[-1].message_seq_to + 1 if prefix else 1)
                    or chunk.archive_status != "complete"
                    or chunk.message_seq_to > int(meta.get("archived_seq_to", 0))):
                break
            prefix.append(chunk)
            start = max(1, chunk.message_seq_to - 2 * self.settings.overlap_turns + 1)
            if start <= int(meta.get("window_start_seq", 1)):
                continue
            tail = [message for message in proposed
                    if message.id not in by_id or by_id[message.id] >= start]
            state = await asyncio.to_thread(reduce_passports, list(prefix))
            # This is the existing prompt projection's revision, independent of
            # the latest full-session reducer revision retained in its store.
            state.revision = int(meta.get("active_capsule_revision", 0)) + 1
            try:
                capsule = state.continuity_capsule(
                    self.settings.continuity.max_prompt_tokens, self.settings.chars_per_token
                )
            except ValueError:
                logger.warning("SEGMENT_CAPSULE_DEFERRED chunk_id=%s", chunk.chunk_id, exc_info=True)
                continue
            cost = self._tokens(tail) + estimate_tokens(
                capsule, chars_per_token=self.settings.chars_per_token
            )
            if cost >= old_cost:
                continue
            fits = prompt_fits(tail, [dynamic_context, capsule], budget=budget, settings=self.settings)
            if cost < best_cost:
                best, best_cost = (chunk, capsule, state.revision), cost
            if fits and self._tokens(tail) <= self.settings.hot_history_target_tokens:
                best = (chunk, capsule, state.revision)
                break
        if best is None:
            return False
        chunk, capsule, revision = best
        moved = await self.sessions.switch_segment(
            thread_id, message_seq_to=chunk.message_seq_to, chunk_no=chunk.chunk_no,
            capsule=capsule, revision=revision, epoch=meta.get("epoch", ""),
            expected_window_start_seq=int(meta.get("window_start_seq", 1)),
            overlap_turns=self.settings.overlap_turns, lock_token=self.lock_token(thread_id),
        )
        if moved:
            logger.info("SEGMENT_SWITCHED thread_id=%s prefix_seq=%s revision=%s",
                        thread_id, chunk.message_seq_to, revision)
        return moved

    async def prepare(
        self, thread_id, user_text, *, current_messages, dynamic_context, budget, user_metadata=None
    ):
        """Prepare an answer without awaiting archival extraction or readiness."""
        meta = await self.sessions.metadata(thread_id)
        capsule = self._capsule(meta)
        user_message = HumanMessage(content=user_text, additional_kwargs=user_metadata or {})
        proposed = [*current_messages, user_message]
        rolled = False
        pressure = not prompt_fits(proposed, [dynamic_context, capsule], budget=budget, settings=self.settings)
        # A smaller model can need an under-target source range prepared. Queue
        # that existing history for a later retry; never await its extraction.
        await self.queue_completed_turn(thread_id, force=pressure)
        if (self._tokens(proposed) > self.settings.hot_history_target_tokens
                or pressure):
            try:
                rolled = await self._evict_ready_prefix(
                    thread_id, meta=meta, proposed=proposed,
                    dynamic_context=dynamic_context, budget=budget,
                )
            except Exception:
                # An unavailable archive/reducer is optional while the raw
                # source still fits. Integrity of an installed capsule is not.
                logger.exception("SEGMENT_EVICTION_DEFERRED thread_id=%s", thread_id)
            if rolled:
                proposed = [*await self.working_messages(thread_id), user_message]
                meta = await self.sessions.metadata(thread_id)
                capsule = self._capsule(meta)
        if not prompt_fits(proposed, [dynamic_context, capsule], budget=budget, settings=self.settings):
            # Use the existing model-budget diagnostic, never a background
            # state such as FREEZING as a reason to reject an interactive turn.
            raise ModelInputBudgetExceeded("conversation input exceeds the selected model window; history_preserved")
        retrieval = ""
        try:
            retrieval = await self._automatic_retrieval(
                user_text=user_text, identity=session_identity(thread_id, meta),
                before_seq=int(meta.get("window_start_seq", 1)),
            )
        except Exception:
            logger.exception("SEGMENT_RETRIEVAL_UNAVAILABLE thread_id=%s", thread_id)
        if not prompt_fits(proposed, [dynamic_context, capsule, retrieval], budget=budget, settings=self.settings):
            retrieval = ""
        usage = input_budget_utilization(
            proposed, [dynamic_context, capsule, retrieval], budget=budget, settings=self.settings
        )
        await self.sessions.redis.hset(
            self.sessions._meta_key(thread_id), mapping={
                "effective_input_budget": str(budget.effective_input_budget),
                "input_utilization_ratio": str(usage),
            },
        )
        return PreparedConversation(proposed, capsule, retrieval, rolled, budget)

    async def _topology_refs(self, records):
        refs = []
        from nerdush.topology2.identity import EntityReference
        topology_ready = self.topology is not None and self.topology.ready
        for record in records:
            for token, generation in record.entity_references.items():
                exact = EntityReference.parse(token)
                refs.append(TopologyReference(reference=token, entity_kind=exact.kind,
                    graph_generation=generation, entity_reference=exact.as_dict(),
                    locators=record.entity_locators.get(token, {}),
                    message_refs=[message_reference(record)]))
            # This recognizes an explicit wire format, not entity meaning in
            # free prose. The source transcript retains the original evidence.
            import re
            for token in dict.fromkeys(re.findall(r"(?<![\w])entity:v1:[A-Za-z0-9_-]+", record.content)):
                try:
                    exact = EntityReference.parse(token)
                except ValueError:
                    continue
                if token not in record.entity_references:
                    refs.append(TopologyReference(reference=token, entity_kind=exact.kind,
                        graph_generation=exact.generation or "", entity_reference=exact.as_dict(),
                        message_refs=[message_reference(record)]))
            if record.entity_references or not topology_ready:
                continue
            found = await self.topology.find_host_references(record.content)
            for reference in found.get("references", []):
                selector = reference.get("reference", reference.get("text", ""))
                if not selector:
                    continue
                # A name in old prose is a locator, not proof of which machine
                # existed then. Do not acquire today's hardware for that prose.
                refs.append(
                    TopologyReference(
                        reference=selector,
                        entity_kind="host",
                        graph_generation="",
                        locators={"name": selector},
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
            payload={"schema_version": "v3", "kind": kind, "identity": identity},
        )
        async with self.sessions.redis.pipeline(transaction=True) as pipe:
            self.outbox.enqueue(pipe, job)
            await pipe.execute()

    async def process_passport_index(self, payload):
        if payload.get("schema_version") != "v3":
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
        state = await asyncio.to_thread(
            reduce_passports, chunks, previous,
            closed=closed or (
                meta.get("state") == "ended"
                and chunks[-1].message_seq_to >= int(meta.get("sealed_seq_to", 0))
            ),
        )
        if self.session_passport_store:
            state = await self.session_passport_store.upsert(state)
        return state

    async def _recover_frozen(self, meta):
        if self.outbox and meta.get("freeze_job"):
            payload = json.loads(meta["freeze_job"])
            await self.outbox.recover_dead(OutboxJob(job_id="segment-archive:" + payload["chunk_id"],
                kind="segment_archive", payload=payload))

    async def recover_stalled_archives(self):
        """Recover legacy frozen archives/finalizers once on startup, not extraction retries."""
        if not self.outbox:
            return 0
        recovered = 0
        async for stream_id, job in self.outbox.dead_jobs():
            payload = job.payload
            if job.kind not in {"segment_archive", "session_finalize"} or payload.get("schema_version") != "v3":
                continue
            meta = await self.sessions.metadata(payload.get("thread_id", ""))
            if not meta or meta.get("epoch", "") != payload.get("epoch", ""):
                continue
            if job.kind == "segment_archive":
                expected = json.loads(meta.get("freeze_job", "null"))
                if expected != payload or job.job_id != "segment-archive:" + payload.get("chunk_id", ""):
                    continue
            else:
                expected_id = "session-finalize:" + self.sessions._request_digest(
                    payload.get("thread_id", ""), str(payload.get("message_seq_to", "")))
                if (meta.get("state") != "ended" or meta.get("sealed_seq_to") != str(payload.get("message_seq_to"))
                        or job.job_id != expected_id):
                    continue
            recovered += await self.outbox.recover_dead(job, stream_id=stream_id)
        return recovered

    async def process_segment_extract(self, payload):
        """Retry derived extraction independently of the durable archive cursor."""
        await self.process_segment_archive(payload, extraction_only=True)

    async def process_segment_archive(self, payload, *, extraction_only=False):
        if payload.get("schema_version") != "v3":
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
            raise PersistenceJobDeferred("previous_segment_archive_pending")
        records = await self.sessions.load_records(thread_id, seq_from - 1, seq_to - 1)
        if not records or [r.seq for r in records] != list(range(seq_from, seq_to + 1)):
            raise RuntimeError("frozen_segment_source_range_incomplete")
        chunk_id = f"{identity.session_id}:{chunk_no:04d}"
        if payload["chunk_id"] != chunk_id:
            raise RuntimeError("segment_archive_identity_mismatch")
        existing = await self.store.get(chunk_id)
        # Only complete earlier passports have immutable event IDs. Provisional
        # events can change during repair and must not become correction targets
        # in later segments. A retry never sees its own or a future segment.
        prefix = []
        for prior in await self.store.session_chunks(identity.tenant_id, identity.user_id, identity.session_id):
            if prior.chunk_no >= chunk_no or prior.archive_status != "complete":
                break
            prefix.append(prior)
        previous = reduce_passports(prefix) if prefix else None
        if existing and existing.content_hash != transcript_content_hash(records):
            raise RuntimeError("existing_segment_source_hash_conflict")
        if existing and existing.archive_status == "complete":
            passport = existing
        else:
            try:
                if isinstance(self.summarizer, SegmentSummarizer):
                    summary, origin, status = await self.summarizer.summarize(records, previous)
                else:
                    summary, origin, status = await self.summarizer.summarize(records)
            except Exception as exc:
                logger.exception("SEGMENT_EXTRACTION_FAILED chunk_id=%s seq_from=%s seq_to=%s",
                                 chunk_id, seq_from, seq_to)
                summary = SummaryBase(title=self.settings.segment_summary.fallback_title,
                                      summary=self.settings.segment_summary.fallback_summary)
                summary._extraction_errors = ["extractor_exception:" + type(exc).__name__]
                origin, status = "deterministic_fallback", "summary_unavailable"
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
        state = await self._refresh_state(identity)
        archived_to = int(meta.get("archived_seq_to", 0))
        if not state:
            raise RuntimeError("segment_reducer_state_unavailable")
        await self.sessions.record_passport_status(thread_id, revision=state.revision,
            status=state.archive_status, covered_seq_to=state.message_seq_to, epoch=payload.get("epoch", ""))
        if passport.archive_status != "complete":
            logger.warning("SEGMENT_EXTRACTION_INCOMPLETE chunk_id=%s seq_from=%s seq_to=%s "
                           "status=%s errors=%s extraction_only=%s", chunk_id, seq_from, seq_to,
                           passport.archive_status, passport.extraction_errors, extraction_only)
            if extraction_only:
                raise RuntimeError("segment_extraction_retry_pending:" + passport.archive_status + ":" +
                                   ",".join(sorted(set(passport.extraction_errors))))
            if self.outbox:
                async with self.sessions.redis.pipeline(transaction=True) as pipe:
                    self.outbox.enqueue(pipe, OutboxJob(job_id="segment-extract:" + chunk_id,
                        kind="segment_extract", payload=payload))
                    await pipe.execute()
        # A duplicate delivery for an already committed prefix must not fail
        # because a later, independently scheduled segment is still partial.
        # Cursor progress requires durable source coverage, independently of
        # derived passport readiness. Prompt eviction still requires completeness.
        if not extraction_only and archived_to < seq_to:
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
        if not extraction_only:
            await self.sessions.ready_segment(
                thread_id, chunk_id=chunk_id, revision=state.revision,
                epoch=payload.get("epoch", ""), passport_status=state.archive_status,
            )
        logger.info("SEGMENT_ARCHIVE_COMMITTED chunk_id=%s revision=%s seq_to=%s passport_status=%s",
                    chunk_id, state.revision, seq_to, passport.archive_status)
        if passport.archive_status == "complete":
            logger.info("SEGMENT_PASSPORT_READY chunk_id=%s revision=%s seq_to=%s",
                        chunk_id, state.revision, seq_to)
        # Drain a delayed tail in bounded whole-turn segments through the same
        # outbox, without tying the next segment to a prompt-window switch.
        await self.queue_completed_turn(thread_id)
        await self._queue_projection(self.store, passport, kind="segment")
        if state and self.session_passport_store:
            await self._queue_projection(
                self.session_passport_store, state, kind="session"
            )

    async def process_session_finalize(self, payload):
        """Seal-based finalization reuses segment extraction and the reducer."""
        if payload.get("schema_version") != "v3":
            return
        thread_id = payload["thread_id"]
        meta = await self.sessions.metadata(thread_id)
        if meta.get("epoch", "") != payload.get("epoch", ""):
            return
        sealed_to = int(payload["message_seq_to"])
        pending = json.loads(meta.get("freeze_job", "{}"))
        if pending and int(meta.get("archived_seq_to", 0)) < pending["message_seq_to"]:
            await self._recover_frozen(meta)
            raise PersistenceJobDeferred("session_finalization_waiting_for_frozen_segment")
        archived = int(meta.get("archived_seq_to", 0))
        while archived < sealed_to:
            identity = session_identity(thread_id, meta)
            records = await self.sessions.load_records(thread_id, archived, sealed_to - 1)
            end = self._segment_end(records, force=True)
            if end is None:
                raise RuntimeError("sealed_session_has_no_complete_turn")
            chunk_no = int(meta.get("next_chunk_no", 1))
            await self.process_segment_archive(
                {
                    "schema_version": "v3",
                    "epoch": payload.get("epoch", ""),
                    "thread_id": thread_id,
                    "chunk_no": chunk_no,
                    "chunk_id": f"{identity.session_id}:{chunk_no:04d}",
                    "message_seq_from": archived + 1,
                    "message_seq_to": end,
                    "reason": payload["reason"],
                }
            )
            meta = await self.sessions.metadata(thread_id)
            advanced = int(meta.get("archived_seq_to", 0))
            if meta.get("epoch", "") != payload.get("epoch", ""):
                return
            if advanced <= archived:
                raise RuntimeError("session_finalization_archive_not_progressing")
            archived = advanced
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
                state = await self.session_passport_store.upsert(state)
            except Exception:
                logger.exception("SESSION_NARRATIVE_UNAVAILABLE")
        await self.sessions.record_passport_status(thread_id, revision=state.revision,
            status=state.archive_status, covered_seq_to=state.message_seq_to, epoch=payload.get("epoch", ""))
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

    async def _automatic_retrieval(self, *, user_text, identity, before_seq=None):
        if self.settings.automatic_retrieval_k <= 0 or before_seq == 1:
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
                limit=(self.settings.retrieval_candidate_k if before_seq is not None
                       else self.settings.automatic_retrieval_k),
            )
        except Exception:
            logger.exception("CONVERSATION_RETRIEVAL_UNAVAILABLE")
            return ""
        if before_seq is not None:
            items = [item for item in items if item.message_seq_from < before_seq]
            items = items[:self.settings.automatic_retrieval_k]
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
                        if before_seq is not None and seq >= before_seq:
                            continue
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
            else HumanMessage(content=row.content, id=row.id, additional_kwargs=image_metadata(row.images))
            for row in records
        ]
