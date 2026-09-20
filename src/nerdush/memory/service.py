"""Scoped memory service with explicitly wired archive retrieval; no transport sends."""

import asyncio
from datetime import datetime, timezone
import logging

from nerdush.contracts.acquisition import ArtifactPart, ArtifactRead
from nerdush.contracts.base import JsonObject, unique
from nerdush.contracts.identity import ArtifactRef, Scope
from nerdush.contracts.memory_runtime import CommitContext, ConversationArchive, MemoryJob, MemoryPolicy, SegmentBudget, dynamics
from nerdush.contracts.outcome import ValidationResult
from nerdush.contracts.persistence import DeliveryState, TurnCommit
from .store import MemoryConflict, MemoryStore


class MemoryService:
    def __init__(self, store: MemoryStore, *, artifacts, archive_search=None, clock=lambda: datetime.now(timezone.utc)):
        self.store, self.artifacts, self.clock = store, artifacts, clock
        self.policy = MemoryPolicy.model_validate(store.policy)
        self.archive_search = archive_search

    async def open(self, scope):
        return await asyncio.to_thread(self.store.open, Scope.model_validate(scope))

    async def load(self, scope):
        return await asyncio.to_thread(self.store.load, Scope.model_validate(scope))

    async def committed(self, scope, request_key):
        """Transport recovery lookup BEFORE routing/re-executing a redelivered request."""
        return await asyncio.to_thread(self.store.record, Scope.model_validate(scope), request_key)

    async def commit(self, turn, *, context):
        turn, context = TurnCommit.model_validate(turn), CommitContext.model_validate(context)
        scope = turn.input.scope
        old = await self.committed(scope, turn.input.request_key)
        if old is not None:
            if (old.commit, old.context) != (turn, context):
                raise MemoryConflict("memory_request_key_conflict")
            return old.receipt
        if (context.intent.turn_id, context.intent.input_digest) != (turn.input.turn_id, turn.input.fingerprint()):
            raise ValueError("memory_intent_binding_mismatch")
        audit = context.validation_audit
        if audit is None or audit.scope != scope or audit.schema_ref != "nerdush.answer-validation-audit/v1":
            raise ValueError("memory_validation_audit_required")
        stored = await self.artifacts.read(scope, audit)
        value = stored.unpack()
        verdict = ValidationResult.model_validate_json(JsonObject.from_value("verdict/v1", value["verdict"]).encoded)
        if verdict != turn.outcome.validation:
            raise ValueError("memory_validation_audit_mismatch")
        for ref in tuple(dict.fromkeys(turn.outcome.draft.attachments + turn.outcome.draft.evidence_refs)):
            await self.artifacts.read(scope, ref)
        # No awaited external operation occurs inside the Redis transaction. A
        # cancelled caller can query/replay the same commit if the thread finished.
        return await asyncio.to_thread(self.store.commit, turn, context, self.clock())

    async def prepare_segment(self, budget: SegmentBudget, *, operation_key):
        budget = SegmentBudget.model_validate(budget)
        if budget.measured_input_tokens >= budget.input_budget_tokens * self.policy.rollover_utilization:
            return await self.rollover(budget.scope, expected=budget.snapshot_digest, operation_key=operation_key)
        snapshot = await self.load(budget.scope)
        if snapshot.fingerprint() != budget.snapshot_digest or dynamics(snapshot).closed:
            raise MemoryConflict("memory_budget_snapshot_conflict")
        return snapshot

    async def rollover(self, scope, *, expected, operation_key):
        """Explicit boundary; caller must remeasure the NEW candidate request."""
        return await asyncio.to_thread(self.store.transition, Scope.model_validate(scope), expected,
                                       operation_key, self.clock())

    async def close(self, scope, *, expected, operation_key):
        return await asyncio.to_thread(self.store.transition, Scope.model_validate(scope), expected,
                                       operation_key, self.clock(), close=True)

    async def recall(self, scope, *, expected, references):
        references = tuple(ArtifactRef.model_validate(r) for r in references)
        unique(tuple(r.artifact_id for r in references), "recalled archives")
        return await asyncio.to_thread(self.store.recall, Scope.model_validate(scope), expected, references)

    async def automatic_recall(self, snapshot, query, grant):
        if self.archive_search is None or not self.policy.automatic_retrieval_k:
            return snapshot
        try:
            references = await self.archive_search.retrieve(snapshot.scope, query, grant, self.policy.automatic_retrieval_k)
        except (OSError, ValueError, RuntimeError):
            logging.getLogger(__name__).warning('MEMORY_ARCHIVE_RECALL_UNAVAILABLE')
            references = ()
        if references == snapshot.retrieved_segments:
            return snapshot
        return await self.recall(snapshot.scope, expected=snapshot.fingerprint(), references=references)

    async def read(self, scope, reference):
        return await asyncio.to_thread(self.store.read, Scope.model_validate(scope), ArtifactRef.model_validate(reference))

    async def read_part(self, request):
        request = ArtifactRead.model_validate(request)
        value = await self.read(request.scope, request.reference)
        if request.offset > len(value.encoded):
            raise ValueError("memory_artifact_offset_out_of_bounds")
        end = min(request.offset + request.chars, len(value.encoded))
        return ArtifactPart(reference=request.reference, offset=request.offset, text=value.encoded[request.offset:end],
            total_chars=len(value.encoded), next_offset=end if end < len(value.encoded) else None)

    async def jobs(self, scope, kind=None):
        return await asyncio.to_thread(self.store.jobs, Scope.model_validate(scope), kind)

    async def claim_job(self, scope, kind):
        if kind not in {"archive", "delivery"}:
            raise ValueError("unsupported_memory_job_kind")
        return await asyncio.to_thread(self.store.claim, Scope.model_validate(scope), kind, self.clock())

    async def complete_archive(self, claim):
        claim = MemoryJob.model_validate(claim)
        if self.archive_search is not None:
            reference = ArtifactRef.model_validate(claim.payload.unpack()['archive'])
            raw = await self.read(claim.scope, reference)
            archive = ConversationArchive.model_validate_json(raw.encoded)
            task = asyncio.create_task(self.archive_search.publish(reference, archive))
            try:
                # Embedding batches can outlive the ordinary outbox lease. Renew
                # only the current unexpired claim while awaiting external work.
                while not (await asyncio.wait((task,), timeout=self.policy.job_lease_seconds / 3))[0]:
                    claim = await asyncio.to_thread(self.store.renew_archive, claim, self.clock())
                await task
            except Exception as error:
                logging.getLogger(__name__).warning('MEMORY_ARCHIVE_SEARCH_UNAVAILABLE type=%s', type(error).__name__)
                return None
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        return await asyncio.to_thread(self.store.complete_archive, MemoryJob.model_validate(claim), self.clock())

    async def run_archive_job(self, scope):
        """One resumable local job; the application owns scheduling/backpressure."""
        claim = await self.claim_job(scope, "archive")
        return None if claim is None else await self.complete_archive(claim)

    async def delivery(self, scope, request_key):
        return await asyncio.to_thread(self.store.delivery, Scope.model_validate(scope), request_key)

    async def save_delivery(self, scope, request_key, value, *, expected=None):
        return await asyncio.to_thread(self.store.save_delivery, Scope.model_validate(scope), request_key,
                                       DeliveryState.model_validate(value), expected)

    async def retry_delivery(self, scope, request_key, *, expected):
        return await asyncio.to_thread(self.store.retry_delivery, Scope.model_validate(scope), request_key, expected)

    async def advance_delivery(self, claim, request_key, value, *, expected, dispatch):
        """Fence every send boundary; an unknown part is durable BEFORE network I/O."""
        claim = MemoryJob.model_validate(claim)
        return await asyncio.to_thread(self.store.save_delivery, claim.scope, request_key,
            DeliveryState.model_validate(value), expected, claim=claim, dispatch=dispatch, now=self.clock())
