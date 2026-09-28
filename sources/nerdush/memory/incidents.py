from __future__ import annotations

import json
import sys
import time
import uuid
from array import array
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.commands.search.field import NumericField, TagField, TextField, VectorField
from redis.commands.search.index_definition import IndexDefinition, IndexType
from redis.commands.search.query import Query
from redis.exceptions import ResponseError

from nerdush.models.embeddings import EmbeddingDescriptor, EmbeddingRegistry


@dataclass(slots=True)
class IncidentSearchResult:
    incident_id: str
    score: float
    host: str
    service: str
    problem: str
    resolution: str
    confirmed_at: int

    # Produce as dict for conversation persistence.
    def as_dict(self) -> dict[str, object]:
        return {
            "incident_id": self.incident_id,
            "similarity_distance": self.score,
            "host": self.host,
            "service": self.service,
            "problem": self.problem,
            "resolution": self.resolution,
            "confirmed_at": self.confirmed_at,
        }


class IncidentMemory:
    """Authoritative confirmed incidents plus versioned semantic retrieval."""

    # Initialize IncidentMemory from the supplied settings and collaborators.
    def __init__(self, metadata_redis: Redis, vector_redis: Redis, embeddings: EmbeddingRegistry) -> None:
        self.metadata_redis = metadata_redis
        self.redis = vector_redis
        self.embeddings = embeddings
        self._ready_indexes: set[str] = set()

    # Produce index name for conversation persistence.
    @staticmethod
    def _index_name(descriptor: EmbeddingDescriptor) -> str:
        return f"idx:nerdush:incidents:{descriptor.index_suffix}"

    # Produce prefix for conversation persistence.
    @staticmethod
    def _prefix(descriptor: EmbeddingDescriptor) -> str:
        return f"nerdush:incident:{descriptor.index_suffix}:"

    # Produce vector bytes for conversation persistence.
    @staticmethod
    def _vector_bytes(vector: list[float]) -> bytes:
        values = array("f", vector)
        if sys.byteorder != "little":
            values.byteswap()
        return values.tobytes()

    # Ensure index.
    async def _ensure_index(self, descriptor: EmbeddingDescriptor) -> None:
        name = self._index_name(descriptor)
        if name in self._ready_indexes:
            return
        try:
            await self.redis.ft(name).info()
        except ResponseError:
            await self.redis.ft(name).create_index(
                [
                    TextField("problem"),
                    TextField("resolution"),
                    TagField("host"),
                    TagField("service"),
                    TagField("embedding_identity"),
                    NumericField("confirmed_at", sortable=True),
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
                    prefix=[self._prefix(descriptor)],
                    index_type=IndexType.HASH,
                ),
            )
        self._ready_indexes.add(name)

    # Produce remember confirmed for conversation persistence.
    async def remember_confirmed(
        self,
        *,
        problem: str,
        resolution: str,
        host: str = "",
        service: str = "",
        confirmation_text: str = "",
    ) -> str:
        descriptor = self.embeddings.descriptor()
        await self._ensure_index(descriptor)
        semantic_text = "\n".join(filter(None, [host, service, problem, resolution]))
        vector = await self.embeddings.embed_document(semantic_text)
        incident_id = uuid.uuid4().hex
        document = {
            "incident_id": incident_id,
            "host": host,
            "service": service,
            "problem": problem,
            "resolution": resolution,
            "confirmation_text": confirmation_text,
            "confirmed_at": int(time.time()),
            "embedding_identity": descriptor.identity,
            "vector": self._vector_bytes(vector),
        }
        canonical_record = {
            "incident_id": incident_id,
            "status": "confirmed",
            "host": host,
            "service": service,
            "problem": problem,
            "resolution": resolution,
            "embedding": {
                "profile": descriptor.profile_name,
                "identity": descriptor.identity,
                "space_id": descriptor.embedding_space_id,
            },
            "timeline": [
                {
                    "timestamp": document["confirmed_at"],
                    "actor": "human",
                    "event": "resolution_confirmed",
                    "text": confirmation_text,
                }
            ],
        }
        await self.metadata_redis.set(
            f"nerdush:incident:{incident_id}",
            json.dumps(canonical_record, ensure_ascii=False),
        )
        await self.redis.hset(f"{self._prefix(descriptor)}{incident_id}", mapping=document)
        return incident_id

    async def reindex_confirmed_from_canonical(self) -> dict[str, int | str]:
        """Rebuild the current provider-specific vector index from canonical DB3 records.

        Canonical incident JSON is provider-independent. This method is intended for
        embedding-provider migrations: it never changes the incident id, resolution,
        status, or human confirmation timeline; it only materializes vectors in the
        index selected by the current embedding configuration.
        """

        descriptor = self.embeddings.descriptor()
        await self._ensure_index(descriptor)
        scanned = 0
        reindexed = 0
        skipped = 0
        failed = 0

        async for key in self.metadata_redis.scan_iter(match="nerdush:incident:*"):
            scanned += 1
            raw = await self.metadata_redis.get(key)
            if not raw:
                skipped += 1
                continue
            try:
                record = json.loads(raw)
                if record.get("status") != "confirmed":
                    skipped += 1
                    continue
                incident_id = str(record["incident_id"])
                host = str(record.get("host", "") or "")
                service = str(record.get("service", "") or "")
                problem = str(record.get("problem", "") or "")
                resolution = str(record.get("resolution", "") or "")
                timeline = record.get("timeline") or []
                confirmed_at = 0
                confirmation_text = ""
                for event in reversed(timeline):
                    if event.get("event") == "resolution_confirmed":
                        confirmed_at = int(event.get("timestamp", 0) or 0)
                        confirmation_text = str(event.get("text", "") or "")
                        break
                if not confirmed_at:
                    confirmed_at = int(time.time())

                semantic_text = "\n".join(
                    filter(None, [host, service, problem, resolution])
                )
                vector = await self.embeddings.embed_document(semantic_text)
                await self.redis.hset(
                    f"{self._prefix(descriptor)}{incident_id}",
                    mapping={
                        "incident_id": incident_id,
                        "host": host,
                        "service": service,
                        "problem": problem,
                        "resolution": resolution,
                        "confirmation_text": confirmation_text,
                        "confirmed_at": confirmed_at,
                        "embedding_identity": descriptor.identity,
                        "vector": self._vector_bytes(vector),
                    },
                )
                reindexed += 1
            except Exception:
                failed += 1

        return {
            "scanned": scanned,
            "reindexed": reindexed,
            "skipped": skipped,
            "failed": failed,
            "index": self._index_name(descriptor),
            "embedding_identity": descriptor.identity,
        }

    # Search for the requested value.
    async def search(
        self,
        query_text: str,
        *,
        host: str = "",
        service: str = "",
        limit: int = 5,
    ) -> list[IncidentSearchResult]:
        descriptor = self.embeddings.descriptor()
        await self._ensure_index(descriptor)
        vector = await self.embeddings.embed_query(query_text)
        filters: list[str] = []
        if host:
            filters.append(f"@host:{{{self._escape_tag(host)}}}")
        if service:
            filters.append(f"@service:{{{self._escape_tag(service)}}}")
        selector = " ".join(filters) if filters else "*"
        search_query = (
            Query(f"({selector})=>[KNN $limit @vector $query_vector AS distance]")
            .sort_by("distance")
            .return_fields("incident_id", "host", "service", "problem", "resolution", "confirmed_at", "distance")
            .dialect(2)
        )
        result = await self.redis.ft(self._index_name(descriptor)).search(
            search_query,
            query_params={
                "limit": limit,
                "query_vector": self._vector_bytes(vector),
            },
        )
        return [
            IncidentSearchResult(
                incident_id=self._text(doc.incident_id),
                score=float(doc.distance),
                host=self._text(getattr(doc, "host", "")),
                service=self._text(getattr(doc, "service", "")),
                problem=self._text(doc.problem),
                resolution=self._text(doc.resolution),
                confirmed_at=int(doc.confirmed_at),
            )
            for doc in result.docs
        ]

    # Produce text for conversation persistence.
    @staticmethod
    def _text(value: object) -> str:
        return value.decode() if isinstance(value, bytes) else str(value)

    # Produce escape tag for conversation persistence.
    @staticmethod
    def _escape_tag(value: str) -> str:
        special = set(r" ,.<>{}[]\"':;!@#$%^&*()-+=~")
        return "".join(f"\\{char}" if char in special else char for char in value)
