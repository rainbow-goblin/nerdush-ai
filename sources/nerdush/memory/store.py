"""Redis transactions for canonical memory, archives and derived/outbound work."""

from datetime import timedelta
from nerdush.storage.redis import atomic, require_backend
import uuid

from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.identity import ArtifactRef, Problem
from nerdush.contracts.memory import CanonicalTurn, MemorySnapshot, check_memory_append
from nerdush.contracts.memory_runtime import (ArchiveEntry, ArchivePassport, ConversationArchive,
    MemoryCatalog, MemoryDynamics, MemoryJob, MemoryRecord, dynamics)
from nerdush.contracts.persistence import DeliveryState, PersistedTurn
from nerdush.contracts.invariants import check_delivery, check_persisted


class MemoryConflict(ValueError):
    pass


def payload(value):
    return JsonObject.from_value(value.schema_id, value.model_dump(mode="json"))


class MemoryStore:
    def __init__(self, backend, policy):
        self.backend, self.policy = require_backend(backend), policy

    def _read_snapshot(self, db, scope):
        row = db.get("sessions", scope.canonical_json())
        if row is None:
            raise KeyError("memory_session_not_found")
        snapshot = MemorySnapshot.model_validate_json(row[0])
        if snapshot.scope != scope or snapshot.fingerprint() != row[1] or dynamics(snapshot) is None:
            raise MemoryConflict("memory_snapshot_integrity_failed")
        if row[2] != self.policy.fingerprint():
            raise MemoryConflict("memory_policy_changed_for_session")
        return snapshot, row[3], row[4]

    def _save_snapshot(self, db, snapshot, ordinal, opened_sequence):
        db.put("sessions", snapshot.scope.canonical_json(), [snapshot.canonical_json(), snapshot.fingerprint(), self.policy.fingerprint(), ordinal, opened_sequence])

    def _put(self, db, scope, data_type, value):
        ref = ArtifactRef(scope=scope, artifact_id="memory:" + digest([scope.fingerprint(), data_type, value.fingerprint()]),
            data_type=data_type, schema_ref=value.schema_ref, content_digest=value.fingerprint())
        old = db.get(("artifacts", scope.canonical_json()), ref.artifact_id)
        expected = [ref.canonical_json(), value.canonical_json()]
        if old and old != expected:
            raise MemoryConflict("memory_artifact_conflict")
        db.put(("artifacts", scope.canonical_json()), ref.artifact_id, expected, absent=True)
        return ref

    def _artifact(self, db, scope, ref):
        if scope != ref.scope:
            raise ValueError("memory_artifact_scope_mismatch")
        row = db.get(("artifacts", scope.canonical_json()), ref.artifact_id)
        if row is None:
            raise KeyError("memory_artifact_not_found")
        stored, value = ArtifactRef.model_validate_json(row[0]), JsonObject.model_validate_json(row[1])
        if stored != ref or value.schema_ref != ref.schema_ref or value.fingerprint() != ref.content_digest:
            raise MemoryConflict("memory_artifact_integrity_failed")
        return value

    @atomic
    def read(self, scope, ref):
        with self.backend.transaction() as db:
            return self._artifact(db, scope, ref)

    def _catalog(self, db, scope, segment_id):
        rows = sorted(db.values(("archives", scope.canonical_json())), key=lambda r: (r[1], r[2]))
        catalog = MemoryCatalog(scope=scope, segment_id=segment_id,
                                entries=tuple(ArchiveEntry.model_validate_json(r[0]) for r in rows))
        return self._put(db, scope, "memory_catalog", payload(catalog))

    @atomic
    def open(self, scope):
        with self.backend.transaction() as db:
            row = db.get("sessions", scope.canonical_json())
            if row:
                return self._read_snapshot(db, scope)[0]
            segment = "segment:" + digest([scope.fingerprint(), 0])
            catalog = self._catalog(db, scope, segment)
            snapshot = MemorySnapshot(scope=scope, segment_id=segment, stable_snapshot_id=catalog.content_digest,
                stable_catalog=catalog, dynamic_state=payload(MemoryDynamics()))
            self._save_snapshot(db, snapshot, 0, 0)
            return snapshot

    @atomic
    def load(self, scope):
        with self.backend.transaction() as db:
            return self._read_snapshot(db, scope)[0]

    def _record(self, db, scope, request_key):
        row = db.get(("commits", scope.canonical_json()), request_key)
        if row is None:
            return None
        record = MemoryRecord.model_validate_json(row[0])
        if record.commit.input.scope != scope or record.commit.input.request_key != request_key:
            raise MemoryConflict("memory_record_scope_mismatch")
        check_persisted(record.commit, record.receipt)
        return record

    @atomic
    def record(self, scope, request_key):
        with self.backend.transaction() as db:
            return self._record(db, scope, request_key)

    def _job(self, db, job):
        db.insert(("jobs", job.scope.canonical_json()), job.job_id, [job.canonical_json()])

    def _update_job(self, db, job):
        db.put(("jobs", job.scope.canonical_json()), job.job_id, [job.canonical_json()])

    @atomic
    def commit(self, commit, context, now):
        scope, turn = commit.input.scope, commit.input
        with self.backend.transaction() as db:
            old = self._record(db, scope, turn.request_key)
            if old:
                if (old.commit, old.context) != (commit, context):
                    raise MemoryConflict("memory_request_key_conflict")
                return old.receipt
            snapshot, ordinal, opened = self._read_snapshot(db, scope)
            state = dynamics(snapshot)
            if state.closed:
                raise MemoryConflict("memory_session_closed")
            if snapshot.fingerprint() != commit.expected_memory_digest:
                raise MemoryConflict("memory_snapshot_conflict")
            if db.get(("turn_ids", scope.canonical_json()), turn.turn_id):
                raise MemoryConflict("memory_turn_id_conflict")
            draft = commit.outcome.draft
            canonical = CanonicalTurn(turn_id=turn.turn_id, sequence=state.next_sequence, user_text=turn.user_text,
                assistant_text=draft.text, validated_outcome_digest=commit.outcome.fingerprint(), attachment_refs=draft.attachments)
            job_id = "delivery:" + digest([scope.fingerprint(), turn.request_key])
            receipt = PersistedTurn(scope=scope, request_key=turn.request_key, commit_digest=commit.fingerprint(),
                committed_at=now, canonical=canonical, outbox_job_ids=(job_id,))
            record = MemoryRecord(commit=commit, context=context, receipt=receipt)
            check_persisted(commit, receipt)
            updated = snapshot.model_copy(update={"turns": (*snapshot.turns, canonical), "retrieved_segments": (),
                "dynamic_state": payload(MemoryDynamics(next_sequence=state.next_sequence + 1, last_intent=context.intent))})
            check_memory_append(snapshot, updated)
            db.insert(("commits", scope.canonical_json()), turn.request_key, [record.canonical_json(), turn.turn_id, canonical.sequence])
            db.insert(("turn_ids", scope.canonical_json()), turn.turn_id, turn.request_key)
            self._save_snapshot(db, updated, ordinal, opened)
            self._job(db, MemoryJob(scope=scope, job_id=job_id, kind="delivery", payload=JsonObject.from_value(
                "nerdush.delivery-job/v1", {"receipt": receipt.model_dump(mode="json"),
                    "channel": turn.channel, "destination": turn.delivery_target})))
            return receipt

    def _archive(self, db, snapshot, ordinal, now, *, kind="segment", turns=None):
        turns = snapshot.turns if turns is None else turns
        if not turns:
            return None
        archive = ConversationArchive(scope=snapshot.scope, segment_id=snapshot.segment_id, kind=kind,
                                      closed_at=now, turns=turns)
        ref = self._put(db, snapshot.scope, "memory_archive", payload(archive))
        entry = ArchiveEntry(archive=ref, kind=kind, segment_id=snapshot.segment_id,
            first_sequence=turns[0].sequence, last_sequence=turns[-1].sequence, turn_count=len(turns))
        db.insert(("archives", snapshot.scope.canonical_json()), ref.artifact_id, [entry.canonical_json(), ordinal, ref.artifact_id])
        self._job(db, MemoryJob(scope=snapshot.scope, job_id="archive:" + ref.content_digest, kind="archive",
            payload=JsonObject.from_value("nerdush.archive-job/v1", {"archive": ref.model_dump(mode="json")})))
        return ref

    @atomic
    def transition(self, scope, expected, operation, now, *, close=False):
        binding = digest([expected, close, self.policy.fingerprint()])
        with self.backend.transaction() as db:
            old = db.get(("transitions", scope.canonical_json()), operation)
            if old:
                if old[0] != binding:
                    raise MemoryConflict("memory_transition_conflict")
                return MemorySnapshot.model_validate_json(old[1])
            snapshot, ordinal, opened = self._read_snapshot(db, scope)
            state = dynamics(snapshot)
            if snapshot.fingerprint() != expected or state.closed:
                raise MemoryConflict("memory_transition_snapshot_conflict")
            if state.next_sequence > opened:
                self._archive(db, snapshot, ordinal, now)
            elif not close:
                raise MemoryConflict("memory_rollover_has_no_new_turns")
            if close:
                rows = sorted(db.values(("commits", scope.canonical_json())), key=lambda r: r[2])
                turns = tuple(MemoryRecord.model_validate_json(r[0]).receipt.canonical for r in rows)
                self._archive(db, snapshot, ordinal + 1, now, kind="session", turns=turns)
                updated = snapshot.model_copy(update={"dynamic_state": payload(state.model_copy(update={"closed": True})),
                                                      "retrieved_segments": ()})
            else:
                ordinal += 1
                segment = "segment:" + digest([scope.fingerprint(), ordinal])
                catalog = self._catalog(db, scope, segment)
                overlap = snapshot.turns[-self.policy.overlap_turns:] if self.policy.overlap_turns else ()
                updated = snapshot.model_copy(update={"segment_id": segment, "stable_catalog": catalog,
                    "stable_snapshot_id": catalog.content_digest, "turns": overlap, "retrieved_segments": ()})
            self._save_snapshot(db, updated, ordinal, state.next_sequence)
            db.insert(("transitions", scope.canonical_json()), operation, [binding, updated.canonical_json()])
            return updated

    @atomic
    def recall(self, scope, expected, references):
        with self.backend.transaction() as db:
            snapshot, ordinal, opened = self._read_snapshot(db, scope)
            if snapshot.fingerprint() != expected or dynamics(snapshot).closed:
                raise MemoryConflict("memory_recall_snapshot_conflict")
            for ref in references:
                value = self._artifact(db, scope, ref)
                if value.schema_ref != "nerdush.conversation-archive/v1":
                    raise ValueError("memory_recall_requires_raw_archive")
                ConversationArchive.model_validate_json(value.encoded)
            updated = snapshot.model_copy(update={"retrieved_segments": references})
            check_memory_append(snapshot, updated)
            self._save_snapshot(db, updated, ordinal, opened)
            return updated

    @atomic
    def jobs(self, scope, kind=None):
        with self.backend.transaction() as db:
            rows = [row for _, row in sorted(db.items(("jobs", scope.canonical_json())))]
            values = tuple(MemoryJob.model_validate_json(r[0]) for r in rows)
            return tuple(j for j in values if kind is None or j.kind == kind)

    @atomic
    def claim(self, scope, kind, now):
        with self.backend.transaction() as db:
            rows = [row for _, row in sorted(db.items(("jobs", scope.canonical_json()))) if MemoryJob.model_validate_json(row[0]).kind == kind]
            jobs = tuple(MemoryJob.model_validate_json(row[0]) for row in rows)
            if kind == "delivery":
                jobs = sorted(jobs, key=lambda j: j.payload.unpack()["receipt"]["canonical"]["sequence"])
            for job in jobs:
                expired = job.status == "running" and job.lease_until <= now
                if expired and kind == "delivery":
                    self._update_job(db, job.model_copy(update={"status": "unknown", "problem": Problem(
                        code="delivery_outcome_unknown", message="Delivery lease expired; reconcile before another send.")}))
                    return None
                if kind == "delivery" and job.status in {"running", "unknown", "failed"}:
                    return None  # never overtake an unconfirmed earlier answer
                if job.status != "pending" and not (expired and kind == "archive"):
                    continue
                claimed = job.model_copy(update={"status": "running", "attempts": job.attempts + 1,
                    "claim_token": uuid.uuid4().hex, "lease_until": now + timedelta(seconds=self.policy.job_lease_seconds)})
                self._update_job(db, claimed)
                return claimed
            return None

    @atomic
    def renew_archive(self, claimed, now):
        with self.backend.transaction() as db:
            row = db.get(("jobs", claimed.scope.canonical_json()), claimed.job_id)
            job = None if row is None else MemoryJob.model_validate_json(row[0])
            if (job != claimed or job.kind != "archive" or job.status != "running"
                    or job.lease_until <= now):
                raise MemoryConflict("memory_job_claim_lost")
            renewed = job.model_copy(update={"lease_until": now + timedelta(seconds=self.policy.job_lease_seconds)})
            self._update_job(db, renewed)
            return renewed

    @atomic
    def complete_archive(self, claimed, now):
        with self.backend.transaction() as db:
            row = db.get(("jobs", claimed.scope.canonical_json()), claimed.job_id)
            if row is None:
                raise KeyError("memory_job_not_found")
            job = MemoryJob.model_validate_json(row[0])
            if job.status == "done" and job.claim_token == claimed.claim_token:
                return job
            if job != claimed or job.kind != "archive" or job.status != "running" or job.lease_until <= now:
                raise MemoryConflict("memory_job_claim_lost")
            ref = ArtifactRef.model_validate_json(JsonObject.from_value("ref/v1", job.payload.unpack()["archive"]).encoded)
            archive = ConversationArchive.model_validate_json(self._artifact(db, job.scope, ref).encoded)
            passport = ArchivePassport(archive=ref, kind=archive.kind, segment_id=archive.segment_id,
                turn_ids=tuple(t.turn_id for t in archive.turns), first_sequence=archive.turns[0].sequence,
                last_sequence=archive.turns[-1].sequence, transcript_digest=digest([t.model_dump(mode="json") for t in archive.turns]))
            result = self._put(db, job.scope, "memory_passport", payload(passport))
            entry_row = db.get(("archives", job.scope.canonical_json()), ref.artifact_id)
            entry = ArchiveEntry.model_validate_json(entry_row[0]).model_copy(update={"passport": result})
            db.put(("archives", job.scope.canonical_json()), ref.artifact_id, [entry.canonical_json(), entry_row[1], entry_row[2]])
            done = job.model_copy(update={"status": "done", "result": result})
            self._update_job(db, done)
            return done

    @atomic
    def delivery(self, scope, request_key):
        with self.backend.transaction() as db:
            row = db.get(("deliveries", scope.canonical_json()), request_key)
            return None if row is None else DeliveryState.model_validate_json(row[0])

    @atomic
    def save_delivery(self, scope, request_key, value, expected, *, claim=None, dispatch=False, now=None):
        with self.backend.transaction() as db:
            record = self._record(db, scope, request_key)
            if record is None:
                raise KeyError("delivery_commit_not_found")
            check_delivery(record.commit.input, record.receipt, value)
            old_row = db.get(("deliveries", scope.canonical_json()), request_key)
            old = None if old_row is None else DeliveryState.model_validate_json(old_row[0])
            job_id = record.receipt.outbox_job_ids[0]
            row = db.get(("jobs", scope.canonical_json()), job_id)
            job = MemoryJob.model_validate_json(row[0])
            if claim is not None:
                if (claim.scope != scope or claim.job_id != job_id or claim.kind != "delivery"
                        or claim.claim_token is None or claim.claim_token != job.claim_token
                        or job.status not in {"running", "unknown"}
                        or (dispatch and job.lease_until <= now)):
                    raise MemoryConflict("delivery_claim_lost")
                if old is None:
                    raise MemoryConflict("delivery_plan_required")
                changes = tuple((a, b) for a, b in zip(old.parts, value.parts) if a != b)
                if dispatch:
                    if (len(changes) != 1 or changes[0][0].status not in {"pending", "failed"}
                            or changes[0][1].status != "unknown" or changes[0][1].attempts != changes[0][0].attempts + 1):
                        raise MemoryConflict("delivery_dispatch_boundary_invalid")
                    job = job.model_copy(update={"lease_until": now + timedelta(seconds=self.policy.job_lease_seconds)})
                elif any(a.status != "unknown" or b.status not in {"sent", "failed", "unknown"}
                         or a.attempts != b.attempts for a, b in changes):
                    raise MemoryConflict("delivery_completion_boundary_invalid")
            if old == value:
                if dispatch:
                    raise MemoryConflict("delivery_dispatch_already_started")
                return old
            if (None if old is None else old.fingerprint()) != expected:
                raise MemoryConflict("delivery_state_conflict")
            if old is None:
                if value.status != "pending" or any(p.attempts != 0 or p.status != "pending" for p in value.parts):
                    raise ValueError("delivery_initial_state_must_be_pending")
            else:
                if (old.delivery_key != value.delivery_key or old.updated_at > value.updated_at
                        or tuple((p.part_id, p.content_digest) for p in old.parts) != tuple((p.part_id, p.content_digest) for p in value.parts)):
                    raise ValueError("delivery_identity_changed")
                for before, after in zip(old.parts, value.parts):
                    if before.status == "sent" and before != after:
                        raise ValueError("delivery_ack_cannot_be_rewritten")
                    if after.attempts < before.attempts or (before.status == "unknown" and (
                            after.attempts != before.attempts or after.status == "pending")):
                        raise ValueError("delivery_unknown_requires_reconciliation")
            db.put(("deliveries", scope.canonical_json()), request_key, [value.canonical_json()])
            if value.status == "sent":
                self._update_job(db, job.model_copy(update={"status": "done", "problem": None}))
            elif value.status == "unknown":
                self._update_job(db, job.model_copy(update={"status": "unknown", "problem": Problem(
                    code="delivery_outcome_unknown", message="Transport cannot confirm all delivery parts.")}))
            elif any(p.status == "failed" for p in value.parts):
                self._update_job(db, job.model_copy(update={"status": "failed", "problem": Problem(
                    code="delivery_failed", message="Transport confirmed unsuccessful delivery parts.", retryable=True)}))
            elif claim is not None:
                self._update_job(db, job.model_copy(update={"status": "running", "problem": None}))
            return value

    @atomic
    def retry_delivery(self, scope, request_key, expected):
        with self.backend.transaction() as db:
            record = self._record(db, scope, request_key)
            if record is None:
                raise KeyError("delivery_commit_not_found")
            row = db.get(("deliveries", scope.canonical_json()), request_key)
            state = None if row is None else DeliveryState.model_validate_json(row[0])
            job_row = db.get(("jobs", scope.canonical_json()), record.receipt.outbox_job_ids[0])
            job = MemoryJob.model_validate_json(job_row[0])
            if (state is None or state.fingerprint() != expected or job.status != "failed"
                    or any(p.status not in {"sent", "failed", "pending"} for p in state.parts)
                    or not any(p.status == "failed" for p in state.parts)):
                raise MemoryConflict("delivery_retry_requires_confirmed_failure")
            pending = job.model_copy(update={"status": "pending", "problem": None, "claim_token": None, "lease_until": None})
            self._update_job(db, pending)
            return pending
