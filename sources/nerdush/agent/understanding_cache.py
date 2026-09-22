from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
import time
from array import array
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.commands.search.field import NumericField, TagField, TextField, VectorField
from redis.commands.search.index_definition import IndexDefinition, IndexType
from redis.commands.search.query import Query
from redis.exceptions import ResponseError

from nerdush.config import UnderstandingSemanticCacheSettings
from nerdush.models.embeddings import EmbeddingDescriptor, EmbeddingRegistry

from .context_broker import RequestUnderstanding

logger = logging.getLogger(__name__)

_LITERAL_TOKEN = re.compile(r"[^\s]*[0-9_./:@-][^\s]*", re.UNICODE)


@dataclass(frozen=True, slots=True)
class UnderstandingCacheCandidate:
    cache_id: str
    query_text: str
    understanding: RequestUnderstanding
    similarity: float


@dataclass(frozen=True, slots=True)
class UnderstandingCacheHit:
    cache_id: str
    understanding: RequestUnderstanding
    similarity: float


@dataclass(frozen=True, slots=True)
class UnderstandingCacheProbe:
    query_text: str
    language: str
    context_key: str
    literal_key: str
    vector: list[float]
    descriptor: EmbeddingDescriptor
    hit: UnderstandingCacheHit | None = None


def _normalized_text(value: str) -> str:
    return " ".join(str(value).split())


