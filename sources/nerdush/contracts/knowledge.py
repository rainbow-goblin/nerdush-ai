"""Versioned RAG values. Retrieved text never grants authority or live coverage."""

from __future__ import annotations

from typing import Literal, Protocol, Self
from pydantic import Field, model_validator

from .base import (Digest, FrozenValue, Identifier, NonNegative, Positive, Probability,
                   Text, Timestamp, unique)
from .identity import Problem
from .planning import PlanningAuthority

KnowledgeAuthority = Literal["documentation", "historical_record", "unverified", "style_only"]


class DocumentAccess(FrozenValue):
    """All restrictions intersect; an empty actor list is allowed only explicitly."""
    audience: Literal["collection", "actors"]
    actor_ids: tuple[Identifier, ...] = ()
    permission_ids: tuple[Identifier, ...] = ()
    thread_ids: tuple[Identifier, ...] = ()
    session_ids: tuple[Identifier, ...] = ()
    target_ids: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def explicit_audience(self) -> Self:
        if (self.audience == "actors") != bool(self.actor_ids):
            raise ValueError("actor-restricted documents need explicit actors")
        for name in ("actor_ids", "permission_ids", "thread_ids", "session_ids", "target_ids"):
            unique(getattr(self, name), "document " + name)
        return self

    def allows(self, grant: PlanningAuthority) -> bool:
        return ((self.audience == "collection" or grant.actor_id in self.actor_ids)
                and set(self.permission_ids) <= set(grant.permission_ids)
                and (not self.thread_ids or grant.scope.thread_id in self.thread_ids)
                and (not self.session_ids or grant.scope.session_id in self.session_ids)
                and set(self.target_ids) <= {t.target_id for t in grant.targets})


class KnowledgeDocument(FrozenValue):
    schema_id: Literal["nerdush.knowledge-document/v1"] = "nerdush.knowledge-document/v1"
    tenant_id: Identifier
    source_id: Identifier
    document_id: Identifier
    revision: Identifier
    title: Text
    uri: Text
    language: Identifier
    text: Text
    authority: KnowledgeAuthority
    trust: Literal["untrusted_data"] = "untrusted_data"
    access: DocumentAccess
    updated_at: Timestamp
    checked_at: Timestamp
    expires_at: Timestamp | None = None
    status: Literal["active", "withdrawn"] = "active"

    @model_validator(mode="after")
    def chronology(self) -> Self:
        if self.checked_at < self.updated_at or (self.expires_at is not None and self.expires_at <= self.checked_at):
            raise ValueError("invalid document validity interval")
        return self


class EmbeddingProfile(FrozenValue):
    profile_id: Identifier
    revision: Identifier
    dimensions: Positive


class SearchPolicy(FrozenValue):
    mode: Literal["lexical", "hybrid"]
    bm25_k1: float = Field(gt=0)
    bm25_b: Probability
    semantic_weight: Probability
    minimum_score: Probability
    embedding: EmbeddingProfile | None = None

    @model_validator(mode="after")
    def explicit_embeddings(self) -> Self:
        if self.mode == "lexical" and (self.embedding is not None or self.semantic_weight != 0):
            raise ValueError("lexical search must not configure embeddings")
        if self.mode == "hybrid" and (self.embedding is None or not 0 < self.semantic_weight < 1):
            raise ValueError("hybrid search needs an explicit profile and both ranking weights")
        return self


class KnowledgeRuntimePolicy(FrozenValue):
    schema_id: Literal["nerdush.knowledge-runtime-policy/v1"] = "nerdush.knowledge-runtime-policy/v1"
    revision: Identifier
    chunk_chars: Positive
    chunk_overlap_chars: NonNegative
    embedding_batch_size: Positive
    search: SearchPolicy
    hnsw_m: Positive = 16
    hnsw_ef_construction: Positive = 200
    hnsw_ef_runtime: Positive = 50
    search_page_size: Positive = 256
    semantic_candidates: Positive = 20

    @model_validator(mode="after")
    def progressing_chunks(self) -> Self:
        if self.chunk_overlap_chars >= self.chunk_chars:
            raise ValueError("chunk overlap must be smaller than the chunk")
        return self


class KnowledgeQuery(FrozenValue):
    schema_id: Literal["nerdush.knowledge-query/v1"] = "nerdush.knowledge-query/v1"
    query: Text = Field(json_schema_extra={"x-nerdush-bind": {"source": "objective"}})


class TermCount(FrozenValue):
    term: Text
    count: Positive


