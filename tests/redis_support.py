"""Explicit test-only Redis namespaces. Never flush a database."""

import os
from pathlib import Path
import uuid
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from nerdush.contracts.base import digest
from nerdush.storage.redis import RedisBackend

_RUN = uuid.uuid4().hex


def redis_backend(identity):
    if isinstance(identity, RedisBackend):
        return identity
    if not Path(identity).is_absolute():
        return identity  # Negative configuration fixtures must still fail.
    url = os.environ.get('NERDUSH_TEST_REDIS_URL')
    if not url:
        raise RuntimeError('Set NERDUSH_TEST_REDIS_URL to an isolated test Redis Stack')
    client = Redis.from_url(url, decode_responses=False, protocol=2,
        retry=Retry(NoBackoff(), 0), socket_timeout=5, socket_connect_timeout=2)
    return RedisBackend(client, 'nerdush:test:' + _RUN + ':' + digest(str(identity)), transaction_attempts=64)
