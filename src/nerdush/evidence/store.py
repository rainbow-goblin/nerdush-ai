"""Explicit local durable artifact storage; no Redis, TTL eviction or implicit paths."""

import asyncio
from contextlib import contextmanager
from pathlib import Path
import sqlite3

from nerdush.contracts.acquisition import ArtifactPart, ArtifactRead
from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.engines import ArtifactWrite
from nerdush.contracts.identity import ArtifactRef, Scope


class ArtifactConflict(ValueError):
    pass


class SqliteArtifactStore:
    """Separate connections/transactions work across processes sharing one local file.

    Durable on successful return (SQLite synchronous FULL); not a network database.
    Scope is a trusted service argument, not a user-supplied access grant.
    """
    def __init__(self, path: Path, *, busy_timeout_ms: int):
        if not path.is_absolute() or busy_timeout_ms <= 0:
            raise ValueError("artifact storage requires an explicit absolute path and timeout")
        self.path, self.timeout = path, busy_timeout_ms / 1000
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS evidence_artifacts_v1 "
                       "(scope TEXT NOT NULL, id TEXT NOT NULL, ref TEXT NOT NULL, value TEXT NOT NULL, "
                       "PRIMARY KEY(scope,id))")
            db.execute("CREATE TABLE IF NOT EXISTS evidence_operations_v1 "
                       "(scope TEXT NOT NULL, operation TEXT NOT NULL, request TEXT NOT NULL, "
                       "artifact TEXT NOT NULL, PRIMARY KEY(scope,operation))")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=self.timeout)
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    async def retain(self, request: ArtifactWrite) -> ArtifactRef:
        request = ArtifactWrite.model_validate(request)
        return await asyncio.to_thread(self._retain, request)

    def _retain(self, request):
        scope = request.scope.canonical_json()
        payload = request.payload
        identifier = "artifact:" + digest([scope, request.data_type, payload.fingerprint()])
        ref = ArtifactRef(scope=request.scope, artifact_id=identifier, data_type=request.data_type,
                          schema_ref=payload.schema_ref, content_digest=payload.fingerprint())
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT request,artifact FROM evidence_operations_v1 WHERE scope=? AND operation=?",
                                  (scope, request.operation_key)).fetchone()
            if previous and previous != (request.fingerprint(), identifier):
                raise ArtifactConflict("artifact_operation_conflict")
            stored = db.execute("SELECT ref,value FROM evidence_artifacts_v1 WHERE scope=? AND id=?",
                                (scope, identifier)).fetchone()
            expected = (ref.canonical_json(), payload.canonical_json())
            if stored and stored != expected:
                raise ArtifactConflict("artifact_content_conflict")
            db.execute("INSERT OR IGNORE INTO evidence_artifacts_v1 VALUES (?,?,?,?)", (scope, identifier, *expected))
            db.execute("INSERT OR IGNORE INTO evidence_operations_v1 VALUES (?,?,?,?)",
                       (scope, request.operation_key, request.fingerprint(), identifier))
        return ref

    async def read(self, scope: Scope, reference: ArtifactRef) -> JsonObject:
        scope, reference = Scope.model_validate(scope), ArtifactRef.model_validate(reference)
        if scope != reference.scope:
            raise ValueError("artifact_scope_mismatch")
        return await asyncio.to_thread(self._read, scope, reference)

    def _read(self, scope, reference):
        with self._connect() as db:
            row = db.execute("SELECT ref,value FROM evidence_artifacts_v1 WHERE scope=? AND id=?",
                             (scope.canonical_json(), reference.artifact_id)).fetchone()
        if row is None:
            raise KeyError("artifact_not_found")
        ref = ArtifactRef.model_validate_json(row[0])
        value = JsonObject.model_validate_json(row[1])
        if ref != reference or value.fingerprint() != ref.content_digest or value.schema_ref != ref.schema_ref:
            raise ArtifactConflict("artifact_integrity_failed")
        return value

    async def read_part(self, request: ArtifactRead) -> ArtifactPart:
        request = ArtifactRead.model_validate(request)
        value = await self.read(request.scope, request.reference)
        text = value.encoded
        if request.offset > len(text):
            raise ValueError("artifact_offset_out_of_bounds")
        end = min(len(text), request.offset + request.chars)
        return ArtifactPart(reference=request.reference, offset=request.offset, text=text[request.offset:end],
                            total_chars=len(text), next_offset=end if end < len(text) else None)
