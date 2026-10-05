# Semantic cache for typed request understanding.
# Cached interpretations may save a model call, but they do not create new
# infrastructure evidence.

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Mapping, Sequence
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

from .intent import (
    InformationRequest,
    RequestUnderstanding,
    normalize_evidence_dependencies,
)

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
    context_digest: str
    contextual: bool
    entities: tuple[str, ...]
    vector: list[float]
    descriptor: EmbeddingDescriptor
    hit: UnderstandingCacheHit | None = None


@dataclass(frozen=True, slots=True)
class UnderstandingValidationResult:
    status: str
    tags: tuple[str, ...]
    reason: str = ""


# Format the as text from value.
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


# Format the normalized text from value.
def _normalized_text(value: str) -> str:
    return " ".join(str(value).split())


# Produce unique for the agent's evidence workflow.
def _unique(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            value
            for raw in values
            if (value := _normalized_text(str(raw))).strip()
        )
    )


# Check contains value for the agent's evidence workflow.
def _contains_value(value: Any, needles: Sequence[str]) -> bool:
    if isinstance(value, str):
        folded = value.casefold()
        return any(needle.casefold() in folded for needle in needles)
    if isinstance(value, dict):
        return any(_contains_value(item, needles) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_value(item, needles) for item in value)
    return False


# Format the replace text from value and replacements.
def _replace_text(value: str, replacements: dict[str, str]) -> str:
    result = str(value)
    for old in sorted(replacements, key=len, reverse=True):
        if not old:
            continue
        result = re.sub(re.escape(old), replacements[old], result, flags=re.IGNORECASE)
    return result


# Produce replace values for the agent's evidence workflow.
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


