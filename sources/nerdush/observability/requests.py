"""Scoped Redis timing journal; diagnostics do not record message text."""

from contextlib import contextmanager
import logging
import time
import uuid
from nerdush.storage.redis import RedisError, StorageConflict, atomic, require_backend


class RequestTimings:
    def __init__(self, backend):
        self.backend = require_backend(backend)

    @atomic
    def _append(self, thread, key, value):
        with self.backend.transaction() as db:
            db.put(('timings', thread), key, value, absent=True)

    @contextmanager
    def measure(self, thread, request):
        started, result = time.perf_counter(), {'status': 'failed'}
        try:
            yield result
        finally:
            try:
                self._append(thread, uuid.uuid4().hex, [request, time.perf_counter()-started, result['status']])
            except (RedisError, StorageConflict):
                logging.getLogger(__name__).warning('V2_REQUEST_TIMING_WRITE_FAILED')

    @atomic
    def recent(self, thread, count):
        if type(count) is not int or not 1 <= count <= 50:
            raise ValueError('invalid_request_timing_count')
        with self.backend.transaction() as db:
            return [dict(zip(('request','elapsed_seconds','status'), row))
                    for row in reversed(db.values(('timings', thread))[-count:])]
