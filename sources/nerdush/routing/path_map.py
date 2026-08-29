from __future__ import annotations

import hashlib
import logging
import sys
from array import array
from dataclasses import dataclass
from pathlib import Path

import yaml
from langchain_core.messages import AIMessage, HumanMessage
from redis.asyncio import Redis
from redis.commands.search.field import NumericField, TagField, TextField, VectorField
from redis.commands.search.index_definition import IndexDefinition, IndexType
from redis.commands.search.query import Query
from redis.exceptions import ResponseError

from nerdush.agent.delegation import explicit_delegation_level
from nerdush.config import ShadowRoutingSettings
from nerdush.models.embeddings import EmbeddingDescriptor, EmbeddingRegistry

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PathRecord:
    path_id: str
    description: str
    positive_examples: tuple[str, ...]
    negative_examples: tuple[str, ...]
    destination: str
    evidence_profile: str
    tool_group: str
    delegation_policy: str
    enabled: bool

    def canonical_text(self) -> str:
        return "\n".join(
            (
                f"path_id: {self.path_id}",
                f"description: {self.description}",
                "positive_examples:",
                *self.positive_examples,
                "negative_examples:",
                *self.negative_examples,
                f"destination: {self.destination}",
                f"evidence_profile: {self.evidence_profile}",
                f"tool_group: {self.tool_group}",
                f"delegation_policy: {self.delegation_policy}",
            )
        )

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.canonical_text().encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class RouteDecision:
    path_id: str = ""
    path_map_version: str = ""
    destination: str = ""
    similarity: float | None = None
    second_best_similarity: float | None = None
    decision_margin: float | None = None
    matched_record_ids: tuple[str, ...] = ()
    evidence_profile: str = ""
    tool_group: str = ""
    delegation_policy: str = ""
    hard_override: str = ""
    decision_status: str = "disabled"
    reason: str = "shadow_disabled"

    def as_dict(self) -> dict[str, object]:
        """Return the content-free observation safe for structured telemetry."""

        return {
            "path_id": self.path_id,
            "path_map_version": self.path_map_version,
            "destination": self.destination,
            "similarity": self.similarity,
            "second_best_similarity": self.second_best_similarity,
            "decision_margin": self.decision_margin,
            "matched_record_ids": list(self.matched_record_ids),
            "evidence_profile": self.evidence_profile,
            "tool_group": self.tool_group,
            "delegation_policy": self.delegation_policy,
            "hard_override": self.hard_override,
            "decision_status": self.decision_status,
            "reason": self.reason,
        }


