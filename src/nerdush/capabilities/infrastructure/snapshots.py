"""Tenant-scoped immutable observations and atomic topology generations.

Cache expiry only affects eligibility; it never deletes the underlying observation.
The application owner lock fences processes; compare-and-swap fences stale publishers.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from nerdush.contracts.base import canonical_json, digest, strict_json


class SnapshotStore:
    def __init__(self, path, tenant_id):
        self.path, self.tenant_id = Path(path), tenant_id
        if not self.path.is_absolute() or not tenant_id:
            raise ValueError('explicit_snapshot_scope_required')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS observations (
                    tenant TEXT NOT NULL, key TEXT NOT NULL, digest TEXT NOT NULL,
                    observed TEXT NOT NULL, value TEXT NOT NULL,
                    PRIMARY KEY (tenant,key,digest));
                CREATE TABLE IF NOT EXISTS generations (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant TEXT NOT NULL, generation TEXT NOT NULL,
                    previous TEXT, observed TEXT NOT NULL, value TEXT NOT NULL,
                    UNIQUE(tenant,generation));
                CREATE TABLE IF NOT EXISTS heads (tenant TEXT PRIMARY KEY, generation TEXT NOT NULL);
            ''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    def check(self, tenant):
        if tenant != self.tenant_id:
            raise ValueError('snapshot_tenant_mismatch')

    def observe(self, tenant, key, value, observed):
        self.check(tenant)
        if observed.tzinfo is None:
            raise ValueError('observation_timezone_required')
        observed = observed.astimezone(timezone.utc)
        encoded = canonical_json(value)
        identity = digest([observed.isoformat(), value])
        with self.connect() as db:
            db.execute('INSERT OR IGNORE INTO observations VALUES (?,?,?,?,?)',
                (tenant, key, identity, observed.isoformat(), encoded))
        return identity

    def cached(self, tenant, key, now, ttl):
        self.check(tenant)
        with self.connect() as db:
            row = db.execute('SELECT observed,value FROM observations WHERE tenant=? AND key=? ORDER BY observed DESC,rowid DESC LIMIT 1',
                (tenant, key)).fetchone()
        if row and 0 <= (now - datetime.fromisoformat(row[0])).total_seconds() < ttl:
            return strict_json(row[1])
        return None

    def observation(self, tenant, key, identity):
        self.check(tenant)
        with self.connect() as db:
            row = db.execute('SELECT value FROM observations WHERE tenant=? AND key=? AND digest=?',(tenant,key,identity)).fetchone()
        if row is None:
            raise ValueError('observation_unavailable')
        return strict_json(row[0])

    def current(self, tenant):
        self.check(tenant)
        with self.connect() as db:
            row = db.execute('SELECT generation FROM heads WHERE tenant=?', (tenant,)).fetchone()
        return row[0] if row else None

    def publish(self, tenant, value, *, expected):
        self.check(tenant)
        observed = datetime.fromisoformat(value['observed_at'])
        if observed.tzinfo is None or value['tenant_id'] != tenant:
            raise ValueError('invalid_snapshot_scope_or_time')
        generation = value['graph']['generation']
        encoded = canonical_json(value)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT generation FROM heads WHERE tenant=?', (tenant,)).fetchone()
            current = row[0] if row else None
            existing = db.execute('SELECT value FROM generations WHERE tenant=? AND generation=?', (tenant,generation)).fetchone()
            if existing:
                if existing[0] != encoded or current != generation:
                    raise ValueError('generation_conflict')
                return generation
            if current != expected:
                raise ValueError('stale_snapshot_publisher')
            db.execute('INSERT INTO generations (tenant,generation,previous,observed,value) VALUES (?,?,?,?,?)',
                (tenant,generation,current,observed.isoformat(),encoded))
            db.execute('INSERT INTO heads VALUES (?,?) ON CONFLICT(tenant) DO UPDATE SET generation=excluded.generation', (tenant,generation))
        return generation

    def read(self, tenant, generation=None):
        self.check(tenant)
        with self.connect() as db:
            if generation is None:
                row = db.execute('SELECT g.value FROM generations g JOIN heads h ON g.tenant=h.tenant AND g.generation=h.generation WHERE g.tenant=?', (tenant,)).fetchone()
            else:
                row = db.execute('SELECT value FROM generations WHERE tenant=? AND generation=?', (tenant,generation)).fetchone()
        return strict_json(row[0]) if row else None

    def history(self, tenant):
        self.check(tenant)
        with self.connect() as db:
            return [dict(zip(('generation','previous','observed_at'), row)) for row in db.execute(
                'SELECT generation,previous,observed FROM generations WHERE tenant=? ORDER BY sequence DESC', (tenant,))]