def literal_key(value: str) -> str:
    """Partition high-risk literals such as hosts, paths, ports and time values."""

    tokens = sorted(
        {
            token.casefold().strip(".,;!?()[]{}")
            for token in _LITERAL_TOKEN.findall(_normalized_text(value))
            if token.strip(".,;!?()[]{}")
        }
    )
    return hashlib.sha256(
        json.dumps(tokens, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def understanding_is_reusable(
    understanding: RequestUnderstanding,
    query_text: str,
    *,
    min_confidence: float,
) -> bool:
    """Reject labels that are unresolved, weak, or bound to another request."""

    if (
        understanding.request_type == "unknown"
        or understanding.confidence < min_confidence
    ):
        return False
    current = _normalized_text(query_text).casefold()
    bound_values = {
        str(value).strip()
        for value in understanding.seed_entities
        if str(value).strip()
    }
    bound_values.update(
        str(item.target).strip()
        for item in understanding.information_needed
        if str(item.target).strip()
    )
    return all(value.casefold() in current for value in bound_values)


def _semantic_signature(understanding: RequestUnderstanding) -> str:
    value = understanding.model_dump(mode="json")
    for field in ("objective", "explanation", "confidence"):
        value.pop(field, None)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def select_understanding_cache_hit(
    candidates: list[UnderstandingCacheCandidate],
    *,
    similarity_threshold: float,
    ambiguity_margin: float,
) -> UnderstandingCacheHit | None:
    """Return one unambiguous high-similarity label, otherwise fail open to the LLM."""

    eligible = sorted(
        (
            item
            for item in candidates
            if item.similarity >= similarity_threshold
        ),
        key=lambda item: (-item.similarity, item.cache_id),
    )
    if not eligible:
        return None
    best = eligible[0]
    best_signature = _semantic_signature(best.understanding)
    for other in eligible[1:]:
        if best.similarity - other.similarity > ambiguity_margin:
            break
        if _semantic_signature(other.understanding) != best_signature:
            return None
    return UnderstandingCacheHit(
        cache_id=best.cache_id,
        understanding=best.understanding,
        similarity=best.similarity,
    )


class UnderstandingSemanticCache:
    """LLM-supervised semantic cache for request-understanding labels."""

    def __init__(
        self,
        redis: Redis,
        embeddings: EmbeddingRegistry,
        settings: UnderstandingSemanticCacheSettings,
    ) -> None:
        self.redis = redis
        self.embeddings = embeddings
        self.settings = settings
        self._ready_indexes: set[str] = set()

    def _descriptor(self) -> EmbeddingDescriptor:
        return self.embeddings.descriptor(route_name=self.settings.embedding_route)

    def _index_name(self, descriptor: EmbeddingDescriptor) -> str:
        return (
            f"idx:nerdush:{self.settings.index_namespace}:"
            f"{self.settings.schema_version}:{descriptor.index_suffix}"
        )

    def _prefix(self, descriptor: EmbeddingDescriptor) -> str:
        return (
            f"nerdush:{self.settings.key_namespace}:"
            f"{self.settings.schema_version}:{descriptor.index_suffix}:"
        )

    @staticmethod
    def _vector_bytes(vector: list[float]) -> bytes:
        values = array("f", vector)
        if sys.byteorder != "little":
            values.byteswap()
        return values.tobytes()

    @staticmethod
    def _text(value: object) -> str:
        return value.decode() if isinstance(value, bytes) else str(value)

    @staticmethod
    def _safe_language(language: str) -> str:
        value = re.sub(r"[^a-z0-9_-]", "", str(language).casefold())
        return value or "xx"

    @staticmethod
    def _context_key(language: str, route_hint: dict) -> str:
        requirements = route_hint.get("evidence_requirements", {})
        if not isinstance(requirements, dict):
            requirements = {}
        policy = route_hint.get("policy", {})
        if not isinstance(policy, dict):
            policy = {}
        payload = {
            "language": language,
            "decision_status": str(route_hint.get("decision_status", "")),
            "path_id": str(route_hint.get("path_id", "")),
            "destination": str(route_hint.get("destination", "")),
            "data_paths": sorted(
                str(item)
                for item in requirements.get("data_paths", ())
                if str(item).strip()
            ),
            "requires_live_evidence": bool(policy.get("requires_live_evidence", False)),
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    async def _ensure_index(self, descriptor: EmbeddingDescriptor) -> None:
        name = self._index_name(descriptor)
        if name in self._ready_indexes:
            return
        try:
            await self.redis.ft(name).info()
        except ResponseError:
            try:
                await self.redis.ft(name).create_index(
                    [
                        TextField("query"),
                        TextField("understanding_json"),
                        TagField("language"),
                        TagField("context_key"),
                        TagField("literal_key"),
                        TagField("request_type"),
                        TagField("embedding_identity"),
                        TagField("status"),
                        NumericField("created_at", sortable=True),
                        NumericField("last_hit_at", sortable=True),
                        NumericField("hit_count", sortable=True),
                        VectorField(
                            "vector",
                            "HNSW",
                            {
                                "TYPE": "FLOAT32",
                                "DIM": descriptor.dimensions,
                                "DISTANCE_METRIC": "COSINE",
                                "M": self.settings.hnsw_m,
                                "EF_CONSTRUCTION": self.settings.hnsw_ef_construction,
                                "EF_RUNTIME": self.settings.hnsw_ef_runtime,
                            },
                        ),
                    ],
                    definition=IndexDefinition(
                        prefix=[self._prefix(descriptor)],
                        index_type=IndexType.HASH,
                    ),
                )
            except ResponseError as exc:
                message = str(exc).casefold()
                if not any(token in message for token in ("already exists", "index exists")):
                    raise
        self._ready_indexes.add(name)

    async def lookup(
        self,
        query_text: str,
        *,
        language: str,
        route_hint: dict,
    ) -> UnderstandingCacheProbe | None:
        text = _normalized_text(query_text)
        if (
            not self.settings.enabled
            or not text
            or len(text) > self.settings.max_query_chars
        ):
            return None
        safe_language = self._safe_language(language)
        context_key = self._context_key(safe_language, route_hint)
        query_literal_key = literal_key(text)
        embedding = await self.embeddings.embed_document_result(
            f"language:{safe_language}\nrequest:{text}",
            route_name=self.settings.embedding_route,
        )
        descriptor = embedding.descriptor
        await self._ensure_index(descriptor)
        search = (
            Query(
                "(@status:{ready} "
                f"@language:{{{safe_language}}} "
                f"@context_key:{{{context_key}}} "
                f"@literal_key:{{{query_literal_key}}})"
                "=>[KNN $limit @vector $query_vector AS distance]"
            )
            .sort_by("distance")
            .return_fields("cache_id", "query", "understanding_json", "distance")
            .dialect(2)
        )
        result = await self.redis.ft(self._index_name(descriptor)).search(
            search,
            query_params={
                "limit": self.settings.top_k,
                "query_vector": self._vector_bytes(embedding.vector),
            },
        )
        candidates: list[UnderstandingCacheCandidate] = []
        for doc in result.docs:
            try:
                understanding = RequestUnderstanding.model_validate_json(
                    self._text(getattr(doc, "understanding_json"))
                )
            except (TypeError, ValueError):
                continue
            if not understanding_is_reusable(
                understanding,
                text,
                min_confidence=self.settings.min_confidence_to_store,
            ):
                continue
            distance = float(getattr(doc, "distance", 1.0))
            candidates.append(
                UnderstandingCacheCandidate(
                    cache_id=self._text(getattr(doc, "cache_id", "")),
                    query_text=self._text(getattr(doc, "query", "")),
                    understanding=understanding,
                    similarity=max(-1.0, min(1.0, 1.0 - distance)),
                )
            )
        hit = select_understanding_cache_hit(
            candidates,
            similarity_threshold=self.settings.similarity_threshold,
            ambiguity_margin=self.settings.ambiguity_margin,
        )
        if hit is not None:
            key = f"{self._prefix(descriptor)}{hit.cache_id}"
            now = int(time.time())
            await self.redis.hincrby(key, "hit_count", 1)
            await self.redis.hset(key, mapping={"last_hit_at": now})
        return UnderstandingCacheProbe(
            query_text=text,
            language=safe_language,
            context_key=context_key,
            literal_key=query_literal_key,
            vector=embedding.vector,
            descriptor=descriptor,
            hit=hit,
        )

    async def store(
        self,
        probe: UnderstandingCacheProbe | None,
        understanding: RequestUnderstanding,
    ) -> bool:
        if probe is None or not understanding_is_reusable(
            understanding,
            probe.query_text,
            min_confidence=self.settings.min_confidence_to_store,
        ):
            return False
        cache_id = hashlib.sha256(
            (
                probe.language
                + "\0"
                + probe.context_key
                + "\0"
                + probe.literal_key
                + "\0"
                + probe.query_text.casefold()
            ).encode("utf-8")
        ).hexdigest()
        key = f"{self._prefix(probe.descriptor)}{cache_id}"
        now = int(time.time())
        await self.redis.hset(
            key,
            mapping={
                "cache_id": cache_id,
                "query": probe.query_text,
                "understanding_json": understanding.model_dump_json(),
                "language": probe.language,
                "context_key": probe.context_key,
                "literal_key": probe.literal_key,
                "request_type": understanding.request_type,
                "embedding_identity": probe.descriptor.identity,
                "status": "ready",
                "created_at": now,
                "last_hit_at": 0,
                "hit_count": 0,
                "vector": self._vector_bytes(probe.vector),
            },
        )
        if self.settings.retention_seconds > 0:
            await self.redis.expire(key, self.settings.retention_seconds)
        logger.info(
            "REQUEST_UNDERSTANDING_CACHE_STORED cache_id=%s request_type=%s",
            cache_id,
            understanding.request_type,
        )
        return True
