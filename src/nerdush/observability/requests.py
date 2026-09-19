"""Scoped complete request timing journal; diagnostics do not record message text."""

from contextlib import contextmanager
from pathlib import Path
import sqlite3
import logging
from contextlib import contextmanager
import time


class RequestTimings:
    def __init__(self,path):
        self.path = Path(path)
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS request_timings (sequence INTEGER PRIMARY KEY AUTOINCREMENT, thread TEXT, request TEXT, elapsed REAL, status TEXT)')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path,timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def measure(self,thread,request):
        started, result = time.perf_counter(), {'status':'failed'}
        try:
            yield result
        finally:
            try:
                with self.connect() as db:
                    db.execute('INSERT INTO request_timings (thread,request,elapsed,status) VALUES (?,?,?,?)',
                        (thread,request,time.perf_counter()-started,result['status']))
            except sqlite3.Error:
                logging.getLogger(__name__).warning('V2_REQUEST_TIMING_WRITE_FAILED')

    def recent(self,thread,count):
        if type(count) is not int or not 1 <= count <= 50:
            raise ValueError('invalid_request_timing_count')
        with self.connect() as db:
            return [dict(zip(('request','elapsed_seconds','status'),row)) for row in db.execute(
                'SELECT request,elapsed,status FROM request_timings WHERE thread=? ORDER BY sequence DESC LIMIT ?', (thread,count))]
