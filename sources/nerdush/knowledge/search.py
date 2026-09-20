"""RediSearch candidate retrieval with the declared ACL-scoped ranking policy."""

from nerdush.contracts.base import digest
from nerdush.storage.search import SearchIndex
from .index import tokens, rank


class KnowledgeSearch:
    def __init__(self, backend, policy):
        self.index = SearchIndex(backend, hnsw_m=policy.hnsw_m, ef_construction=policy.hnsw_ef_construction,
            ef_runtime=policy.hnsw_ef_runtime, page_size=policy.search_page_size, candidate_k=policy.semantic_candidates)

    def ensure(self, profile):
        self.index.ensure(profile)

    def publish(self, tx, indexed):
        for chunk in indexed.chunks:
            self.index.publish(tx, profile=indexed.embedding, document=indexed.document.fingerprint(),
                ordinal=chunk.ordinal, terms=tuple(t.term for t in chunk.terms), vector=chunk.vector)

    def rank(self, indexes, query, policy, vector):
        found = self.index.candidates(profile=policy.embedding,
            documents=tuple(i.document.fingerprint() for i in indexes), terms=tokens(query), vector=vector)
        # Preserve explicit BM25 coefficients and compute statistics only from the
        # caller's authorized corpus. RediSearch selects lexical/HNSW candidates.
        return tuple((score, indexed, chunk) for score, indexed, chunk in rank(indexes, query, policy, vector)
            if self.index.prefix(indexed.embedding) + digest([indexed.document.fingerprint(), chunk.ordinal]) in found)
