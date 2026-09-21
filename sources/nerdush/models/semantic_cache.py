"""Scoped semantic cache for complete, still-untrusted classifier recipes."""

import asyncio
from dataclasses import dataclass

from nerdush.contracts.base import canonical_json, digest
from nerdush.contracts.understanding import AdaptiveMeaning
from nerdush.storage.redis import atomic, require_backend
from nerdush.storage.search import SearchIndex


CACHE_SCHEMA = "nerdush.classifier-semantic-cache/v1"


@dataclass(frozen=True, slots=True)
class SemanticCachePolicy:
    minimum_similarity: float
    minimum_confidence: float
    candidates: int
    max_entries_per_signature: int
    verification_enabled: bool
    verification_max_pending: int

    def __post_init__(self):
        if (type(self.minimum_similarity) is not float
                or not 0.0 < self.minimum_similarity <= 1.0
                or type(self.minimum_confidence) is not float
                or not 0.0 < self.minimum_confidence <= 1.0
                or type(self.candidates) is not int or self.candidates < 1
                or type(self.max_entries_per_signature) is not int
                or self.max_entries_per_signature < 1
                or type(self.verification_enabled) is not bool
                or type(self.verification_max_pending) is not int
                or self.verification_max_pending < 1):
            raise ValueError("classifier_semantic_cache_policy_invalid")


@dataclass(frozen=True, slots=True)
class CachedMeaning:
    entry_id: str
    signature: str
    meaning: AdaptiveMeaning
    author_provider_id: str
    author_model_id: str
    author_driver: str
    verification: str


@dataclass(frozen=True, slots=True)
class SemanticCacheProbe:
    signature: str
    query_digest: str
    vector: tuple[float, ...]
    entry: CachedMeaning | None = None
    similarity: float | None = None


class SemanticMeaningCache:
    """RediSearch KNN lookup partitioned by the complete classifier authority surface."""

    def __init__(self, backend, embeddings, policy: SemanticCachePolicy):
        self.backend = require_backend(backend)
        self.embeddings = embeddings
        self.profile = embeddings.profile
        self.policy = policy
        self.index = SearchIndex(self.backend, candidate_k=policy.candidates)

    @staticmethod
    def signature(surface):
        return digest([CACHE_SCHEMA, surface])

    async def lookup(self, *, surface, query):
        signature = self.signature(surface)
        vector = (await self.embeddings.embed(self.profile, (query,)))[0]
        neighbors = await asyncio.to_thread(self.index.nearest, profile=self.profile,
            document=signature, vector=vector, count=self.policy.candidates)
        rows = await asyncio.to_thread(self._read, signature, tuple(key for key, _ in neighbors))
        entries = dict(rows)
        for key, similarity in neighbors:
            raw = entries.get(key)
            if raw is None or similarity < self.policy.minimum_similarity:
                continue
            entry = self._decode(signature, raw)
            if (entry.verification != "invalid" and entry.meaning.status == "resolved"
                    and entry.meaning.confidence >= self.policy.minimum_confidence):
                return SemanticCacheProbe(signature, digest(query), vector, entry, similarity)
        return SemanticCacheProbe(signature, digest(query), vector)

    async def store(self, probe, meaning, *, provider_id, model_id, driver):
        if (meaning.status != "resolved"
                or meaning.confidence < self.policy.minimum_confidence):
            return None
        meaning = meaning.model_copy(update={"objective": "Cached classifier recipe"})
        entry_id = digest([probe.signature, probe.query_digest])
        key = self.index.prefix(self.profile) + digest([probe.signature, entry_id])
        raw = {
            "schema_id": CACHE_SCHEMA,
            "entry_id": entry_id,
            "signature": probe.signature,
            "meaning": meaning.model_dump(mode="json"),
            "author_provider_id": provider_id,
            "author_model_id": model_id,
            "author_driver": driver,
            "verification": "pending" if self.policy.verification_enabled else "disabled",
        }
        stored = await asyncio.to_thread(
            self._store, probe.signature, key, entry_id, raw, probe.vector)
        if not stored:
            return None
        return self._decode(probe.signature, raw)

    async def record_verification(self, entry, *, provider_id, model_id, accepted):
        await asyncio.to_thread(self._record_verification, entry, provider_id, model_id, accepted)

    @atomic
    def _read(self, signature, keys):
        with self.backend.transaction() as db:
            return tuple((key, db.get(("entries", signature), key)) for key in keys)

    @atomic
    def _store(self, signature, key, entry_id, raw, vector):
        self.index.ensure(self.profile)
        with self.backend.transaction() as db:
            existing = db.get(("entries", signature), key)
            if (existing is None
                    and len(db.items(("entries", signature)))
                    >= self.policy.max_entries_per_signature):
                return False
            db.put(("entries", signature), key, raw)
            self.index.publish(db, profile=self.profile, document=signature,
                ordinal=entry_id, terms=("classifier",), vector=vector)
        return True

    @atomic
    def _record_verification(self, entry, provider_id, model_id, accepted):
        key = self.index.prefix(self.profile) + digest([entry.signature, entry.entry_id])
        with self.backend.transaction() as db:
            raw = db.get(("entries", entry.signature), key)
            current = self._decode(entry.signature, raw)
            if (current.entry_id != entry.entry_id
                    or current.meaning != entry.meaning
                    or current.author_provider_id != entry.author_provider_id):
                return
            raw["verification"] = "verified" if accepted else "invalid"
            raw["verifier_provider_id"] = provider_id
            raw["verifier_model_id"] = model_id
            db.put(("entries", entry.signature), key, raw)

    @staticmethod
    def _decode(signature, raw):
        if (not isinstance(raw, dict) or raw.get("schema_id") != CACHE_SCHEMA
                or raw.get("signature") != signature
                or raw.get("verification") not in {"pending", "verified", "invalid", "disabled"}):
            raise ValueError("classifier_semantic_cache_entry_invalid")
        meaning = AdaptiveMeaning.model_validate_json(
            canonical_json(raw.get("meaning")), strict=True)
        return CachedMeaning(entry_id=raw["entry_id"], signature=signature,
            meaning=meaning, author_provider_id=raw["author_provider_id"],
            author_model_id=raw["author_model_id"], author_driver=raw["author_driver"],
            verification=raw["verification"])
