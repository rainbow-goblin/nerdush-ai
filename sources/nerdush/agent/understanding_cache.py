from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import WatchError
from redisvl.index import AsyncSearchIndex
from redisvl.query import VectorQuery
from redisvl.query.filter import Tag
from redisvl.redis.utils import array_to_buffer
from redisvl.schema import IndexSchema

from nerdush.config import UnderstandingSemanticCacheSettings
from nerdush.models.embeddings import EmbeddingDescriptor, EmbeddingRegistry

from .context_broker import InformationRequest, RequestUnderstanding

logger = logging.getLogger(__name__)

_TEMPORAL_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE | re.UNICODE)
    for pattern in (
        r"\b(?:today|yesterday|tomorrow|tonight)\b",
        r"\b(?:last|past|next)\s+(?:\d+|one|two|three|few)\s+[\w-]+",
        r"\b(?:since|from)\s+[^,.;!?]+",
        r"\b(?:сегодня|вчера|завтра|сейчас|за\s+сегодня|за\s+вчера)\b",
        r"\b(?:за|в\s+течение)\s+последн\w*\s+(?:\d+\s+)?[\w-]+",
        r"(?:היום|אתמול|מחר|בשעות האחרונות|בימים האחרונים)",
        r"\b(?:hoy|ayer|mañana|últim[oa]s?|pasad[oa]s?)\b(?:\s+[^,.;!?]+)?",
        r"\b(?:hoje|ontem|amanhã|últim[oa]s?|passad[oa]s?)\b(?:\s+[^,.;!?]+)?",
    )
)


@dataclass(frozen=True, slots=True)
class UnderstandingCacheCandidate:
    cache_id: str
    redis_key: str
    query_text: str
    understanding: RequestUnderstanding
    similarity: float


@dataclass(frozen=True, slots=True)
class UnderstandingCacheHit:
    cache_id: str
    redis_key: str
    understanding: RequestUnderstanding
    similarity: float


@dataclass(frozen=True, slots=True)
class UnderstandingCacheProbe:
    query_text: str
    embedding_text: str
    language: str
    context_key: str
    entities: tuple[str, ...]
    vector: list[float]
    descriptor: EmbeddingDescriptor
    hit: UnderstandingCacheHit | None = None


def _as_text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def _vector_to_hash_value(
    vector: Sequence[float], *, expected_dimensions: int
) -> bytes:
    """Encode one vector for Redis HASH storage after validating its dimensions."""

    actual_dimensions = len(vector)
    if actual_dimensions != expected_dimensions:
        raise ValueError(
            "Embedding dimension mismatch: "
            f"expected {expected_dimensions}, got {actual_dimensions}"
        )
    return array_to_buffer(list(vector), dtype="float32")


def _normalized_text(value: str) -> str:
    return " ".join(str(value).split())


def _unique(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            value
            for raw in values
            if (value := _normalized_text(str(raw))).strip()
        )
    )


def _contains_value(value: Any, needles: Sequence[str]) -> bool:
    if isinstance(value, str):
        folded = value.casefold()
        return any(needle.casefold() in folded for needle in needles)
    if isinstance(value, dict):
        return any(_contains_value(item, needles) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_value(item, needles) for item in value)
    return False


def _replace_text(value: str, replacements: dict[str, str]) -> str:
    result = str(value)
    for old in sorted(replacements, key=len, reverse=True):
        if not old:
            continue
        result = re.sub(re.escape(old), replacements[old], result, flags=re.IGNORECASE)
    return result


def _replace_values(value: Any, replacements: dict[str, str]) -> Any:
    if isinstance(value, str):
        return _replace_text(value, replacements)
    if isinstance(value, list):
        return [_replace_values(item, replacements) for item in value]
    if isinstance(value, tuple):
        return tuple(_replace_values(item, replacements) for item in value)
    if isinstance(value, dict):
        return {
            str(key): _replace_values(item, replacements)
            for key, item in value.items()
        }
    return value


def extract_time_window(query_text: str) -> str:
    """Return the explicit temporal phrase carried by the current request."""

    matches: list[tuple[int, str]] = []
    for pattern in _TEMPORAL_PATTERNS:
        for match in pattern.finditer(query_text):
            matches.append((match.start(), _normalized_text(match.group(0))))
    values = list(dict.fromkeys(value for _, value in sorted(matches)))
    if any(
        re.search(
            r"(?:\btoday\b|\bсегодня\b|за\s+сегодня|היום|\bhoy\b|\bhoje\b)",
            value,
            re.IGNORECASE | re.UNICODE,
        )
        for value in values
    ):
        return "today"
    return "; ".join(values)


