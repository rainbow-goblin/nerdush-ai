"""Redis-fenced polling and worker loop; never started on import."""

import asyncio

from .intake import integer
from .wire import SendRejected, SendUnknown


class TelegramRunner:
    def __init__(self, *, transport, delivery):
        self.transport, self.delivery = transport, delivery
        self._wake = asyncio.Event()
        self._wake.set()

    def notify_work(self):
        self._wake.set()

    async def wait_for_work(self, stop, *, timeout=None):
        if self._wake.is_set():
            self._wake.clear()
            return
        wake = asyncio.create_task(self._wake.wait())
        halted = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait(
                (wake, halted), timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (wake, halted):
                task.cancel()
            await asyncio.gather(wake, halted, return_exceptions=True)
            self._wake.clear()

    async def poll_once(self):
        store = self.transport.store
        with store.backend.lease('poll', store.policy.poll_lease_seconds) as token:
            if token is None:
                return 0
            offset = store.offset()
            updates = await self.transport.api.updates(offset)
            store.check_poller(token)
            ids = tuple(integer(u.get("update_id")) for u in updates)
            if any(i < offset for i in ids) or len(set(ids)) != len(ids):
                raise ValueError("telegram_poll_batch_identity_invalid")
            for update in sorted(updates, key=lambda u: u["update_id"]):
                self.transport.ingest(update)
            # A crash before cursor commit is harmless replay. Errors never skip a batch.
            if ids:
                store.advance_offset(offset, max(ids) + 1, token)
                self.notify_work()
            return len(ids)

    async def work_once(self):
        self._wake.clear()
        completed = 0
        while True:
            admissions = []
            for _ in range(self.transport.policy.worker_concurrency):
                admission = self.transport.store.claim_next()
                if admission is None:
                    break
                admissions.append(admission)
            if not admissions:
                break
            await asyncio.gather(*(
                self.transport.process_claimed(admission)
                for admission in admissions
            ))
            completed += len(admissions)
        for scope, _ in self.transport.store.sessions():
            completed += await self.delivery.run_once(scope) is not None
        while True:
            notice = await self.transport.flush_notice()
            if notice is None:
                break
            completed += 1
        return completed

    async def run(self, stop: asyncio.Event):
        # Caller owns task lifetime, credentials, readiness and signal handling.
        while not stop.is_set():
            if await self.work_once():
                continue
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
