"""Redis immutable knowledge revisions and fenced current heads."""

import asyncio
from nerdush.storage.redis import atomic, require_backend
from nerdush.contracts.base import digest
from nerdush.contracts.knowledge import IndexedDocument


class KnowledgeConflict(ValueError):
    pass


class RedisKnowledgeStore:
    def __init__(self, backend, *, search):
        self.backend, self.search = require_backend(backend), search

    async def publish(self, indexed, *, expected_revision):
        indexed = IndexedDocument.model_validate(indexed)
        await asyncio.to_thread(self.search.ensure, indexed.embedding)
        return await asyncio.to_thread(self._publish, indexed, expected_revision)

    async def publication_state(self, document, *, expected_revision, policy_digest):
        return await asyncio.to_thread(self._publication_state, document, expected_revision, policy_digest)

    @atomic
    def _publication_state(self, document, expected_revision, policy_digest):
        key = (document.tenant_id, document.source_id, document.document_id)
        with self.backend.transaction() as db:
            head = db.get(('heads', *key[:2]), key[2])
            row = db.get(('revisions', *key), document.revision)
            if row:
                existing = self._verify(row)
                if existing.document != document or existing.index_policy_digest != policy_digest:
                    raise KnowledgeConflict('knowledge_revision_conflict')
                if head != document.revision:
                    raise KnowledgeConflict('knowledge_revision_superseded')
                return existing
            if head != expected_revision:
                raise KnowledgeConflict('knowledge_head_conflict')
            return None

    @atomic
    def _publish(self, indexed, expected_revision):
        doc = indexed.document
        key = (doc.tenant_id, doc.source_id, doc.document_id)
        with self.backend.transaction() as db:
            head = db.get(('heads', *key[:2]), key[2])
            prior = db.get(('revisions', *key), doc.revision)
            if prior:
                if prior[1] != indexed.fingerprint():
                    raise KnowledgeConflict('knowledge_revision_conflict')
                if head != doc.revision:
                    raise KnowledgeConflict('knowledge_revision_superseded')
                return indexed
            if head != expected_revision:
                raise KnowledgeConflict('knowledge_head_conflict')
            if head:
                previous = self._verify(db.get(('revisions', *key), head)).document
                if doc.updated_at < previous.updated_at or doc.checked_at < previous.checked_at:
                    raise KnowledgeConflict('knowledge_revision_time_regressed')
            db.insert(('revisions', *key), doc.revision, [indexed.canonical_json(), indexed.fingerprint()])
            self.search.publish(db, indexed)
            db.put(('heads', *key[:2]), key[2], doc.revision)
        return indexed

    async def snapshot(self, grant, source_id):
        return await asyncio.to_thread(self._snapshot, grant, source_id)

    @atomic
    def _snapshot(self, grant, source_id):
        values = []
        with self.backend.transaction() as db:
            for identifier, revision in sorted(db.items(('heads', grant.scope.tenant_id, source_id))):
                value = self._verify(db.get(('revisions', grant.scope.tenant_id, source_id, identifier), revision))
                doc = value.document
                if (doc.tenant_id, doc.source_id, doc.document_id, doc.revision) != (
                        grant.scope.tenant_id, source_id, identifier, revision):
                    raise KnowledgeConflict('knowledge_metadata_integrity_failed')
                if doc.status == 'active' and doc.access.allows(grant):
                    values.append(value)
        return tuple(values), digest([v.fingerprint() for v in values])

    @staticmethod
    def _verify(row):
        if row is None:
            raise KnowledgeConflict('knowledge_revision_missing')
        value = IndexedDocument.model_validate_json(row[0])
        if value.fingerprint() != row[1]:
            raise KnowledgeConflict('knowledge_index_integrity_failed')
        return value

    async def read_revision(self, grant, source_id, document_id, revision):
        return await asyncio.to_thread(self._read_revision, grant, source_id, document_id, revision)

    @atomic
    def _read_revision(self, grant, source_id, document_id, revision):
        key = (grant.scope.tenant_id, source_id, document_id)
        with self.backend.transaction() as db:
            current = db.get(('heads', *key[:2]), key[2])
            head_row = db.get(('revisions', *key), current) if current is not None else None
            row = db.get(('revisions', *key), revision)
            if not head_row or not row:
                raise KeyError('knowledge_revision_unavailable')
            head, value = self._verify(head_row), self._verify(row)
            if head.document.status != 'active' or not all(v.document.access.allows(grant) for v in (head, value)):
                raise KeyError('knowledge_revision_unavailable')
            return value
