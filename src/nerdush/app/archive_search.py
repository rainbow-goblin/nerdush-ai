"""Index canonical conversation archives in the existing Redis Stack."""

import asyncio
from nerdush.contracts.identity import ArtifactRef
from nerdush.contracts.knowledge import DocumentAccess, KnowledgeDocument
from nerdush.knowledge.index import embed
from nerdush.storage.redis import atomic
from .knowledge import prepare_knowledge


class ArchiveSearch:
    def __init__(self, storage, *, policy, embeddings, clock):
        self.services = prepare_knowledge(storage=storage.child('archives'), policy=policy,
                                          embeddings=embeddings, clock=clock)
        self.backend = self.services.store.backend
        self.policy, self.embeddings = policy, embeddings

    @staticmethod
    def source(scope):
        return 'conversation:' + scope.fingerprint()

    @atomic
    def _reference(self, scope, identifier, value=None):
        with self.backend.transaction() as db:
            collection = ('references', scope.canonical_json())
            if value is not None:
                prior = db.get(collection, identifier)
                if prior is not None and prior != value:
                    raise ValueError('memory_search_reference_conflict')
                db.put(collection, identifier, value, absent=True)
            return db.get(collection, identifier)

    async def publish(self, reference, archive):
        scope = archive.scope
        # Exact transcript remains canonical; these chunks are derived retrieval
        # material. They do not overwrite a passport, transcript or frozen prefix.
        text = '\n\n'.join('USER: ' + t.user_text + '\nASSISTANT: ' + t.assistant_text for t in archive.turns)
        document = KnowledgeDocument(tenant_id=scope.tenant_id, source_id=self.source(scope),
            document_id=reference.artifact_id, revision=reference.content_digest,
            title=archive.kind + ' ' + archive.segment_id, uri='nerdush-memory://' + reference.content_digest,
            language='und', text=text, authority='historical_record',
            access=DocumentAccess(audience='collection', thread_ids=(scope.thread_id,), session_ids=(scope.session_id,)),
            updated_at=archive.closed_at, checked_at=archive.closed_at)
        await self.services.indexer.publish(document, expected_revision=None)
        await asyncio.to_thread(self._reference, scope, document.document_id, reference.canonical_json())

    async def retrieve(self, scope, query, grant, count):
        if grant.scope != scope:
            raise ValueError('memory_search_scope_mismatch')
        if not count or 'knowledge.read' not in grant.permission_ids:
            return ()
        indexes, _ = await self.services.store.snapshot(grant, self.source(scope))
        if not indexes:
            return ()
        profile = self.policy.search.embedding
        vector = (await embed(self.embeddings, profile, (query,)))[0] if profile is not None else None
        ranked = await asyncio.to_thread(self.services.store.search.rank, indexes, query, self.policy.search, vector)
        references, seen = [], set()
        for _, indexed, _ in ranked:
            identifier = indexed.document.document_id
            if identifier in seen:
                continue
            seen.add(identifier)
            raw = await asyncio.to_thread(self._reference, scope, identifier)
            if raw is not None:
                reference = ArtifactRef.model_validate_json(raw)
                if reference.scope != scope:
                    raise ValueError('memory_search_reference_scope_mismatch')
                references.append(reference)
                if len(references) == count:
                    break
        return tuple(references)
