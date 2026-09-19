"""Complete Unicode term indexes and explicitly supplied embedding vectors."""

from collections import Counter
import math
import re
import unicodedata

from nerdush.contracts.knowledge import IndexedChunk, IndexedDocument, KnowledgeDocument, TermCount


def tokens(text):
    # This is retrieval tokenization, not a second intent/UD router.
    return tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold(), re.UNICODE))


def normalized(vector, dimensions):
    if not isinstance(vector, tuple) or len(vector) != dimensions or any(
            type(v) not in (int, float) or not math.isfinite(v) for v in vector):
        raise ValueError("embedding_shape_invalid")
    norm = math.hypot(*vector)
    if not norm or not math.isfinite(norm):
        raise ValueError("embedding_norm_invalid")
    return tuple(v / norm for v in vector)


async def embed(provider, profile, texts):
    if provider is None:
        raise ValueError("embedding_provider_not_configured")
    values = await provider.embed(profile, texts)
    if not isinstance(values, tuple) or len(values) != len(texts):
        raise ValueError("embedding_batch_incomplete")
    return tuple(normalized(v, profile.dimensions) for v in values)


class KnowledgeIndexer:
    def __init__(self, store, *, policy, embeddings=None, clock):
        self.store, self.policy, self.embeddings, self.clock = store, policy, embeddings, clock
        if policy.search.embedding is not None and embeddings is None:
            raise ValueError("hybrid_index_requires_explicit_embedding_provider")

    async def publish(self, document: KnowledgeDocument, *, expected_revision: str | None):
        document = KnowledgeDocument.model_validate(document)
        if document.checked_at > self.clock():
            raise ValueError("knowledge_document_from_future")
        previous = await self.store.publication_state(document, expected_revision=expected_revision,
                                                      policy_digest=self.policy.fingerprint())
        if previous is not None:
            return previous
        chunks, start = [], 0
        while start < len(document.text):
            end = min(len(document.text), start + self.policy.chunk_chars)
            text = document.text[start:end]
            counts = Counter(tokens(document.title + "\n" + text))
            chunks.append(IndexedChunk(ordinal=len(chunks), start=start, end=end, text=text,
                terms=tuple(TermCount(term=t, count=n) for t, n in sorted(counts.items()))))
            if end == len(document.text):
                break
            start = end - self.policy.chunk_overlap_chars
        profile = self.policy.search.embedding
        if profile is not None:
            for start in range(0, len(chunks), self.policy.embedding_batch_size):
                batch = chunks[start:start + self.policy.embedding_batch_size]
                vectors = await embed(self.embeddings, profile, tuple(document.title + "\n" + c.text for c in batch))
                chunks[start:start + len(batch)] = [c.model_copy(update={"vector": v}) for c, v in zip(batch, vectors)]
        indexed = IndexedDocument(document=document, index_policy_digest=self.policy.fingerprint(),
                                  embedding=profile, chunks=tuple(chunks))
        return await self.store.publish(indexed, expected_revision=expected_revision)


def rank(indexes, query, policy, query_vector):
    """BM25 + cosine over the complete ACL-filtered corpus. No top-k or text cap."""
    chunks = [(index, chunk) for index in indexes for chunk in index.chunks]
    if not chunks:
        return ()
    query_terms = tuple(sorted(set(tokens(query))))
    counts = [dict((t.term, t.count) for t in c.terms) for _, c in chunks]
    lengths = [sum(c.values()) for c in counts]
    average = sum(lengths) / len(lengths) or 1
    frequency = {t: sum(t in c for c in counts) for t in query_terms}
    ranked = []
    for (index, chunk), terms, length in zip(chunks, counts, lengths):
        if not chunk.text.strip():
            continue  # Formatting-only spans remain retained in the full document.
        bm25 = 0.0
        for term in query_terms:
            n = terms.get(term, 0)
            if n:
                idf = math.log1p((len(chunks) - frequency[term] + .5) / (frequency[term] + .5))
                bm25 += idf * n * (policy.bm25_k1 + 1) / (
                    n + policy.bm25_k1 * (1 - policy.bm25_b + policy.bm25_b * length / average))
        lexical = bm25 / (1 + bm25)
        if query_vector is None:
            score = lexical
        else:
            if index.embedding != policy.embedding:
                raise ValueError("knowledge_embedding_profile_mismatch")
            vector = normalized(chunk.vector, policy.embedding.dimensions)
            cosine = max(0.0, min(1.0, math.fsum(a * b for a, b in zip(vector, query_vector))))
            score = (1 - policy.semantic_weight) * lexical + policy.semantic_weight * cosine
        if score > 0 and score >= policy.minimum_score:
            ranked.append((score, index, chunk))
    return tuple(sorted(ranked, key=lambda v: (-v[0], v[1].document.document_id, v[1].document.revision, v[2].ordinal)))
