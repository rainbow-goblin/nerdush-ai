"""A registered local RAG source, with ACL before ranking and current-head fencing."""

import asyncio

from nerdush.contracts.engine_checks import EngineViolation
from nerdush.contracts.identity import Problem
from nerdush.contracts.knowledge import KnowledgePassage, KnowledgeSearchRequest, KnowledgeSearchResult
from .index import embed


def fresh(document, now, max_age):
    return (document.checked_at <= now
            and (now - document.checked_at).total_seconds() <= max_age
            and (document.expires_at is None or now < document.expires_at))


class LocalKnowledgeSource:
    def __init__(self, store, *, policy, embeddings=None):
        self.store, self.policy, self.embeddings = store, policy, embeddings
        if policy.search.embedding is not None and embeddings is None:
            raise ValueError("hybrid_search_requires_explicit_embedding_provider")

    async def __call__(self, request: KnowledgeSearchRequest) -> KnowledgeSearchResult:
        request = KnowledgeSearchRequest.model_validate(request)
        indexes, snapshot = await self.store.snapshot(request.grant, request.source_id)
        if any(v.document.authority not in {request.authority, "unverified"} or
               request.authority == "style_only" and v.document.authority != "style_only" for v in indexes):
            raise EngineViolation("knowledge_document_authority_mismatch")
        vector = None
        if self.policy.search.embedding is not None and indexes:
            if any(v.embedding != self.policy.search.embedding for v in indexes):
                raise EngineViolation("knowledge_embedding_profile_mismatch")
            vector = (await embed(self.embeddings, self.policy.search.embedding, (request.query.query,)))[0]
        ranked = await asyncio.to_thread(self.store.search.rank, indexes, request.query.query, self.policy.search, vector)
        passages, stale = [], False
        for score, indexed, chunk in ranked:
            doc = indexed.document
            if not fresh(doc, request.as_of, request.max_age_seconds):
                stale = True
                continue
            passages.append(KnowledgePassage(source_id=doc.source_id, document_id=doc.document_id,
                revision=doc.revision, document_digest=doc.fingerprint(), title=doc.title, uri=doc.uri,
                language=doc.language, authority=doc.authority, ordinal=chunk.ordinal,
                start=chunk.start, end=chunk.end, text=chunk.text, updated_at=doc.updated_at,
                checked_at=doc.checked_at, retrieved_at=request.as_of, query_digest=request.query.fingerprint(),
                index_digest=snapshot, search_policy_digest=self.policy.search.fingerprint(), score=score))
        problems = (Problem(code="knowledge_stale", message="Matching knowledge is past its declared validity."),) if stale else ()
        return KnowledgeSearchResult(request_digest=request.fingerprint(), index_digest=snapshot,
            status="partial" if stale and passages else "failed" if stale else "completed",
            passages=tuple(passages), problems=problems)

    async def revalidate(self, request, result, now):
        indexes, snapshot = await self.store.snapshot(request.grant, request.source_id)
        if snapshot != result.index_digest:
            raise EngineViolation("knowledge_index_changed")
        by_id = {v.document.document_id: v for v in indexes}
        for passage in result.passages:
            indexed = by_id.get(passage.document_id)
            if indexed is None or passage.ordinal >= len(indexed.chunks):
                raise EngineViolation("knowledge_provenance_changed")
            doc, chunk = indexed.document, indexed.chunks[passage.ordinal]
            if (passage.document_digest != doc.fingerprint() or
                    (passage.source_id, passage.revision, passage.title, passage.uri, passage.language,
                     passage.authority, passage.start, passage.end, passage.text, passage.updated_at, passage.checked_at) !=
                    (doc.source_id, doc.revision, doc.title, doc.uri, doc.language, doc.authority,
                     chunk.start, chunk.end, chunk.text, doc.updated_at, doc.checked_at)):
                raise EngineViolation("knowledge_provenance_changed")
            if not fresh(doc, now, request.max_age_seconds):
                raise EngineViolation("knowledge_became_stale")
