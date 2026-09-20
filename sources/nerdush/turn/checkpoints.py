"""Redis LangGraph checkpoints, channel blobs and pending writes.

Checkpoint publication and new channel blobs commit in one Redis transaction.
Serialization excludes pickle. No TTL reclaim or replay of unknown effects.
"""

import asyncio
import base64
from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple, WRITES_IDX_MAP
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from nerdush.storage.redis import atomic, require_backend


class RedisCheckpointer(BaseCheckpointSaver):
    def __init__(self, backend):
        super().__init__(serde=JsonPlusSerializer(pickle_fallback=False,
            allowed_json_modules=(), allowed_msgpack_modules=()))
        self.backend = require_backend(backend)

    def _dump(self, value):
        kind, data = self.serde.dumps_typed(value)
        return [kind, base64.b64encode(data).decode('ascii')]

    def _load(self, value):
        return self.serde.loads_typed((value[0], base64.b64decode(value[1], validate=True)))

    @staticmethod
    def _key(config):
        value = config['configurable']
        return value['thread_id'], value.get('checkpoint_ns', ''), value.get('checkpoint_id')

    @staticmethod
    def _config(thread, ns, checkpoint):
        return {'configurable': {'thread_id': thread, 'checkpoint_ns': ns, 'checkpoint_id': checkpoint}}

    @atomic
    def get_tuple(self, config):
        thread, ns, checkpoint = self._key(config)
        with self.backend.transaction() as db:
            if checkpoint is None:
                checkpoint = db.get('heads', [thread, ns])
            if checkpoint is None:
                return None
            row = db.get(('checkpoints', thread, ns), checkpoint)
            if row is None:
                return None
            parent, data, meta = row
            value = self._load(data)
            values = {}
            for channel, version in value['channel_versions'].items():
                blob = db.get(('blobs', thread, ns), [channel, str(version)])
                if blob is None:
                    raise ValueError('checkpoint_blob_missing')
                if blob[0] != 'empty':
                    values[channel] = self._load(blob)
            value['channel_values'] = values
            writes = [(task, row[1], self._load(row[2])) for (task, idx), row in
                      sorted(db.items(('writes', thread, ns, checkpoint)), key=lambda item: (item[0][0], item[0][1]))]
            return CheckpointTuple(self._config(thread, ns, checkpoint), value,
                self._load(meta), self._config(thread, ns, parent) if parent else None, writes)

    @atomic
    def put(self, config, checkpoint, metadata, new_versions):
        thread, ns, parent = self._key(config)
        value = checkpoint.copy()
        channels = value.pop('channel_values')
        row = [parent, self._dump(value), self._dump(metadata)]
        with self.backend.transaction() as db:
            for channel, version in new_versions.items():
                blob = self._dump(channels[channel]) if channel in channels else ['empty', '']
                key = [channel, str(version)]
                old = db.get(('blobs', thread, ns), key)
                if old is not None and old != blob:
                    raise ValueError('checkpoint_version_conflict')
                db.put(('blobs', thread, ns), key, blob, absent=True)
            old = db.get(('checkpoints', thread, ns), checkpoint['id'])
            if old is not None and old != row:
                raise ValueError('checkpoint_identity_conflict')
            db.put(('checkpoints', thread, ns), checkpoint['id'], row, absent=True)
            db.put('catalog', [thread, ns, checkpoint['id']], True, absent=True)
            current = db.get('heads', [thread, ns])
            if current is None or current < checkpoint['id']:
                db.put('heads', [thread, ns], checkpoint['id'])
        return self._config(thread, ns, checkpoint['id'])

    @atomic
    def put_writes(self, config, writes, task_id, task_path=''):
        thread, ns, checkpoint = self._key(config)
        with self.backend.transaction() as db:
            for index, (channel, value) in enumerate(writes):
                index = WRITES_IDX_MAP.get(channel, index)
                db.put(('writes', thread, ns, checkpoint), [task_id, index],
                       [task_path, channel, self._dump(value)], absent=index >= 0)

    @atomic
    def _catalog(self):
        with self.backend.transaction() as db:
            return sorted((key for key, _ in db.items('catalog')), key=lambda key: key[2], reverse=True)

    def list(self, config, *, filter=None, before=None, limit=None):
        count = 0
        for thread, ns, checkpoint in self._catalog():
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

    async def aput_writes(self, config, writes, task_id, task_path=''):
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    async def alist(self, config, *, filter=None, before=None, limit=None):
        items = await asyncio.to_thread(lambda: list(self.list(config, filter=filter, before=before, limit=limit)))
        for item in items:
            yield item
