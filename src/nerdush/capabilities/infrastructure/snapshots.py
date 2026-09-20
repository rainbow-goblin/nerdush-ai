"""Tenant-scoped Redis observations and atomic topology generations."""

from datetime import datetime, timezone
from nerdush.storage.redis import atomic, require_backend
from nerdush.contracts.base import canonical_json, digest, strict_json


class SnapshotStore:
    def __init__(self, backend, tenant_id):
        self.backend, self.tenant_id = require_backend(backend), tenant_id
        if not tenant_id:
            raise ValueError('explicit_snapshot_scope_required')

    def check(self, tenant):
        if tenant != self.tenant_id:
            raise ValueError('snapshot_tenant_mismatch')

    @atomic
    def observe(self, tenant, key, value, observed):
        self.check(tenant)
        if observed.tzinfo is None:
            raise ValueError('observation_timezone_required')
        observed = observed.astimezone(timezone.utc)
        encoded = canonical_json(value)
        identity = digest([observed.isoformat(), value])
        with self.backend.transaction() as db:
            db.put(('observations', tenant, key), identity, [observed.isoformat(), encoded], absent=True)
            prior = db.get(('latest', tenant), key)
            if prior is None or prior[0] <= observed.isoformat():
                db.put(('latest', tenant), key, [observed.isoformat(), encoded])
        return identity

    @atomic
    def cached(self, tenant, key, now, ttl):
        self.check(tenant)
        with self.backend.transaction() as db:
            row = db.get(('latest', tenant), key)
        if row and 0 <= (now - datetime.fromisoformat(row[0])).total_seconds() < ttl:
            return strict_json(row[1])
        return None

    @atomic
    def observation(self, tenant, key, identity):
        self.check(tenant)
        with self.backend.transaction() as db:
            row = db.get(('observations', tenant, key), identity)
        if row is None:
            raise ValueError('observation_unavailable')
        return strict_json(row[1])

    @atomic
    def current(self, tenant):
        self.check(tenant)
        with self.backend.transaction() as db:
            return db.get('heads', tenant)

    @atomic
    def publish(self, tenant, value, *, expected):
        self.check(tenant)
        observed = datetime.fromisoformat(value['observed_at'])
        if observed.tzinfo is None or value['tenant_id'] != tenant:
            raise ValueError('invalid_snapshot_scope_or_time')
        generation = value['graph']['generation']
        encoded = canonical_json(value)
        with self.backend.transaction() as db:
            current = db.get('heads', tenant)
            existing = db.get(('generations', tenant), generation)
            if existing:
                if existing[2] != encoded or current != generation:
                    raise ValueError('generation_conflict')
                return generation
            if current != expected:
                raise ValueError('stale_snapshot_publisher')
            db.insert(('generations', tenant), generation, [current, observed.isoformat(), encoded])
            db.put('heads', tenant, generation)
        return generation

    @atomic
    def read(self, tenant, generation=None):
        self.check(tenant)
        with self.backend.transaction() as db:
            generation = generation if generation is not None else db.get('heads', tenant)
            row = db.get(('generations', tenant), generation) if generation is not None else None
        return strict_json(row[2]) if row else None

    @atomic
    def history(self, tenant):
        self.check(tenant)
        with self.backend.transaction() as db:
            return [{'generation': key, 'previous': value[0], 'observed_at': value[1]}
                    for key, value in reversed(db.items(('generations', tenant)))]