class PathMapRouter:
    """Versioned Path Map projection and non-authoritative semantic decisions."""

    def __init__(
        self,
        redis: Redis,
        embeddings: EmbeddingRegistry,
        settings: ShadowRoutingSettings,
        *,
        path_map_file: Path | None = None,
    ) -> None:
        self.redis = redis
        self.embeddings = embeddings
        self.settings = settings
        self.path_map_file = path_map_file or (
            Path(__file__).resolve().parents[2]
            / "routing"
            / f"path-map.{settings.path_map_version}.yml"
        )
        self._records: dict[str, PathRecord] | None = None
        self._ready_index: str | None = None

    @staticmethod
    def _text(value: object) -> str:
        return value.decode() if isinstance(value, bytes) else str(value)

    @staticmethod
    def _vector_bytes(vector: list[float]) -> bytes:
        values = array("f", vector)
        if sys.byteorder != "little":
            values.byteswap()
        return values.tobytes()

    def _descriptor(self) -> EmbeddingDescriptor:
        return self.embeddings.descriptor(route_name=self.settings.embedding_route)

    def _index_name(self, descriptor: EmbeddingDescriptor) -> str:
        return (
            "idx:nerdush:path-map:"
            f"{self.settings.path_map_version}:{descriptor.index_suffix}"
        )

    def _prefix(self, descriptor: EmbeddingDescriptor) -> str:
        return (
            "nerdush:path-map:"
            f"{self.settings.path_map_version}:{descriptor.index_suffix}:"
        )

    def _records_or_raise(self) -> dict[str, PathRecord]:
        if self._records is not None:
            return self._records
        try:
            raw = yaml.safe_load(self.path_map_file.read_text(encoding="utf-8"))
        except OSError as exc:
            raise RuntimeError(
                f"Path Map file is unavailable: {self.path_map_file}"
            ) from exc
        if not isinstance(raw, dict):
            raise TypeError("Path Map must be a mapping")
        if str(raw.get("path_map_version", "")) != self.settings.path_map_version:
            raise RuntimeError("Path Map version does not match shadow routing config")
        values = raw.get("paths")
        if not isinstance(values, list) or not values:
            raise RuntimeError("Path Map requires at least one path record")

        records: dict[str, PathRecord] = {}
        for item in values:
            if not isinstance(item, dict):
                raise TypeError("Path Map record must be a mapping")
            path_id = str(item.get("path_id", "")).strip()
            if not path_id or path_id in records:
                raise RuntimeError("Path Map path_id values must be unique and non-empty")
            positive = item.get("positive_examples", [])
            negative = item.get("negative_examples", [])
            if not isinstance(positive, list) or not isinstance(negative, list):
                raise TypeError("Path Map examples must be lists")
            record = PathRecord(
                path_id=path_id,
                description=str(item.get("semantic_description", "")).strip(),
                positive_examples=tuple(str(value).strip() for value in positive if str(value).strip()),
                negative_examples=tuple(str(value).strip() for value in negative if str(value).strip()),
                destination=str(item.get("destination", "")).strip(),
                evidence_profile=str(item.get("evidence_profile", "")).strip(),
                tool_group=str(item.get("tool_group", "")).strip(),
                delegation_policy=str(item.get("delegation_policy", "")).strip(),
                enabled=bool(item.get("enabled", True)),
            )
            if not all(
                (
                    record.description,
                    record.destination,
                    record.evidence_profile,
                    record.tool_group,
                    record.delegation_policy,
                )
            ):
                raise RuntimeError(f"Path Map record {path_id} is incomplete")
            records[path_id] = record
        self._records = records
        return records

    async def initialize(self) -> None:
        """Create or synchronize the disposable vector projection from YAML."""

        if not self.settings.enabled:
            return
        records = self._records_or_raise()
        descriptor = self._descriptor()
        index_name = self._index_name(descriptor)
        if self._ready_index != index_name:
            try:
                await self.redis.ft(index_name).info()
            except ResponseError:
                await self.redis.ft(index_name).create_index(
                    [
                        TextField("record_text"),
                        TagField("path_id"),
                        TagField("enabled"),
                        TagField("embedding_identity"),
                        TagField("content_hash"),
                        NumericField("updated_at", sortable=True),
                        VectorField(
                            "vector",
                            "HNSW",
                            {
                                "TYPE": "FLOAT32",
                                "DIM": descriptor.dimensions,
                                "DISTANCE_METRIC": "COSINE",
                            },
                        ),
                    ],
                    definition=IndexDefinition(
                        prefix=[self._prefix(descriptor)], index_type=IndexType.HASH
                    ),
                )
            self._ready_index = index_name

        prefix = self._prefix(descriptor)
        for record in records.values():
            key = f"{prefix}{record.path_id}"
            current_hash = await self.redis.hget(key, "content_hash")
            current_identity = await self.redis.hget(key, "embedding_identity")
            if (
                self._text(current_hash) if current_hash is not None else ""
            ) == record.content_hash and (
                self._text(current_identity) if current_identity is not None else ""
            ) == descriptor.identity:
                continue
            embedding = await self.embeddings.embed_document_result(
                record.canonical_text(), route_name=self.settings.embedding_route
            )
            await self.redis.hset(
                key,
                mapping={
                    "record_text": record.canonical_text(),
                    "path_id": record.path_id,
                    "enabled": str(record.enabled).lower(),
                    "embedding_identity": embedding.descriptor.identity,
                    "content_hash": record.content_hash,
                    "updated_at": 1,
                    "vector": self._vector_bytes(embedding.vector),
                },
            )

        expected_keys = {f"{prefix}{record.path_id}" for record in records.values()}
        async for key in self.redis.scan_iter(match=f"{prefix}*"):
            if self._text(key) not in expected_keys:
                await self.redis.delete(key)

    @staticmethod
    def build_query(user_text: str, messages: list, *, context_chars: int) -> str:
        """Bound routing input to the current turn and a short canonical dialogue tail."""

        context: list[str] = []
        remaining = max(0, context_chars)
        for message in reversed(messages):
            if not isinstance(message, (HumanMessage, AIMessage)) or remaining <= 0:
                continue
            content = str(message.text).strip()
            if not content:
                continue
            trimmed = content[-remaining:]
            context.append(trimmed)
            remaining -= len(trimmed)
        context.reverse()
        return "\n".join([*context, str(user_text).strip()])

    def _decision_from_matches(
        self,
        matches: list[tuple[PathRecord, float]],
        *,
        hard_override: str = "",
    ) -> RouteDecision:
        if not matches:
            return RouteDecision(
                path_map_version=self.settings.path_map_version,
                decision_status="no_match",
                reason="no_enabled_path_records",
                hard_override=hard_override,
            )
        record, similarity = matches[0]
        second = matches[1][1] if len(matches) > 1 else None
        margin = similarity - second if second is not None else None
        if similarity < self.settings.similarity_threshold:
            status, reason = "no_match", "similarity_below_threshold"
        elif margin is not None and margin < self.settings.ambiguity_margin:
            status, reason = "ambiguous", "decision_margin_below_threshold"
        else:
            status, reason = "selected", "semantic_match"
        return RouteDecision(
            path_id=record.path_id,
            path_map_version=self.settings.path_map_version,
            destination=record.destination,
            similarity=round(similarity, 6),
            second_best_similarity=(round(second, 6) if second is not None else None),
            decision_margin=(round(margin, 6) if margin is not None else None),
            matched_record_ids=tuple(item.path_id for item, _ in matches),
            evidence_profile=record.evidence_profile,
            tool_group=record.tool_group,
            delegation_policy=record.delegation_policy,
            hard_override=hard_override,
            decision_status=status,
            reason=reason,
        )

    async def route(self, user_text: str, messages: list) -> RouteDecision:
        if not self.settings.enabled:
            return RouteDecision()
        try:
            records = self._records_or_raise()
            explicit_level = explicit_delegation_level(user_text)
            # Explicit delegation is deterministic.  It must remain observable
            # even when the optional vector projection is temporarily down.
            if explicit_level:
                record = records.get("explicit_escalation")
                if record is None:
                    raise RuntimeError("Path Map lacks explicit_escalation record")
                return RouteDecision(
                    path_id=record.path_id,
                    path_map_version=self.settings.path_map_version,
                    destination=record.destination,
                    evidence_profile=record.evidence_profile,
                    tool_group=record.tool_group,
                    delegation_policy=record.delegation_policy,
                    hard_override=explicit_level,
                    decision_status="selected",
                    reason="explicit_delegation_level",
                )
            await self.initialize()
            query = self.build_query(
                user_text,
                messages,
                context_chars=self.settings.query_context_chars,
            )
            embedding = await self.embeddings.embed_query_result(
                query,
                route_name=self.settings.embedding_route,
            )
            search_query = (
                Query(
                    "(@enabled:{true})=>[KNN $limit @vector $query_vector AS distance]"
                )
                .sort_by("distance")
                .return_fields("path_id", "distance")
                .dialect(2)
            )
            result = await self.redis.ft(self._index_name(embedding.descriptor)).search(
                search_query,
                query_params={
                    "limit": self.settings.candidate_limit,
                    "query_vector": self._vector_bytes(embedding.vector),
                },
            )
            matches: list[tuple[PathRecord, float]] = []
            for doc in result.docs:
                path_id = self._text(getattr(doc, "path_id", ""))
                record = records.get(path_id)
                if record is None or not record.enabled:
                    continue
                distance = float(getattr(doc, "distance", 1.0))
                matches.append((record, max(-1.0, min(1.0, 1.0 - distance))))

            return self._decision_from_matches(matches)
        except Exception as exc:  # noqa: BLE001 - shadow routing must fail open.
            logger.warning("Shadow routing unavailable error_type=%s", type(exc).__name__)
            return RouteDecision(
                path_map_version=self.settings.path_map_version,
                decision_status="unavailable",
                reason=f"router_unavailable:{type(exc).__name__}",
            )
