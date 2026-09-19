"""Durable inbox, per-conversation admission and noncanonical control notices.

Running/unknown work is NEVER reclaimed by time. A lost worker may have crossed
an effect boundary; only a verified canonical receipt can resolve that case.
"""

from contextlib import contextmanager
from pathlib import Path
import sqlite3

from nerdush.contracts.base import canonical_json, digest
from nerdush.contracts.identity import Scope
from nerdush.contracts.transport import TransportAdmission
from .intake import CONTROL, READ_ONLY_CONTROL


class AdmissionConflict(ValueError):
    pass


class TelegramStore:
    def __init__(self, path: Path, policy):
        self.path, self.policy = path, policy
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS telegram_meta_v1 (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS telegram_inbox_v1 (
                    key TEXT PRIMARY KEY, thread TEXT NOT NULL, status TEXT NOT NULL, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS telegram_updates_v1 (id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS telegram_sessions_v1 (
                    scope TEXT PRIMARY KEY, thread TEXT NOT NULL, active INTEGER NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS telegram_active_v1 ON telegram_sessions_v1(thread) WHERE active=1;
                CREATE TABLE IF NOT EXISTS telegram_notices_v1 (
                    id TEXT PRIMARY KEY, destination TEXT NOT NULL, text TEXT NOT NULL,
                    status TEXT NOT NULL, acknowledgement TEXT, group_id TEXT NOT NULL, ordinal INTEGER NOT NULL);
            """)
            binding = canonical_json([policy.tenant_id, policy.bot_id])
            db.execute("INSERT OR IGNORE INTO telegram_meta_v1 VALUES ('binding', ?)", (binding,))
            if db.execute("SELECT value FROM telegram_meta_v1 WHERE key='binding'").fetchone()[0] != binding:
                raise AdmissionConflict("telegram_store_identity_changed")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=self.policy.sqlite_busy_timeout_ms / 1000)
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    def _read(self, db, key):
        row = db.execute("SELECT value FROM telegram_inbox_v1 WHERE key=?", (key,)).fetchone()
        return None if row is None else TransportAdmission.model_validate_json(row[0])

    def get(self, key):
        with self.connect() as db:
            return self._read(db, key)

    def receive(self, message):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            fingerprint = message.fingerprint()
            old_update = db.execute("SELECT fingerprint FROM telegram_updates_v1 WHERE id=?", (message.update_id,)).fetchone()
            if old_update and old_update[0] != fingerprint:
                raise AdmissionConflict("telegram_update_payload_conflict")
            old = self._read(db, message.request_key)
            if old is not None:
                if message.model_copy(update={"update_id": old.message.update_id}) != old.message:
                    raise AdmissionConflict("telegram_message_payload_conflict")
            else:
                old = TransportAdmission(message=message)
                db.execute("INSERT INTO telegram_inbox_v1 VALUES (?,?,?,?)",
                    (message.request_key, message.thread_id, old.status, old.canonical_json()))
            db.execute("INSERT OR IGNORE INTO telegram_updates_v1 VALUES (?,?)", (message.update_id, fingerprint))
            return old

    def _save(self, db, before, after):
        if after.message != before.message or (before.scope is not None and after.scope != before.scope):
            raise AdmissionConflict("admission_identity_changed")
        changed = db.execute("UPDATE telegram_inbox_v1 SET status=?,value=? WHERE key=? AND value=?",
            (after.status, after.canonical_json(), before.message.request_key, before.canonical_json())).rowcount
        if changed != 1:
            raise AdmissionConflict("admission_changed")
        return after

    def save(self, before, after, *, notice=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            value = self._save(db, before, after)
            if notice:
                self._notice(db, before.message.request_key + ":" + digest(notice), before.message.destination, notice)
            return value

    def _scope(self, message):
        return Scope(tenant_id=self.policy.tenant_id, thread_id=message.thread_id,
                     session_id="telegram-session:" + digest([message.thread_id, message.request_key]))

    def claim(self, key):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            value = self._read(db, key)
            if value is None or value.status != "pending":
                return None
            rows = db.execute("SELECT value FROM telegram_inbox_v1 WHERE thread=? AND status IN ('running','waiting_approval','unknown')",
                              (value.message.thread_id,)).fetchall()
            others = tuple(TransportAdmission.model_validate_json(r[0]) for r in rows)
            if any(o.status == "running" for o in others):
                return None
            if any(o.status == "unknown" for o in others) and value.message.command not in READ_ONLY_CONTROL:
                return None
            if others and value.message.command not in CONTROL:
                return None
            # Preserve intake order, except controls which must be able to answer
            # a paused turn even if ordinary messages are queued behind it.
            if value.message.command not in CONTROL:
                first = db.execute("SELECT key FROM telegram_inbox_v1 WHERE thread=? AND status='pending' ORDER BY rowid LIMIT 1",
                                   (value.message.thread_id,)).fetchone()
                if first[0] != key:
                    return None
            row = db.execute("SELECT scope FROM telegram_sessions_v1 WHERE thread=? AND active=1", (value.message.thread_id,)).fetchone()
            if row is None and value.message.command in READ_ONLY_CONTROL:
                row = db.execute("SELECT scope FROM telegram_sessions_v1 WHERE thread=? ORDER BY rowid DESC LIMIT 1", (value.message.thread_id,)).fetchone()
            scope = Scope.model_validate_json(row[0]) if row else self._scope(value.message)
            if row is None:
                db.execute("INSERT INTO telegram_sessions_v1 VALUES (?,?,1)", (scope.canonical_json(), value.message.thread_id))
            return self._save(db, value, value.model_copy(update={"scope": scope, "status": "running"}))

    def pending(self):
        with self.connect() as db:
            return tuple(r[0] for r in db.execute("SELECT key FROM telegram_inbox_v1 WHERE status='pending' ORDER BY rowid"))

    def barriers(self, thread):
        with self.connect() as db:
            return tuple(TransportAdmission.model_validate_json(r[0]) for r in db.execute(
                "SELECT value FROM telegram_inbox_v1 WHERE thread=? AND status IN ('waiting_approval','unknown') ORDER BY rowid", (thread,)))

    def sessions(self, thread=None):
        with self.connect() as db:
            rows = (db.execute("SELECT scope,active FROM telegram_sessions_v1 ORDER BY rowid") if thread is None else
                    db.execute("SELECT scope,active FROM telegram_sessions_v1 WHERE thread=? ORDER BY rowid", (thread,)))
            return tuple((Scope.model_validate_json(r[0]), bool(r[1])) for r in rows)

    def end_session(self, admission, *, replace):
        """Called after idempotent memory close, while the command owns the lane."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._read(db, admission.message.request_key) != admission or admission.status != "running":
                raise AdmissionConflict("session_command_claim_lost")
            db.execute("UPDATE telegram_sessions_v1 SET active=0 WHERE thread=?", (admission.message.thread_id,))
            if replace:
                scope = self._scope(admission.message)
                # A /chat_new that itself opened an empty session still gets a new identity.
                scope = scope.model_copy(update={"session_id": scope.session_id + ":new"})
                db.execute("INSERT INTO telegram_sessions_v1 VALUES (?,?,1)", (scope.canonical_json(), scope.thread_id))

    def offset(self):
        with self.connect() as db:
            row = db.execute("SELECT value FROM telegram_meta_v1 WHERE key='offset'").fetchone()
            return 0 if row is None else int(row[0])

    def advance_offset(self, old, new):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM telegram_meta_v1 WHERE key='offset'").fetchone()
            current = 0 if row is None else int(row[0])
            if current != old or new < old:
                raise AdmissionConflict("telegram_poll_cursor_conflict")
            db.execute("INSERT OR REPLACE INTO telegram_meta_v1 VALUES ('offset', ?)", (str(new),))

    def _notice(self, db, key, destination, text):
        # Each notice is split before being enqueued; a crash cannot recreate sent parts.
        from .wire import split_text
        for index, part in enumerate(split_text(text)):
            db.execute("INSERT OR IGNORE INTO telegram_notices_v1 VALUES (?,?,?,'pending',NULL,?,?)",
                (key + ":" + str(index), destination, part, key, index))

    def claim_notice(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT n.id,n.destination,n.text FROM telegram_notices_v1 n WHERE n.status='pending'
                AND NOT EXISTS (SELECT 1 FROM telegram_notices_v1 p WHERE p.group_id=n.group_id
                    AND p.ordinal<n.ordinal AND p.status!='sent') ORDER BY n.rowid LIMIT 1""").fetchone()
            if row:
                db.execute("UPDATE telegram_notices_v1 SET status='unknown' WHERE id=?", (row[0],))
            return row

    def finish_notice(self, key, *, acknowledgement=None, rejected=False):
        with self.connect() as db:
            status = "sent" if acknowledgement else "failed" if rejected else "unknown"
            db.execute("UPDATE telegram_notices_v1 SET status=?,acknowledgement=? WHERE id=? AND status='unknown'",
                       (status, acknowledgement, key))

    def notices(self):
        with self.connect() as db:
            return tuple(db.execute("SELECT id,status,acknowledgement FROM telegram_notices_v1 ORDER BY rowid"))
