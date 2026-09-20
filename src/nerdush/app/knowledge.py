"""Explicit local knowledge wiring; loading configuration does not retrieve anything."""

from dataclasses import dataclass
from nerdush.contracts.knowledge import KnowledgeRuntimePolicy
from nerdush.knowledge.index import KnowledgeIndexer
from nerdush.knowledge.service import KnowledgeRetrievalService
from nerdush.knowledge.source import LocalKnowledgeSource
from nerdush.knowledge.store import RedisKnowledgeStore
from nerdush.knowledge.search import KnowledgeSearch
from nerdush.storage.redis import require_backend


@dataclass(frozen=True, slots=True)
class KnowledgeServices:
    store: RedisKnowledgeStore
    indexer: KnowledgeIndexer
    source: LocalKnowledgeSource


def prepare_knowledge(*, storage, policy: KnowledgeRuntimePolicy, embeddings=None, clock):
    storage = require_backend(storage)
    policy = KnowledgeRuntimePolicy.model_validate(policy)
    if policy.search.embedding is not None and embeddings is None:
        raise ValueError("hybrid_search_requires_explicit_embedding_provider")
    store = RedisKnowledgeStore(storage.child("knowledge"), search=KnowledgeSearch(storage.child("knowledge"), policy))
    return KnowledgeServices(store, KnowledgeIndexer(store, policy=policy, embeddings=embeddings, clock=clock),
                             LocalKnowledgeSource(store, policy=policy, embeddings=embeddings))


def connect_knowledge(catalog, *, acquisition, clock):
    """Register source handlers when building the catalog, then attach this single port."""
    service = KnowledgeRetrievalService(catalog, artifacts=acquisition.artifacts,
                                        guard=acquisition.tools.guard, clock=clock)
    acquisition.broker.retrieval = service
    return service


def operator_knowledge(config_path, *, environment, clock):
    """Use the same vector DB and embedding route as the running app."""
    from .configuration import read_configuration
    from .embeddings import load_embeddings
    from nerdush.storage.redis import RedisBackends

    inspected = read_configuration(config_path)
    config, policy = inspected.values, inspected.knowledge
    storage = RedisBackends.from_config(config['redis'])
    storage.vector.verify(search=True)
    embeddings = load_embeddings(config['llm'], environment=environment) if policy.search.embedding else None
    return prepare_knowledge(storage=storage.vector, policy=policy,
                             embeddings=embeddings, clock=clock)
