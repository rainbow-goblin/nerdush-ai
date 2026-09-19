"""Local durable revisions and indexes. Publishing is an explicit operator action."""

import asyncio
from contextlib import contextmanager
from pathlib import Path
import sqlite3

from nerdush.contracts.base import digest
from nerdush.contracts.knowledge import IndexedDocument, KnowledgeDocument


class KnowledgeConflict(ValueError):
    pass


class SqliteKnowledgeStore:
    def __init__(self, path: Path, *, busy_timeout_ms: int):
        if not path.is_absolute() or busy_timeout_ms <= 0:
            raise ValueError("knowledge storage requires an absolute path and explicit timeout")
        self.path, self.timeout = path, busy_timeout_ms / 1000
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS knowledge_revisions_v1 ("
                       "tenant TEXT NOT NULL, source TEXT NOT NULL, document TEXT NOT NULL, revision TEXT NOT NULL, "
                       "metadata TEXT NOT NULL, indexed TEXT NOT NULL, digest TEXT NOT NULL, "
                       "PRIMARY KEY(tenant,source,document,revision))")
            db.execute("CREATE TABLE IF NOT EXISTS knowledge_heads_v1 ("
                       "tenant TEXT NOT NULL, source TEXT NOT NULL, document TEXT NOT NULL, revision TEXT NOT NULL, "
                       "PRIMARY KEY(tenant,source,document))")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=self.timeout)
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    async def publish(self, indexed: IndexedDocument, *, expected_revision: str | None):
        indexed = IndexedDocument.model_validate(indexed)
        return await asyncio.to_thread(self._publish, indexed, expected_revision)

    async def publication_state(self, document, *, expected_revision, policy_digest):
        """Operator preflight avoids re-embedding an acknowledged or lost-ack revision."""
        return await asyncio.to_thread(self._publication_state, document, expected_revision, policy_digest)

    def _publication_state(self, document, expected_revision, policy_digest):
        key = (document.tenant_id, document.source_id, document.document_id)
        with self._connect() as db:
            db.execute("BEGIN")
            head = db.execute("SELECT revision FROM knowledge_heads_v1 WHERE tenant=? AND source=? AND document=?", key).fetchone()
            row = db.execute("SELECT indexed,digest FROM knowledge_revisions_v1 WHERE tenant=? AND source=? AND document=? AND revision=?",
                             (*key, document.revision)).fetchone()
            if row:
                existing = self._verify(row)
                if existing.document != document or existing.index_policy_digest != policy_digest:
                    raise KnowledgeConflict("knowledge_revision_conflict")
                if head != (document.revision,):
                    raise KnowledgeConflict("knowledge_revision_superseded")
                return existing
            if (None if head is None else head[0]) != expected_revision:
                raise KnowledgeConflict("knowledge_head_conflict")
            return None  # Final publication rechecks CAS in its own write transaction.

    def _publish(self, indexed, expected_revision):
        doc = indexed.document
        key = (doc.tenant_id, doc.source_id, doc.document_id)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            head = db.execute("SELECT revision FROM knowledge_heads_v1 WHERE tenant=? AND source=? AND document=?", key).fetchone()
            prior = db.execute("SELECT digest FROM knowledge_revisions_v1 WHERE tenant=? AND source=? AND document=? AND revision=?",
                               (*key, doc.revision)).fetchone()
            if prior:
                if prior[0] != indexed.fingerprint():
                    raise KnowledgeConflict("knowledge_revision_conflict")
                if head != (doc.revision,):
                    raise KnowledgeConflict("knowledge_revision_superseded")
                return indexed  # Lost acknowledgement of this exact publication.
            if (None if head is None else head[0]) != expected_revision:
                raise KnowledgeConflict("knowledge_head_conflict")
            if head:
                previous = KnowledgeDocument.model_validate_json(db.execute(
                    "SELECT metadata FROM knowledge_revisions_v1 WHERE tenant=? AND source=? AND document=? AND revision=?",
                    (*key, head[0])).fetchone()[0])
                if doc.updated_at < previous.updated_at or doc.checked_at < previous.checked_at:
                    raise KnowledgeConflict("knowledge_revision_time_regressed")
            db.execute("INSERT INTO knowledge_revisions_v1 VALUES (?,?,?,?,?,?,?)",
                       (*key, doc.revision, doc.canonical_json(), indexed.canonical_json(), indexed.fingerprint()))
            db.execute("INSERT INTO knowledge_heads_v1 VALUES (?,?,?,?) ON CONFLICT(tenant,source,document) "
                       "DO UPDATE SET revision=excluded.revision", (*key, doc.revision))
        return indexed

    async def snapshot(self, grant, source_id):
        """ACL is applied before loading indexes, computing corpus statistics or ranking."""
        return await asyncio.to_thread(self._snapshot, grant, source_id)

    def _snapshot(self, grant, source_id):
        values = []
        with self._connect() as db:
            db.execute("BEGIN")
            rows = db.execute("SELECT r.document,r.revision,r.metadata FROM knowledge_revisions_v1 r "
                "JOIN knowledge_heads_v1 h USING(tenant,source,document,revision) "
                "WHERE r.tenant=? AND r.source=? ORDER BY r.document", (grant.scope.tenant_id, source_id))
            for identifier, revision, metadata in rows:
                doc = KnowledgeDocument.model_validate_json(metadata)
                if (doc.tenant_id, doc.source_id, doc.document_id, doc.revision) != (
                        grant.scope.tenant_id, source_id, identifier, revision):
                    raise KnowledgeConflict("knowledge_metadata_integrity_failed")
                if doc.status != "active" or not doc.access.allows(grant):
                    continue
                row = db.execute("SELECT indexed,digest FROM knowledge_revisions_v1 "
                    "WHERE tenant=? AND source=? AND document=? AND revision=?",
                    (doc.tenant_id, source_id, identifier, revision)).fetchone()
                value = self._verify(row)
                if value.document != doc:
                    raise KnowledgeConflict("knowledge_metadata_integrity_failed")
                values.append(value)
        return tuple(values), digest([v.fingerprint() for v in values])

    @staticmethod
    def _verify(row):
        value = IndexedDocument.model_validate_json(row[0])
        if value.fingerprint() != row[1]:
            raise KnowledgeConflict("knowledge_index_integrity_failed")
        return value

    async def read_revision(self, grant, source_id, document_id, revision):
        """Historical content needs both current-head and historical-version ACL access."""
        return await asyncio.to_thread(self._read_revision, grant, source_id, document_id, revision)

    def _read_revision(self, grant, source_id, document_id, revision):
        key = (grant.scope.tenant_id, source_id, document_id)
        with self._connect() as db:
            db.execute("BEGIN")
            current = db.execute("SELECT r.indexed,r.digest FROM knowledge_revisions_v1 r "
                "JOIN knowledge_heads_v1 h USING(tenant,source,document,revision) "
                "WHERE r.tenant=? AND r.source=? AND r.document=?", key).fetchone()
            row = db.execute("SELECT indexed,digest FROM knowledge_revisions_v1 "
                "WHERE tenant=? AND source=? AND document=? AND revision=?", (*key, revision)).fetchone()
            if not current or not row:
                raise KeyError("knowledge_revision_unavailable")
            head, value = self._verify(current), self._verify(row)
            if head.document.status != "active" or not all(v.document.access.allows(grant) for v in (head, value)):
                raise KeyError("knowledge_revision_unavailable")
            return value