def normalized_embedding_text(
    query_text: str,
    *,
    language: str,
    entity_mentions: Sequence[str] = (),
) -> str:
    """Remove request-local asset values while retaining the semantic operation."""

    replacements = {value: "<asset>" for value in _unique(entity_mentions)}
    normalized = _normalized_text(_replace_text(query_text, replacements)).casefold()
    return f"language:{language}\nrequest:{normalized}"


def understanding_is_cacheable(
    understanding: RequestUnderstanding,
    *,
    min_confidence: float,
) -> bool:
    """Accept only resolved, sufficiently confident LLM training examples."""

    return (
        understanding.request_type != "unknown"
        and understanding.confidence >= min_confidence
    )


def _semantic_signature(understanding: RequestUnderstanding) -> str:
    """Describe invariant intent fields, excluding request-local slot values."""

    information = sorted(
        (
            {
                "information_kind": item.information_kind,
                "data_paths": sorted(dict.fromkeys(item.data_paths)),
                "priority": item.priority,
            }
            for item in understanding.information_needed
        ),
        key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":")),
    )
    return json.dumps(
        {
            "request_type": understanding.request_type,
            "complexity": understanding.complexity,
            "information_needed": information,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _bound_entities(understanding: RequestUnderstanding) -> tuple[str, ...]:
    return _unique(
        [
            *understanding.seed_entities,
            *(
                item.target
                for item in understanding.information_needed
                if item.target.strip()
            ),
        ]
    )


def _rebound_information_requests(
    requests: Sequence[InformationRequest],
    *,
    old_entities: Sequence[str],
    current_entities: Sequence[str],
    cached_time_window: str,
    current_time_window: str,
) -> list[InformationRequest]:
    result: list[InformationRequest] = []
    old = _unique(old_entities)
    current = _unique(current_entities)
    time_replacements = (
        {cached_time_window: current_time_window}
        if cached_time_window and current_time_window
        else {}
    )

    for request in requests:
        payload = request.model_dump(mode="python")
        is_entity_bound = bool(old) and (
            request.target.casefold() in {item.casefold() for item in old}
            or _contains_value(
                {
                    "subject": request.subject,
                    "reason": request.reason,
                    "parameters": request.parameters,
                },
                old,
            )
        )
        if is_entity_bound:
            for entity in current:
                replacements = {
                    **{previous: entity for previous in old},
                    **time_replacements,
                }
                rebound = _replace_values(payload, replacements)
                rebound["target"] = entity
                result.append(InformationRequest.model_validate(rebound))
            continue

        replacements = {
            **(
                {previous: current[0] for previous in old}
                if old and len(current) == 1
                else {}
            ),
            **time_replacements,
        }
        result.append(
            InformationRequest.model_validate(_replace_values(payload, replacements))
        )

    deduplicated: dict[str, InformationRequest] = {}
    for request in result:
        signature = json.dumps(
            request.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        deduplicated.setdefault(signature, request)
    return list(deduplicated.values())


def rebind_understanding(
    understanding: RequestUnderstanding,
    query_text: str,
    *,
    current_entities: Sequence[str],
    similarity: float,
) -> RequestUnderstanding | None:
    """Bind a cached intent template to the current request's concrete slots."""

    old_entities = _bound_entities(understanding)
    entities = _unique(current_entities)
    if old_entities and not entities:
        return None

    current_time_window = extract_time_window(query_text)
    if understanding.time_window and not current_time_window:
        # A cached temporal constraint may never leak into a request whose
        # current time expression could not be resolved deterministically.
        return None

    rebound = understanding.model_copy(deep=True)
    rebound.objective = _normalized_text(query_text)
    rebound.seed_entities = list(entities)
    rebound.time_window = current_time_window

    default_replacements: dict[str, str] = {}
    if old_entities and entities:
        current_label = ", ".join(entities)
        default_replacements.update(
            {previous: current_label for previous in old_entities}
        )
    if understanding.time_window and current_time_window:
        default_replacements[understanding.time_window] = current_time_window

    rebound.symptoms = [
        _replace_text(item, default_replacements) for item in understanding.symptoms
    ]
    rebound.assumptions = [
        _replace_text(item, default_replacements) for item in understanding.assumptions
    ]
    rebound.information_needed = _rebound_information_requests(
        understanding.information_needed,
        old_entities=old_entities,
        current_entities=entities,
        cached_time_window=understanding.time_window,
        current_time_window=current_time_window,
    )
    rebound.explanation = _replace_text(
        understanding.explanation, default_replacements
    )
    rebound.confidence = min(understanding.confidence, max(0.0, similarity))
    return rebound


def select_understanding_cache_hit(
    candidates: list[UnderstandingCacheCandidate],
    *,
    similarity_threshold: float,
    ambiguity_margin: float,
) -> UnderstandingCacheHit | None:
    """Return one high-similarity intent when nearby templates agree."""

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
        redis_key=best.redis_key,
        understanding=best.understanding,
        similarity=best.similarity,
    )


class UnderstandingSemanticCache:
    """RedisVL/HNSW cache trained by successful request-understanding LLM calls."""

    def __init__(
        self,
        redis: Redis,
        embeddings: EmbeddingRegistry,
        settings: UnderstandingSemanticCacheSettings,
    ) -> None:
        self.redis = redis
        self.embeddings = embeddings
        self.settings = settings
        self._indexes: dict[str, AsyncSearchIndex] = {}
        self._ready_indexes: set[str] = set()
        self._index_lock = asyncio.Lock()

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
    def _safe_language(language: str) -> str:
        value = re.sub(r"[^a-z0-9_-]", "", str(language).casefold())
        return value or "xx"

    @staticmethod
    def _context_key(route_hint: dict[str, Any]) -> str:
        requirements = route_hint.get("evidence_requirements", {})
        if not isinstance(requirements, dict):
            requirements = {}
        policy = route_hint.get("policy", {})
        if not isinstance(policy, dict):
            policy = {}
        payload = {
            "data_paths": sorted(
                str(item)
                for item in requirements.get("data_paths", ())
                if str(item).strip()
            ),
            "requires_live_evidence": bool(
                policy.get("requires_live_evidence", False)
            ),
            "delegation_level": str(policy.get("delegation_level", "")),
            "delegation_policy": str(route_hint.get("delegation_policy", "")),
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()

    def _schema(self, descriptor: EmbeddingDescriptor) -> IndexSchema:
        return IndexSchema.from_dict(
            {
                "index": {
                    "name": self._index_name(descriptor),
                    "prefix": self._prefix(descriptor),
                    "key_separator": "",
                    "storage_type": "hash",
                },
                "fields": [
                    {"name": "language", "type": "tag"},
                    {"name": "context_key", "type": "tag"},
                    {"name": "request_type", "type": "tag"},
                    {"name": "status", "type": "tag"},
                    {"name": "created_at", "type": "numeric"},
                    {
                        "name": "vector",
                        "type": "vector",
                        "attrs": {
                            "algorithm": "hnsw",
                            "dims": descriptor.dimensions,
                            "distance_metric": "cosine",
                            "datatype": "float32",
                            "m": self.settings.hnsw_m,
                            "ef_construction": self.settings.hnsw_ef_construction,
                            "ef_runtime": self.settings.hnsw_ef_runtime,
                        },
                    },
                ],
            }
        )

    def _index(self, descriptor: EmbeddingDescriptor) -> AsyncSearchIndex:
        name = self._index_name(descriptor)
        index = self._indexes.get(name)
        if index is None:
            index = AsyncSearchIndex(
                schema=self._schema(descriptor),
                redis_client=self.redis,
            )
            self._indexes[name] = index
        return index

    async def _ensure_index(
        self, descriptor: EmbeddingDescriptor
    ) -> AsyncSearchIndex:
        name = self._index_name(descriptor)
        index = self._index(descriptor)
        if name in self._ready_indexes:
            return index
        async with self._index_lock:
            if name not in self._ready_indexes:
                await index.create()
                self._ready_indexes.add(name)
        return index

    async def _record_hit(self, redis_key: str) -> None:
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                await pipe.watch(redis_key)
                if not await pipe.exists(redis_key):
                    await pipe.reset()
                    return
                pipe.multi()
                pipe.hincrby(redis_key, "hit_count", 1)
                pipe.hset(redis_key, mapping={"last_hit_at": int(time.time())})
                await pipe.execute()
        except WatchError:
            return

    async def lookup(
        self,
        query_text: str,
        *,
        language: str,
        route_hint: dict[str, Any],
        entities: Sequence[str] = (),
        entity_mentions: Sequence[str] = (),
    ) -> UnderstandingCacheProbe | None:
        text = _normalized_text(query_text)
        if (
            not self.settings.enabled
            or not text
            or len(text) > self.settings.max_query_chars
        ):
            return None

        safe_language = self._safe_language(language)
        current_entities = _unique(entities)
        embedding_text = normalized_embedding_text(
            text,
            language=safe_language,
            entity_mentions=entity_mentions,
        )
        embedding = await self.embeddings.embed_document_result(
            embedding_text,
            route_name=self.settings.embedding_route,
        )
        index = await self._ensure_index(embedding.descriptor)
        context_key = self._context_key(route_hint)
        filter_expression = (
            (Tag("status") == "ready")
            & (Tag("language") == safe_language)
            & (Tag("context_key") == context_key)
        )
        query = VectorQuery(
            vector=embedding.vector,
            vector_field_name="vector",
            return_fields=["query", "understanding_json"],
            filter_expression=filter_expression,
            dtype="float32",
            num_results=self.settings.top_k,
            return_score=True,
            ef_runtime=self.settings.hnsw_ef_runtime,
            normalize_vector_distance=True,
        )
        rows = await index.query(query)
        candidates: list[UnderstandingCacheCandidate] = []
        for row in rows:
            try:
                cached = RequestUnderstanding.model_validate_json(
                    _as_text(row["understanding_json"])
                )
                similarity = float(row["vector_distance"])
                rebound = rebind_understanding(
                    cached,
                    text,
                    current_entities=current_entities,
                    similarity=similarity,
                )
            except (KeyError, TypeError, ValueError):
                # One stale or schema-incompatible cache record must not make
                # the entire semantic-cache lookup unavailable.
                continue
            if rebound is None:
                continue
            redis_key = _as_text(row.get("id", ""))
            candidates.append(
                UnderstandingCacheCandidate(
                    cache_id=redis_key.rsplit(":", 1)[-1],
                    redis_key=redis_key,
                    query_text=_as_text(row.get("query", "")),
                    understanding=rebound,
                    similarity=similarity,
                )
            )

        hit = select_understanding_cache_hit(
            candidates,
            similarity_threshold=self.settings.similarity_threshold,
            ambiguity_margin=self.settings.ambiguity_margin,
        )
        if hit is not None:
            await self._record_hit(hit.redis_key)
        return UnderstandingCacheProbe(
            query_text=text,
            embedding_text=embedding_text,
            language=safe_language,
            context_key=context_key,
            entities=current_entities,
            vector=embedding.vector,
            descriptor=embedding.descriptor,
            hit=hit,
        )

    async def store(
        self,
        probe: UnderstandingCacheProbe | None,
        understanding: RequestUnderstanding,
    ) -> bool:
        if probe is None or not understanding_is_cacheable(
            understanding,
            min_confidence=self.settings.min_confidence_to_store,
        ):
            return False

        index = await self._ensure_index(probe.descriptor)
        cache_id = hashlib.sha256(
            (
                probe.language
                + "\0"
                + probe.context_key
                + "\0"
                + probe.embedding_text
            ).encode("utf-8")
        ).hexdigest()
        now = int(time.time())
        await index.load(
            [
                {
                    "cache_id": cache_id,
                    "query": probe.query_text,
                    "understanding_json": understanding.model_dump_json(),
                    "language": probe.language,
                    "context_key": probe.context_key,
                    "request_type": understanding.request_type,
                    "embedding_identity": probe.descriptor.identity,
                    "status": "ready",
                    "created_at": now,
                    "last_hit_at": 0,
                    "hit_count": 0,
                    "vector": _vector_to_hash_value(
                        probe.vector,
                        expected_dimensions=probe.descriptor.dimensions,
                    ),
                }
            ],
            id_field="cache_id",
            ttl=(
                self.settings.retention_seconds
                if self.settings.retention_seconds > 0
                else None
            ),
        )
        logger.info(
            "REQUEST_UNDERSTANDING_CACHE_STORED cache_id=%s request_type=%s",
            cache_id,
            understanding.request_type,
        )
        return True
