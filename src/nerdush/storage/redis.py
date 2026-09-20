"""Redis records with optimistic, atomic multi-record commits.

Only pure storage methods are retried on WATCH conflicts. Connection failures
are never retried here: a lost EXEC acknowledgement may represent a committed
operation. No key expiry, database clearing, SQL engine, or local fallback.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
import json
import re

from redis import Redis
from redis.exceptions import RedisError, WatchError, LockNotOwnedError
from redis.backoff import NoBackoff
from redis.retry import Retry

from nerdush.contracts.base import canonical_json, digest


__all__ = ("RedisBackend", "RedisBackends", "RedisError", "StorageConflict",
           "atomic", "require_backend")


class StorageConflict(ValueError):
    pass


def atomic(method):
    """Retry a pure read/modify/commit method, never external provider work."""
    @wraps(method)
    def run(self, *args, **kwargs):
        for _ in range(self.backend.transaction_attempts):
            try:
                return method(self, *args, **kwargs)
            except WatchError:
                continue
        raise StorageConflict("redis_transaction_contended")
    return run


class RedisBackend:
    def __init__(self, client, namespace, *, transaction_attempts=16):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_-]{2,255}", namespace):
            raise ValueError("invalid_redis_namespace")
        if type(transaction_attempts) is not int or transaction_attempts < 1:
            raise ValueError("invalid_redis_transaction_attempts")
        self.client, self.namespace = client, namespace
        self.transaction_attempts = transaction_attempts

    @classmethod
    def from_config(cls, config, database):
        """Construct one role backend from the explicit URL and configured DB."""
        required = {"url", "namespace", "runtime_db", "session_db", "memory_db",
            "vector_db", "checkpoint_db", "socket_timeout_seconds",
            "connect_timeout_seconds", "transaction_attempts"}
        if not isinstance(config, dict) or set(config) != required:
            raise ValueError("explicit_redis_configuration_required")
        if database not in {"runtime_db", "session_db", "memory_db", "vector_db", "checkpoint_db"}:
            raise ValueError("unknown_redis_database_role")
        client = Redis.from_url(config["url"], db=config[database],
            decode_responses=False,
            socket_timeout=config["socket_timeout_seconds"],
            socket_connect_timeout=config["connect_timeout_seconds"],
            retry=Retry(NoBackoff(), 0), protocol=2)
        if database in {"vector_db", "checkpoint_db"} and (
                config[database] != 0
                or client.connection_pool.connection_kwargs.get("db", 0) != 0):
            raise ValueError("redis_search_requires_database_zero")
        return cls(client, config["namespace"],
                   transaction_attempts=config["transaction_attempts"])

    def child(self, name):
        return RedisBackend(self.client, self.namespace + ":" + name,
                            transaction_attempts=self.transaction_attempts)

    def key(self, collection):
        return self.namespace + ":records:" + digest(collection)

    @contextmanager
    def lease(self, name, seconds):
        lock = self.client.lock(self.namespace + ':lease:' + name, timeout=seconds,
                                blocking=False, thread_local=False)
        acquired = lock.acquire()
        try:
            yield bytes(lock.local.token) if acquired else None
        finally:
            if acquired:
                try:
                    lock.release()
                except LockNotOwnedError:
                    pass  # The expired owner cannot release its successor's lease.

    @contextmanager
    def transaction(self):
        with self.client.pipeline(transaction=True) as pipe:
            tx = Records(self, pipe)
            try:
                yield tx
            except (ValueError, KeyError, TypeError):
                # A concurrent commit can make later reads disagree with earlier
                # ones before we reach EXEC (for example, an apparent duplicate
                # outbox job). Validate the watched snapshot without applying any
                # writes; a WatchError retries the pure method from fresh state.
                pipe.multi()
                pipe.ping()
                pipe.execute()
                raise
            pipe.multi()
            for key, rows in tx.pending.items():
                pipe.hset(key, mapping=rows)
            for key, fields in tx.search_hashes.items():
                pipe.hset(key, mapping=fields)
            # EXEC validates watched reads even when nothing changed.
            pipe.ping()
            pipe.execute()

    def verify(self, *, search=False):
        self.client.ping()
        if search:
            self.client.execute_command("FT._LIST")


@dataclass(frozen=True, slots=True)
class RedisBackends:
    """Role-specific Redis clients; only vector/checkpoint roles use DB 0."""

    runtime: RedisBackend
    session: RedisBackend
    memory: RedisBackend
    vector: RedisBackend
    checkpoint: RedisBackend

    @classmethod
    def from_config(cls, config):
        return cls(*(RedisBackend.from_config(config, role + "_db") for role in
            ("runtime", "session", "memory", "vector", "checkpoint")))

    def verify(self):
        # Redis connections are intentionally independent because SELECT is
        # connection state.  Search modules are checked only on DB 0.
        for backend in (self.runtime, self.session, self.memory):
            backend.verify()
        self.vector.verify(search=True)
        self.checkpoint.verify(search=True)



def require_backend(value):
    if not isinstance(value, RedisBackend):
        raise ValueError("explicit_redis_backend_required")
    return value


class Records:
    def __init__(self, backend, pipe):
        self.backend, self.pipe = backend, pipe
        self.watched, self.pending = set(), {}
        self.search_hashes = {}

    def check_lease(self, name, token):
        key = self.backend.namespace + ':lease:' + name
        self.pipe.watch(key)
        if self.pipe.get(key) != token:
            raise StorageConflict('redis_lease_lost')

    def publish_hash(self, key, fields):
        if not key.startswith(self.backend.namespace + ":search:"):
            raise ValueError("search_key_outside_namespace")
        if key not in self.watched:
            self.pipe.watch(key)
            if self.pipe.type(key) not in (b"none", b"hash"):
                raise StorageConflict("redis_search_record_type_changed")
            self.watched.add(key)
        self.search_hashes[key] = fields

    def _watch(self, collection):
        key = self.backend.key(collection)
        if key not in self.watched:
            self.pipe.watch(key)
            if self.pipe.type(key) not in (b"none", b"hash"):
                raise StorageConflict("redis_record_type_changed")
            self.watched.add(key)
        return key

    def _raw(self, key, field):
        staged = self.pending.get(key, {})
        return staged[field] if field in staged else self.pipe.hget(key, field)

    def get(self, collection, field, default=None):
        key = self._watch(collection)
        raw = self._raw(key, canonical_json(field).encode())
        return default if raw is None else json.loads(raw)[1]

    def put(self, collection, field, value, *, absent=False):
        key = self._watch(collection)
        field = canonical_json(field).encode()
        raw = self._raw(key, field)
        if raw is not None:
            if absent:
                return False
            sequence = json.loads(raw)[0]
        else:
            sequence = int(self._raw(key, b"@sequence") or 0) + 1
            self.pending.setdefault(key, {})[b"@sequence"] = str(sequence).encode()
        self.pending.setdefault(key, {})[field] = canonical_json([sequence, value]).encode()
        return True

    def insert(self, collection, field, value):
        if not self.put(collection, field, value, absent=True):
            raise StorageConflict("redis_record_already_exists")

    def items(self, collection):
        key = self._watch(collection)
        rows = dict(self.pipe.hgetall(key))
        rows.update(self.pending.get(key, {}))
        return tuple((json.loads(field), value) for _, field, value in sorted(
            (json.loads(raw)[0], field, json.loads(raw)[1])
            for field, raw in rows.items() if field != b"@sequence"))

    def values(self, collection):
        return tuple(value for _, value in self.items(collection))
