"""Durable LangGraph checkpoint adapter for the V2 JSON lifecycle.

Each checkpoint, its new channel blobs and metadata commit atomically. Pending
writes use LangGraph's reserved indices. No pickle, remote state or TTL reclaim.
This store does not authorize replay of an uncertain external operation.
"""

import asyncio
from contextlib import contextmanager
from pathlib import Path
import sqlite3

from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple, WRITES_IDX_MAP
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer


class SqliteCheckpointer(BaseCheckpointSaver):
    def __init__(self, path: Path, *, timeout_ms=5000):
        if not path.is_absolute():
            raise ValueError("checkpoint_directory_must_be_absolute")
        super().__init__(serde=JsonPlusSerializer(pickle_fallback=False,
            allowed_json_modules=(), allowed_msgpack_modules=()))
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path, self.timeout = path, timeout_ms / 1000
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS graph_checkpoints_v1 (
                  thread TEXT, ns TEXT, id TEXT, parent TEXT, type TEXT, value BLOB,
                  meta_type TEXT, meta BLOB, PRIMARY KEY(thread,ns,id));
                CREATE TABLE IF NOT EXISTS graph_blobs_v1 (
                  thread TEXT, ns TEXT, channel TEXT, version TEXT, type TEXT, value BLOB,
                  PRIMARY KEY(thread,ns,channel,version));
                CREATE TABLE IF NOT EXISTS graph_writes_v1 (
                  thread TEXT, ns TEXT, id TEXT, task TEXT, idx INTEGER, path TEXT,
                  channel TEXT, type TEXT, value BLOB, PRIMARY KEY(thread,ns,id,task,idx));
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=self.timeout)
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _key(config):
        value = config["configurable"]
        return value["thread_id"], value.get("checkpoint_ns", ""), value.get("checkpoint_id")

    @staticmethod
    def _config(thread, ns, checkpoint):
        return {"configurable": {"thread_id": thread, "checkpoint_ns": ns, "checkpoint_id": checkpoint}}

    def get_tuple(self, config):
        thread, ns, checkpoint = self._key(config)
        with self.connect() as db:
            db.execute("BEGIN")
            query = "SELECT id,parent,type,value,meta_type,meta FROM graph_checkpoints_v1 WHERE thread=? AND ns=?"
            args = (thread, ns)
            if checkpoint:
                query += " AND id=?"
                args += (checkpoint,)
            row = db.execute(query + " ORDER BY id DESC LIMIT 1", args).fetchone()
            if row is None:
                return None
            checkpoint, parent, kind, data, mkind, meta = row
            value = self.serde.loads_typed((kind, data))
            values = {}
            for channel, version in value["channel_versions"].items():
                blob = db.execute("SELECT type,value FROM graph_blobs_v1 WHERE thread=? AND ns=? AND channel=? AND version=?",
                                  (thread, ns, channel, str(version))).fetchone()
                if blob is None:
                    raise ValueError("checkpoint_blob_missing")
                if blob[0] != "empty":
                    values[channel] = self.serde.loads_typed(blob)
            value["channel_values"] = values
            writes = [(task, channel, self.serde.loads_typed((kind, data)))
                for task, channel, kind, data in db.execute(
                    "SELECT task,channel,type,value FROM graph_writes_v1 WHERE thread=? AND ns=? AND id=? ORDER BY task,idx",
                    (thread, ns, checkpoint))]
            return CheckpointTuple(self._config(thread, ns, checkpoint), value,
                self.serde.loads_typed((mkind, meta)), self._config(thread, ns, parent) if parent else None, writes)

    def put(self, config, checkpoint, metadata, new_versions):
        thread, ns, parent = self._key(config)
        value = checkpoint.copy()
        channels = value.pop("channel_values")
        kind, data = self.serde.dumps_typed(value)
        mkind, meta = self.serde.dumps_typed(metadata)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for channel, version in new_versions.items():
                blob = self.serde.dumps_typed(channels[channel]) if channel in channels else ("empty", b"")
                old = db.execute("SELECT type,value FROM graph_blobs_v1 WHERE thread=? AND ns=? AND channel=? AND version=?",
                    (thread, ns, channel, str(version))).fetchone()
                if old is not None and tuple(old) != blob:
                    raise ValueError("checkpoint_version_conflict")
                db.execute("INSERT OR IGNORE INTO graph_blobs_v1 VALUES (?,?,?,?,?,?)",
                    (thread, ns, channel, str(version), *blob))
            old = db.execute("SELECT parent,type,value,meta_type,meta FROM graph_checkpoints_v1 WHERE thread=? AND ns=? AND id=?",
                             (thread, ns, checkpoint["id"])).fetchone()
            if old is not None and tuple(old) != (parent, kind, data, mkind, meta):
                raise ValueError("checkpoint_identity_conflict")
            db.execute("INSERT OR IGNORE INTO graph_checkpoints_v1 VALUES (?,?,?,?,?,?,?,?)",
                       (thread, ns, checkpoint["id"], parent, kind, data, mkind, meta))
        return self._config(thread, ns, checkpoint["id"])

    def put_writes(self, config, writes, task_id, task_path=""):
        thread, ns, checkpoint = self._key(config)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for index, (channel, value) in enumerate(writes):
                index = WRITES_IDX_MAP.get(channel, index)
                clause = "OR REPLACE" if index < 0 else "OR IGNORE"
                db.execute(f"INSERT {clause} INTO graph_writes_v1 VALUES (?,?,?,?,?,?,?,?,?)",
                    (thread, ns, checkpoint, task_id, index, task_path, channel, *self.serde.dumps_typed(value)))

    def list(self, config, *, filter=None, before=None, limit=None):
        with self.connect() as db:
            rows = db.execute("SELECT thread,ns,id FROM graph_checkpoints_v1 ORDER BY id DESC").fetchall()
        count = 0
        for thread, ns, checkpoint in rows:
            if config and (thread, ns) != self._key(config)[:2]:
                continue
            if before and checkpoint >= self._key(before)[2]:
                continue
            item = self.get_tuple(self._config(thread, ns, checkpoint))
            if filter and any(item.metadata.get(key) != value for key, value in filter.items()):
                continue
            if limit is not None and count >= limit:
                break
            yield item
            count += 1

    async def aget_tuple(self, config):
        return await asyncio.to_thread(self.get_tuple, config)

    async def aput(self, config, checkpoint, metadata, new_versions):
        return await asyncio.to_thread(self.put, config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    async def alist(self, config, *, filter=None, before=None, limit=None):
        items = await asyncio.to_thread(lambda: list(self.list(config, filter=filter, before=before, limit=limit)))
        for item in items:
            yield item