def _semantic_context_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Drop provider transcript fields from semantic-cache context."""

    keys = (
        "user_request",
        "language",
        "request_type",
        "objective",
        "seed_entities",
        "information_needed",
    )
    return {key: entry[key] for key in keys if key in entry}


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
    conversation_context: Sequence[Mapping[str, Any]] = (),
    context_entries: int = 4,
) -> str:
    """Combine current intent with compact, evidence-free conversation semantics."""

    replacements = {value: "<asset>" for value in _unique(entity_mentions)}
    normalized = _normalized_text(_replace_text(query_text, replacements)).casefold()
    selected = list(conversation_context)
    if context_entries > 0:
        selected = selected[-context_entries:]
    context_lines = [
        json.dumps(
            _replace_values(_semantic_context_entry(entry), replacements),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).casefold()
        for entry in selected
        if isinstance(entry, Mapping)
    ]
    parts = [f"language:{language}"]
    if context_lines:
        parts.append("conversation_context:\n" + "\n".join(context_lines))
    parts.append(f"request:{normalized}")
    return "\n".join(parts)


def conversation_context_digest(
    entries: Sequence[Mapping[str, Any]],
    *,
    max_entries: int,
) -> str:
    """Hash the exact compact context used to disambiguate a cache entry."""

    selected = list(entries)
    if max_entries > 0:
        selected = selected[-max_entries:]
    canonical = [
        _semantic_context_entry(entry)
        for entry in selected
        if isinstance(entry, Mapping)
    ]
    return hashlib.sha256(
        json.dumps(
            canonical,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()


def understanding_is_cacheable(
    understanding: RequestUnderstanding,
    *,
    min_confidence: float,
) -> bool:
    """Accept only resolved, sufficiently confident LLM training examples."""

    return (
        understanding.request_type != "unknown"
        and understanding.confidence >= min_confidence
        and not understanding.role_explicit
        and not understanding.style_explicit
    )


def validate_understanding_record(
    understanding: RequestUnderstanding,
    *,
    min_confidence: float,
    contextual: bool,
    context_digest: str,
) -> UnderstandingValidationResult:
    """Validate cached semantics without collecting evidence or calling tools."""

    tags = ["schema_ok"]
    if not understanding_is_cacheable(
        understanding,
        min_confidence=min_confidence,
    ):
        return UnderstandingValidationResult(
            status="rejected",
            tags=(*tags, "confidence_or_intent_rejected"),
            reason="unknown request type or confidence below storage threshold",
        )
    tags.append("confidence_ok")
    if contextual:
        if not context_digest:
            return UnderstandingValidationResult(
                status="rejected",
                tags=(*tags, "context_missing"),
                reason="context-dependent entry has no conversation context digest",
            )
        tags.append("context_bound")
    else:
        tags.append("standalone")

    if understanding.request_type == "conversation":
        if understanding.seed_entities or understanding.information_needed:
            return UnderstandingValidationResult(
                status="rejected",
                tags=(*tags, "conversation_scope_rejected"),
                reason="conversation result carries infrastructure scope",
            )
        tags.append("conversation_scope_ok")
    else:
        if not understanding.information_needed:
            return UnderstandingValidationResult(
                status="rejected",
                tags=(*tags, "information_missing"),
                reason="non-conversation result has no information requirements",
            )
        if any(
            not item.information_kind.strip()
            for item in understanding.information_needed
        ):
            return UnderstandingValidationResult(
                status="rejected",
                tags=(*tags, "information_kind_missing"),
                reason="information requirement has no kind",
            )
        tags.append("information_present")

    return UnderstandingValidationResult(
        status="validated",
        tags=(*tags, "prompt_current", "catalog_current"),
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
            "conversation_level": understanding.conversation_level,
            "role": understanding.role,
            "style": understanding.style,
            "role_explicit": understanding.role_explicit,
            "style_explicit": understanding.style_explicit,
            "information_needed": information,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


# Produce bound entities for the agent's evidence workflow.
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


# Produce rebound information requests for the agent's evidence workflow.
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
    # Tone, reply language and requested style describe the original utterance,
    # not the reusable intent. Let the current user message govern communication.
    rebound.communication = {}
    # A reusable task interpretation cannot carry a previous turn's explicit persona instruction.
    if understanding.role_explicit or understanding.style_explicit:
        return None
    rebound.style = "auto"
    rebound.style_explicit = False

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
    return normalize_evidence_dependencies(rebound)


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

    # Initialize UnderstandingSemanticCache from the supplied settings and collaborators.
    def __init__(
        self,
        redis: Redis,
        embeddings: EmbeddingRegistry,
        settings: UnderstandingSemanticCacheSettings,
        *,
        semantic_catalog_hash: str = "",
    ) -> None:
        self.redis = redis
        self.embeddings = embeddings
        self.settings = settings
        digest = str(semantic_catalog_hash).strip().casefold()
        self.semantic_catalog_hash = digest
        self.catalog_version = (
            f"{settings.catalog_version}+semantic:{digest[:16]}"
            if digest
            else settings.catalog_version
        )
        self._indexes: dict[str, AsyncSearchIndex] = {}
        self._ready_indexes: set[str] = set()
        self._index_lock = asyncio.Lock()

    # Produce descriptor for the agent's evidence workflow.
    def _descriptor(self) -> EmbeddingDescriptor:
        return self.embeddings.descriptor(route_name=self.settings.embedding_route)

    # Produce index name for the agent's evidence workflow.
    def _index_name(self, descriptor: EmbeddingDescriptor) -> str:
        return (
            f"idx:nerdush:{self.settings.index_namespace}:"
            f"{self.settings.schema_version}:{descriptor.index_suffix}"
        )

    # Produce prefix for the agent's evidence workflow.
    def _prefix(self, descriptor: EmbeddingDescriptor) -> str:
        return (
            f"nerdush:{self.settings.key_namespace}:"
            f"{self.settings.schema_version}:{descriptor.index_suffix}:"
        )

    # Produce safe language for the agent's evidence workflow.
    @staticmethod
    def _safe_language(language: str) -> str:
        value = re.sub(r"[^a-z0-9_-]", "", str(language).casefold())
        return value or "xx"

    # Build the context key from route_hint and context_digest.
    def _context_key(
        self,
        route_hint: dict[str, Any],
        *,
        context_digest: str,
    ) -> str:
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
            "conversation_context": context_digest,
            "prompt_version": self.settings.prompt_version,
            "catalog_version": self.catalog_version,
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()

    # Produce schema for the agent's evidence workflow.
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
                    {"name": "prompt_version", "type": "tag"},
                    {"name": "catalog_version", "type": "tag"},
                    {"name": "contextual", "type": "tag"},
                    {"name": "validation_tags", "type": "tag"},
                    {"name": "created_at", "type": "numeric"},
                    {"name": "last_validated_at", "type": "numeric"},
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

    # Produce index for the agent's evidence workflow.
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

    # Ensure index.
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

    # Record hit.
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

    async def validate_pending(self) -> dict[str, int]:
        """Validate cached understand results without tools or evidence collection."""

        stats = {"examined": 0, "validated": 0, "rejected": 0, "stale": 0}
        if not self.settings.enabled or not self.settings.background_validation_enabled:
            return stats

        descriptor = self._descriptor()
        prefix = self._prefix(descriptor)
        now = int(time.time())
        async for redis_key in self.redis.scan_iter(
            match=f"{prefix}*",
            count=self.settings.validation_scan_count,
        ):
            if stats["examined"] >= self.settings.validation_batch_size:
                break
            payload = await self.redis.hgetall(redis_key)
            record: dict[str, str] = {}
            for raw_key, raw_value in payload.items():
                key = _as_text(raw_key)
                if key == "vector":
                    # RedisVL stores the embedding as raw float32 bytes in the
                    # same HASH as the UTF-8 metadata. Validation only needs
                    # metadata, so decoding the vector would be both wasteful
                    # and invalid for arbitrary binary values.
                    continue
                record[key] = _as_text(raw_value)
            status = record.get("status", "")
            try:
                last_validated_at = int(record.get("last_validated_at", "0") or 0)
            except ValueError:
                last_validated_at = 0
            if (
                status in {"validated", "rejected", "stale"}
                and now - last_validated_at < self.settings.validation_ttl_seconds
            ):
                continue

            stats["examined"] += 1
            if (
                record.get("prompt_version") != self.settings.prompt_version
                or record.get("catalog_version") != self.catalog_version
            ):
                normalized_json = ""
                validation_tags: tuple[str, ...] = ()
                result = UnderstandingValidationResult(
                    status="stale",
                    tags=("version_stale",),
                    reason="prompt or catalog version changed",
                )
            else:
                try:
                    understanding = RequestUnderstanding.model_validate_json(
                        record["understanding_json"]
                    )
                    normalized = normalize_evidence_dependencies(understanding)
                    normalized_json = (
                        normalized.model_dump_json()
                        if normalized != understanding
                        else ""
                    )
                    validation_tags = (
                        ("dependencies_enriched",) if normalized_json else ()
                    )
                    result = validate_understanding_record(
                        normalized,
                        min_confidence=self.settings.min_confidence_to_store,
                        contextual=record.get("contextual") == "true",
                        context_digest=record.get("context_digest", ""),
                    )
                except (KeyError, TypeError, ValueError):
                    normalized_json = ""
                    validation_tags = ()
                    result = UnderstandingValidationResult(
                        status="rejected",
                        tags=("schema_rejected",),
                        reason="cached understanding does not match the current schema",
                    )

            update: dict[str, object] = {
                "status": result.status,
                "validation_tags": ",".join(
                    (*result.tags, *validation_tags, "background_checked")
                ),
                "validation_reason": result.reason,
                "last_validated_at": now,
            }
            if normalized_json:
                update["understanding_json"] = normalized_json
            await self.redis.hset(redis_key, mapping=update)
            stats[result.status] += 1

        if stats["examined"]:
            logger.info("REQUEST_UNDERSTANDING_CACHE_VALIDATED stats=%s", stats)
        return stats

    # Find a semantically similar, valid interpretation of this user request.
    # A cache hit saves understanding work but does not satisfy fresh evidence
    # requirements.
    async def lookup(
        self,
        query_text: str,
        *,
        language: str,
        route_hint: dict[str, Any],
        entities: Sequence[str] = (),
        entity_mentions: Sequence[str] = (),
        conversation_context: Sequence[Mapping[str, Any]] = (),
        context_entities: Sequence[str] = (),
    ) -> UnderstandingCacheProbe | None:
        text = _normalized_text(query_text)
        if (
            not self.settings.enabled
            or not text
            or len(text) > self.settings.max_query_chars
        ):
            return None

        safe_language = self._safe_language(language)
        direct_entities = _unique(entities)
        contextual = bool(conversation_context)
        selected_context = list(conversation_context) if contextual else []
        current_entities = direct_entities or _unique(context_entities)
        context_digest = (
            conversation_context_digest(
                selected_context,
                max_entries=self.settings.context_entries,
            )
            if contextual
            else ""
        )
        embedding_text = normalized_embedding_text(
            text,
            language=safe_language,
            entity_mentions=entity_mentions,
            conversation_context=selected_context,
            context_entries=self.settings.context_entries,
        )
        embedding = await self.embeddings.embed_document_result(
            embedding_text,
            route_name=self.settings.embedding_route,
        )
        index = await self._ensure_index(embedding.descriptor)
        context_key = self._context_key(
            route_hint,
            context_digest=context_digest,
        )
        filter_expression = (
            (Tag("status") == "validated")
            & (Tag("language") == safe_language)
            & (Tag("context_key") == context_key)
            & (Tag("prompt_version") == self.settings.prompt_version)
            & (Tag("catalog_version") == self.catalog_version)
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
            context_digest=context_digest,
            contextual=contextual,
            entities=current_entities,
            vector=embedding.vector,
            descriptor=embedding.descriptor,
            hit=hit,
        )

    # Save a typed understanding for later semantic lookup.
    # Only the interpretation is cached; infrastructure facts retain their source
    # lifecycle.
    async def store(
        self,
        probe: UnderstandingCacheProbe | None,
        understanding: RequestUnderstanding,
    ) -> bool:
        understanding = normalize_evidence_dependencies(understanding)
        if probe is None or not understanding_is_cacheable(
            understanding,
            min_confidence=self.settings.min_confidence_to_store,
        ):
            return False

        index = await self._ensure_index(probe.descriptor)
        validation = validate_understanding_record(
            understanding,
            min_confidence=self.settings.min_confidence_to_store,
            contextual=probe.contextual,
            context_digest=probe.context_digest,
        )
        if validation.status != "validated":
            return False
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
        background_validation = self.settings.background_validation_enabled
        await index.load(
            [
                {
                    "cache_id": cache_id,
                    "query": probe.query_text,
                    "understanding_json": understanding.model_dump_json(),
                    "language": probe.language,
                    "context_key": probe.context_key,
                    "context_digest": probe.context_digest,
                    "contextual": "true" if probe.contextual else "false",
                    "request_type": understanding.request_type,
                    "embedding_identity": probe.descriptor.identity,
                    "prompt_version": self.settings.prompt_version,
                    "catalog_version": self.catalog_version,
                    "status": "candidate" if background_validation else "validated",
                    "validation_tags": (
                        "pending"
                        if background_validation
                        else ",".join(validation.tags)
                    ),
                    "validation_reason": "",
                    "created_at": now,
                    "last_validated_at": 0 if background_validation else now,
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