class IndexedChunk(FrozenValue):
    ordinal: NonNegative
    start: NonNegative
    end: Positive
    text: str = Field(min_length=1)
    terms: tuple[TermCount, ...]
    vector: tuple[float, ...] = ()

    @model_validator(mode="after")
    def content_extent(self) -> Self:
        if self.end - self.start != len(self.text):
            raise ValueError("chunk extent does not match its exact text")
        unique(tuple(t.term for t in self.terms), "indexed terms")
        return self


class IndexedDocument(FrozenValue):
    schema_id: Literal["nerdush.indexed-document/v1"] = "nerdush.indexed-document/v1"
    document: KnowledgeDocument
    index_policy_digest: Digest
    embedding: EmbeddingProfile | None
    chunks: tuple[IndexedChunk, ...]

    @model_validator(mode="after")
    def complete_index(self) -> Self:
        end = 0
        if not self.chunks:
            raise ValueError("document requires a complete index")
        for ordinal, chunk in enumerate(self.chunks):
            if (chunk.ordinal != ordinal or chunk.start > end or chunk.end <= end
                    or (ordinal == 0 and chunk.start != 0)
                    or self.document.text[chunk.start:chunk.end] != chunk.text):
                raise ValueError("index must cover the complete document in order")
            if self.embedding is None and chunk.vector or self.embedding is not None and len(chunk.vector) != self.embedding.dimensions:
                raise ValueError("index embedding dimensions differ from the explicit profile")
            end = chunk.end
        if end != len(self.document.text):
            raise ValueError("document index is incomplete")
        return self


class KnowledgeSearchRequest(FrozenValue):
    """Trusted handler ABI; neither query text nor the source supplies actor grants."""
    schema_id: Literal["nerdush.knowledge-search-request/v1"] = "nerdush.knowledge-search-request/v1"
    retrieval_digest: Digest
    source_id: Identifier
    authority: Literal["documentation", "historical_record", "style_only"]
    grant: PlanningAuthority
    query: KnowledgeQuery
    as_of: Timestamp
    deadline_at: Timestamp
    max_age_seconds: Positive

    @model_validator(mode="after")
    def current_access(self) -> Self:
        if not self.grant.valid_from <= self.as_of < min(self.grant.expires_at, self.deadline_at):
            raise ValueError("search requires current access and an unexpired deadline")
        return self


class KnowledgePassage(FrozenValue):
    schema_id: Literal["nerdush.knowledge-passage/v1"] = "nerdush.knowledge-passage/v1"
    source_id: Identifier
    document_id: Identifier
    revision: Identifier
    document_digest: Digest
    title: Text
    uri: Text
    language: Identifier
    authority: KnowledgeAuthority
    trust: Literal["untrusted_data"] = "untrusted_data"
    ordinal: NonNegative
    start: NonNegative
    end: Positive
    text: str = Field(min_length=1)
    updated_at: Timestamp
    checked_at: Timestamp
    retrieved_at: Timestamp
    query_digest: Digest
    index_digest: Digest
    search_policy_digest: Digest
    score: Probability

    @model_validator(mode="after")
    def exact_provenance(self) -> Self:
        if self.end - self.start != len(self.text) or not self.updated_at <= self.checked_at <= self.retrieved_at:
            raise ValueError("invalid passage extent or chronology")
        return self


class KnowledgeSearchResult(FrozenValue):
    schema_id: Literal["nerdush.knowledge-search-result/v1"] = "nerdush.knowledge-search-result/v1"
    request_digest: Digest
    index_digest: Digest
    status: Literal["completed", "partial", "failed"]
    passages: tuple[KnowledgePassage, ...] = ()
    problems: tuple[Problem, ...] = ()

    @model_validator(mode="after")
    def explicit_outcome(self) -> Self:
        unique(tuple((p.source_id, p.document_id, p.revision, p.ordinal) for p in self.passages), "retrieval passages")
        if any(p.index_digest != self.index_digest for p in self.passages):
            raise ValueError("passages belong to another index snapshot")
        if (self.status == "completed") == bool(self.problems):
            raise ValueError("retrieval gaps must be explicit")
        if self.status == "failed" and self.passages or self.status == "partial" and not self.passages:
            raise ValueError("retrieval status must match its usable passages")
        return self


class EmbeddingPort(Protocol):
    """Injected implementation; no guessed model, download or fake vector fallback."""
    async def embed(self, profile: EmbeddingProfile, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]: ...


class KnowledgeSourcePort(Protocol):
    async def __call__(self, request: KnowledgeSearchRequest) -> KnowledgeSearchResult: ...
    async def revalidate(self, request: KnowledgeSearchRequest, result: KnowledgeSearchResult, now: Timestamp) -> None: ...
