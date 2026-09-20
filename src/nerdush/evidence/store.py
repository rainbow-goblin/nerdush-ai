"""Scoped Redis artifacts and idempotent retention operations."""

import asyncio
from nerdush.storage.redis import atomic, require_backend

from nerdush.contracts.acquisition import ArtifactPart, ArtifactRead
from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.engines import ArtifactWrite
from nerdush.contracts.identity import ArtifactRef, Scope


class ArtifactConflict(ValueError):
    pass


class RedisArtifactStore:
    def __init__(self, backend):
        self.backend = require_backend(backend)

    async def retain(self, request: ArtifactWrite) -> ArtifactRef:
        request = ArtifactWrite.model_validate(request)
        return await asyncio.to_thread(self._retain, request)

    @atomic
    def _retain(self, request):
        scope = request.scope.canonical_json()
        payload = request.payload
        identifier = "artifact:" + digest([scope, request.data_type, payload.fingerprint()])
        ref = ArtifactRef(scope=request.scope, artifact_id=identifier, data_type=request.data_type,
                          schema_ref=payload.schema_ref, content_digest=payload.fingerprint())
        with self.backend.transaction() as db:
            previous = db.get(("operations", scope), request.operation_key)
            if previous and previous != [request.fingerprint(), identifier]:
                raise ArtifactConflict("artifact_operation_conflict")
            stored = db.get(("artifacts", scope), identifier)
            expected = [ref.canonical_json(), payload.canonical_json()]
            if stored and stored != expected:
                raise ArtifactConflict("artifact_content_conflict")
            db.put(("artifacts", scope), identifier, expected, absent=True)
            db.put(("operations", scope), request.operation_key, [request.fingerprint(), identifier], absent=True)
        return ref

    async def read(self, scope: Scope, reference: ArtifactRef) -> JsonObject:
        scope, reference = Scope.model_validate(scope), ArtifactRef.model_validate(reference)
        if scope != reference.scope:
            raise ValueError("artifact_scope_mismatch")
        return await asyncio.to_thread(self._read, scope, reference)

    @atomic
    def _read(self, scope, reference):
        with self.backend.transaction() as db:
            row = db.get(("artifacts", scope.canonical_json()), reference.artifact_id)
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
