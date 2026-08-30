from __future__ import annotations

import json
import logging
import sys
import time
import uuid
from array import array
from typing import Any

from redis.asyncio import Redis
from redis.commands.search.field import NumericField, TagField, TextField, VectorField
from redis.commands.search.index_definition import IndexDefinition, IndexType
from redis.commands.search.query import Query
from redis.exceptions import ResponseError

from nerdush.config import ToolPrefetchSettings
from nerdush.models.embeddings import EmbeddingDescriptor, EmbeddingRegistry
from nerdush.tool_runtime import canonical_arguments

logger = logging.getLogger(__name__)

from nerdush.tool_prefetch import (
    PrefetchLookup,
    ToolExperienceNeighbor,
    analyze_prefetch_candidates,
    arguments_are_prefetch_safe,
)


class ToolExperienceMemory:
    """Semantic memory of which read-only tools agents actually requested.

    The memory stores observations, not decisions. Prefetch itself never becomes a
    positive training signal unless the agent independently requests the same tool.
    This avoids a self-reinforcing loop where speculative calls teach themselves.
    """

    def __init__(
        self,
        redis: Redis,
        embeddings: EmbeddingRegistry,
        settings: ToolPrefetchSettings,
    ) -> None:
        self.redis = redis
        self.embeddings = embeddings
        self.settings = settings
        self._ready_indexes: set[str] = set()

    def _descriptor(self) -> EmbeddingDescriptor:
        return self.embeddings.descriptor(route_name=self.settings.embedding_route)

    @staticmethod
    def _index_name(descriptor: EmbeddingDescriptor) -> str:
        return f"idx:nerdush:tool-experience:{descriptor.index_suffix}"

    @staticmethod
    def _prefix(descriptor: EmbeddingDescriptor) -> str:
        return f"nerdush:tool-experience:{descriptor.index_suffix}:"

    @staticmethod
    def _vector_bytes(vector: list[float]) -> bytes:
        values = array("f", vector)
        if sys.byteorder != "little":
            values.byteswap()
        return values.tobytes()

    @staticmethod
    def _text(value: object) -> str:
        return value.decode() if isinstance(value, bytes) else str(value)

    async def _ensure_index(self, descriptor: EmbeddingDescriptor) -> None:
        name = self._index_name(descriptor)
        if name in self._ready_indexes:
            return
        try:
            await self.redis.ft(name).info()
        except ResponseError:
            await self.redis.ft(name).create_index(
                [
                    TextField("query"),
                    TextField("agent_tools_json"),
                    TextField("prefetched_tools_json"),
                    TagField("embedding_identity"),
                    NumericField("created_at", sortable=True),
                    TagField("status"),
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
        else:
            # v0.7.3 indexes predate the status field. Add it in place so existing
            # tool experience can be kept without rebuilding or touching incident data.
            try:
                await self.redis.execute_command(
                    "FT.ALTER", name, "SCHEMA", "ADD", "status", "TAG"
                )
            except ResponseError as exc:
                message = str(exc).lower()
                if not any(token in message for token in ("duplicate", "already", "exists")):
                    raise

            # Preserve completed v0.7.3 observations. Empty legacy observations are
            # deliberately left non-complete because they may be abandoned requests.
            async for key in self.redis.scan_iter(match=f"{self._prefix(descriptor)}*"):
                status = await self.redis.hget(key, "status")
                if status:
                    continue
                agent_raw, prefetched_raw = await self.redis.hmget(
                    key, "agent_tools_json", "prefetched_tools_json"
                )
                agent_text = self._text(agent_raw) if agent_raw is not None else "[]"
                prefetched_text = (
                    self._text(prefetched_raw) if prefetched_raw is not None else "[]"
                )
                if agent_text.strip() != "[]" or prefetched_text.strip() != "[]":
                    await self.redis.hset(key, mapping={"status": "complete"})
        self._ready_indexes.add(name)

    async def begin(self, query_text: str) -> PrefetchLookup:
        """Search prior experience and create the current observation with one embedding.

        The canonical primary embedding is used both for KNN lookup and for the new
        persistent observation, avoiding a second embedding call at request completion.
        """

        if not self.settings.enabled or not query_text.strip():
            return PrefetchLookup(observation_id=None, suggestions=[])
        descriptor = self._descriptor()
        await self._ensure_index(descriptor)
        embedding = await self.embeddings.embed_document_result(
            query_text,
            route_name=self.settings.embedding_route,
        )
        search_query = (
            Query("(@status:{complete})=>[KNN $limit @vector $query_vector AS distance]")
            .sort_by("distance")
            .return_fields("agent_tools_json", "prefetched_tools_json", "distance")
            .dialect(2)
        )
        result = await self.redis.ft(self._index_name(descriptor)).search(
            search_query,
            query_params={
                "limit": self.settings.top_k,
                "query_vector": self._vector_bytes(embedding.vector),
            },
        )
        neighbors: list[ToolExperienceNeighbor] = []
        for doc in result.docs:
            distance = float(getattr(doc, "distance", 1.0))
            similarity = max(-1.0, min(1.0, 1.0 - distance))
            raw_agent = self._text(getattr(doc, "agent_tools_json", "[]"))
            raw_prefetched = self._text(getattr(doc, "prefetched_tools_json", "[]"))
            try:
                agent_tools = json.loads(raw_agent)
            except json.JSONDecodeError:
                agent_tools = []
            try:
                prefetched_tools = json.loads(raw_prefetched)
            except json.JSONDecodeError:
                prefetched_tools = []
            if not isinstance(agent_tools, list):
                agent_tools = []
            if not isinstance(prefetched_tools, list):
                prefetched_tools = []
            neighbors.append(
                ToolExperienceNeighbor(
                    similarity=similarity,
                    agent_tools=agent_tools,
                    prefetched_tools=prefetched_tools,
                )
            )

        observation_id = uuid.uuid4().hex
        key = f"{self._prefix(descriptor)}{observation_id}"
        created_at = int(time.time())
        await self.redis.hset(
            key,
            mapping={
                "observation_id": observation_id,
                "query": query_text,
                "agent_tools_json": "[]",
                "prefetched_tools_json": "[]",
                "created_at": created_at,
                "embedding_identity": embedding.descriptor.identity,
                "status": "pending",
                "vector": self._vector_bytes(embedding.vector),
            },
        )
        if self.settings.retention_seconds > 0:
            await self.redis.expire(key, self.settings.retention_seconds)

        ranking = analyze_prefetch_candidates(neighbors, self.settings)
        similarities = [item.similarity for item in neighbors]
        return PrefetchLookup(
            observation_id=observation_id,
            suggestions=ranking.suggestions,
            neighbor_count=len(neighbors),
            max_similarity=max(similarities, default=None),
            neighbor_similarities=similarities,
            eligible_count=ranking.eligible_count,
            candidate_tools=ranking.candidates,
        )

    def _experience_lists(
        self, snapshot: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        safe_tools = set(self.settings.safe_tools)
        agent_tools: list[dict[str, Any]] = []
        prefetched_tools: list[dict[str, Any]] = []
        seen_agent: set[str] = set()
        seen_prefetch: set[str] = set()

        for call in snapshot.get("calls", []):
            if not isinstance(call, dict):
                continue
            name = str(call.get("name", ""))
            arguments = call.get("arguments") or {}
            if name not in safe_tools or not isinstance(arguments, dict):
                continue
            if not arguments_are_prefetch_safe(arguments):
                continue
            compact = {
                "name": name,
                "arguments": arguments,
                "result_chars": int(call.get("result_chars", 0) or 0),
            }
            signature = f"{name}:{canonical_arguments(arguments)}"
            origin = str(call.get("origin", "agent"))
            if origin == "agent":
                if signature not in seen_agent:
                    seen_agent.add(signature)
                    agent_tools.append(compact)
            elif origin == "prefetch":
                if signature not in seen_prefetch:
                    seen_prefetch.add(signature)
                    prefetched_tools.append(compact)
        return agent_tools, prefetched_tools

    async def complete(
        self, observation_id: str | None, snapshot: dict[str, Any]
    ) -> None:
        if not observation_id:
            return
        prepared = self.prepare_completion(snapshot)
        await self.complete_prepared(observation_id, prepared)

    def prepare_completion(self, snapshot: dict[str, Any]) -> dict[str, object]:
        """Return the bounded, payload-free part safe to place in the outbox."""

        agent_tools, prefetched_tools = self._experience_lists(snapshot)
        return {
            "agent_tools": agent_tools,
            "prefetched_tools": prefetched_tools,
        }

    async def complete_prepared(
        self,
        observation_id: str,
        prepared: dict[str, object],
    ) -> None:
        descriptor = self._descriptor()
        agent_tools = prepared.get("agent_tools", [])
        prefetched_tools = prepared.get("prefetched_tools", [])
        if not isinstance(agent_tools, list) or not isinstance(prefetched_tools, list):
            raise TypeError("invalid prepared tool experience payload")
        key = f"{self._prefix(descriptor)}{observation_id}"
        await self.redis.hset(
            key,
            mapping={
                "agent_tools_json": json.dumps(
                    agent_tools, ensure_ascii=False, separators=(",", ":")
                ),
                "prefetched_tools_json": json.dumps(
                    prefetched_tools, ensure_ascii=False, separators=(",", ":")
                ),
                "status": "complete",
            },
        )
        logger.info(
            "TOOL_EXPERIENCE_STORED %s",
            json.dumps(
                {
                    "observation_id": observation_id,
                    "agent_tools": [item["name"] for item in agent_tools],
                    "prefetched_tools": [item["name"] for item in prefetched_tools],
                },
                ensure_ascii=False,
            ),
        )

    async def process_completion_job(self, payload: dict[str, object]) -> None:
        observation_id = str(payload.get("observation_id", "")).strip()
        if not observation_id:
            raise ValueError("tool experience job has no observation_id")
        await self.complete_prepared(observation_id, payload)

    async def discard(self, observation_id: str | None) -> None:
        if not observation_id:
            return
        descriptor = self._descriptor()
        await self.redis.delete(f"{self._prefix(descriptor)}{observation_id}")
