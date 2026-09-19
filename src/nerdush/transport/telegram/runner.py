"""Explicit polling/worker loop for a shared local journal; never started on import."""

import asyncio
import fcntl

from .intake import integer
from .wire import SendRejected, SendUnknown


class TelegramRunner:
    def __init__(self, *, transport, delivery):
        self.transport, self.delivery = transport, delivery

    async def poll_once(self):
        store = self.transport.store
        with store.path.with_suffix(".poll.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            offset = store.offset()
            updates = await self.transport.api.updates(offset)
            ids = tuple(integer(u.get("update_id")) for u in updates)
            if any(i < offset for i in ids) or len(set(ids)) != len(ids):
                raise ValueError("telegram_poll_batch_identity_invalid")
            for update in sorted(updates, key=lambda u: u["update_id"]):
                self.transport.ingest(update)
            # A crash before cursor commit is harmless replay. Errors never skip a batch.
            if ids:
                store.advance_offset(offset, max(ids) + 1)
            return len(ids)

    async def work_once(self):
        for key in self.transport.store.pending():
            await self.transport.process(key)
        for scope, _ in self.transport.store.sessions():
            await self.delivery.run_once(scope)
        while await self.transport.flush_notice() is not None:
            pass

    async def run(self, stop: asyncio.Event):
        # Caller owns task lifetime, credentials, readiness and signal handling.
        while not stop.is_set():
            await self.work_once()
            delay = 0
            try:
                await self.poll_once()
            except SendRejected as error:
                if error.code != 429:
                    raise
                delay = error.retry_after or 1
            except SendUnknown:
                delay = 1
            if delay:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except TimeoutError:
                    pass
