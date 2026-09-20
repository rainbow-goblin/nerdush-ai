"""Persistence, corruption detection, scope isolation and lossless partial reads."""
from tests.redis_support import redis_backend

import asyncio
from pathlib import Path
import tempfile
from unittest import IsolatedAsyncioTestCase

from nerdush.contracts.acquisition import ArtifactRead
from nerdush.contracts.base import JsonObject
from nerdush.contracts.engines import ArtifactWrite
from nerdush.evidence.store import ArtifactConflict, RedisArtifactStore
from tests.contracts.fixtures import fixture


class StorageTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "evidence.redis"
        self.store = RedisArtifactStore(redis_backend(self.path))
        self.scope = fixture().turn.scope
        self.write = ArtifactWrite(scope=self.scope, operation_key="write:one", data_type="raw",
            payload=JsonObject.from_value("test.payload/v1", {"text": "אבג Русский 😀 " * 10000}))

    async def test_persists_full_value_across_reopen(self):
        ref = await self.store.retain(self.write)
        reopened = RedisArtifactStore(redis_backend(self.path))
        self.assertEqual(await reopened.read(self.scope, ref), self.write.payload)
        self.assertGreater(len(self.write.payload.encoded), 60000)

    async def test_identical_concurrent_writes_are_idempotent(self):
        other = RedisArtifactStore(redis_backend(self.path))
        refs = await asyncio.gather(*(s.retain(self.write) for s in (self.store, other, self.store, other)))
        self.assertEqual(len(set(refs)), 1)

    async def test_different_payload_cannot_reuse_operation(self):
        await self.store.retain(self.write)
        changed = self.write.model_copy(update={"payload": JsonObject.from_value("test.payload/v1", {"text": "changed"})})
        with self.assertRaisesRegex(ArtifactConflict, "operation_conflict"):
            await self.store.retain(changed)

    async def test_scope_isolation_even_for_same_operation_and_content(self):
        ref = await self.store.retain(self.write)
        other = self.scope.model_copy(update={"session_id": "other"})
        other_ref = await self.store.retain(self.write.model_copy(update={"scope": other}))
        self.assertNotEqual(ref.artifact_id, other_ref.artifact_id)
        with self.assertRaisesRegex(ValueError, "scope_mismatch"):
            await self.store.read(other, ref)

    async def test_digest_and_metadata_tampering_are_rejected(self):
        ref = await self.store.retain(self.write)
        with self.assertRaisesRegex(ArtifactConflict, "integrity"):
            await self.store.read(self.scope, ref.model_copy(update={"data_type": "forged"}))
        with self.store.backend.transaction() as db:
            collection = ("artifacts", self.scope.canonical_json())
            value = db.get(collection, ref.artifact_id)
            value[1] = JsonObject.from_value("test.payload/v1", {"text": "tampered"}).canonical_json()
            db.put(collection, ref.artifact_id, value)
        with self.assertRaisesRegex(ArtifactConflict, "integrity"):
            await self.store.read(self.scope, ref)

    async def test_part_reads_reconstruct_exact_unicode_raw_value(self):
        ref = await self.store.retain(self.write)
        offset, parts = 0, []
        while offset is not None:
            part = await self.store.read_part(ArtifactRead(scope=self.scope, reference=ref, offset=offset, chars=4097))
            parts.append(part.text)
            offset = part.next_offset
        self.assertEqual("".join(parts), self.write.payload.encoded)
        self.assertEqual(await self.store.read(self.scope, ref), self.write.payload)

    async def test_out_of_bounds_or_unknown_reference_is_explicit(self):
        ref = await self.store.retain(self.write)
        with self.assertRaisesRegex(ValueError, "offset"):
            await self.store.read_part(ArtifactRead(scope=self.scope, reference=ref, offset=len(self.write.payload.encoded)+1, chars=10))
        with self.assertRaisesRegex(KeyError, "not_found"):
            await self.store.read(self.scope, ref.model_copy(update={"artifact_id": "missing"}))

    def test_store_requires_an_explicit_absolute_path(self):
        with self.assertRaises(ValueError):
            RedisArtifactStore(redis_backend(Path("relative.redis")))
