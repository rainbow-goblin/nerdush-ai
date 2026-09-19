"""Explicit local knowledge wiring; loading configuration does not retrieve anything."""

from dataclasses import dataclass
from pathlib import Path

from nerdush.contracts.base import canonical_json, strict_json
from nerdush.contracts.knowledge import KnowledgeRuntimePolicy
from nerdush.knowledge.index import KnowledgeIndexer
from nerdush.knowledge.service import KnowledgeRetrievalService
from nerdush.knowledge.source import LocalKnowledgeSource
from nerdush.knowledge.store import SqliteKnowledgeStore


@dataclass(frozen=True, slots=True)
class KnowledgeServices:
    store: SqliteKnowledgeStore
    indexer: KnowledgeIndexer
    source: LocalKnowledgeSource


def knowledge_policy(path: Path) -> KnowledgeRuntimePolicy:
    return KnowledgeRuntimePolicy.model_validate_json(canonical_json(strict_json(path.read_text(encoding="utf-8"))), strict=True)


def prepare_knowledge(*, directory: Path, policy: KnowledgeRuntimePolicy, embeddings=None, clock):
    policy = KnowledgeRuntimePolicy.model_validate(policy)
    if not directory.is_absolute():
        raise ValueError("knowledge storage requires an explicit absolute directory")
    if policy.search.embedding is not None and embeddings is None:
        raise ValueError("hybrid_search_requires_explicit_embedding_provider")
    store = SqliteKnowledgeStore(directory / "knowledge.sqlite3", busy_timeout_ms=policy.sqlite_busy_timeout_ms)
    return KnowledgeServices(store, KnowledgeIndexer(store, policy=policy, embeddings=embeddings, clock=clock),
                             LocalKnowledgeSource(store, policy=policy, embeddings=embeddings))


def connect_knowledge(catalog, *, acquisition, clock):
    """Register source handlers when building the catalog, then attach this single port."""
    service = KnowledgeRetrievalService(catalog, artifacts=acquisition.artifacts,
                                        guard=acquisition.tools.guard, clock=clock)
    acquisition.broker.retrieval = service
    return service
