"""Resource backpressure, not acquisition truncation. One instance per runtime."""

import asyncio
from contextlib import asynccontextmanager


class SingleFlight:
    """Share identical in-flight work; cancel it when the last waiter leaves."""
    def __init__(self):
        self.pending = {}

    async def run(self, key, factory):
        task, count = self.pending.get(key, (None, 0))
        if task is None:
            task = asyncio.create_task(factory())
        self.pending[key] = (task, count + 1)
        try:
            return await asyncio.shield(task)
        finally:
            current, count = self.pending[key]
            if count == 1:
                del self.pending[key]
                if not current.done():
                    current.cancel()
                    await asyncio.gather(current, return_exceptions=True)
            else:
                self.pending[key] = (current, count - 1)


class ResourceScheduler:
    def __init__(self, policy):
        self.policy = policy
        self._global = asyncio.Semaphore(policy.concurrency)
        self._lanes = {l.lane: asyncio.Semaphore(l.concurrency) for l in policy.lanes}
        self._targets, self._plans = {}, {}

    @asynccontextmanager
    async def slot(self, execution, lane, targets):
        scope = execution.plan.scope.tenant_id
        plan = execution.plan.fingerprint()
        lane_sem = self._lanes.setdefault(lane, asyncio.Semaphore(self.policy.default_lane_concurrency))
        keys = tuple((scope, lane, t) for t in sorted(set(targets)))
        # Reference counts include waiters so cleanup cannot create a second
        # semaphore for the same resource while a caller is queued.
        for key in keys:
            sem, count = self._targets.get(key, (asyncio.Semaphore(self.policy.per_target_concurrency), 0))
            self._targets[key] = (sem, count + 1)
        sem, count = self._plans.get(plan, (asyncio.Semaphore(execution.plan.limits.max_concurrency), 0))
        self._plans[plan] = (sem, count + 1)
        acquired = []
        try:
            for item in [*(self._targets[k][0] for k in keys), lane_sem, sem, self._global]:
                await item.acquire()
                acquired.append(item)
            yield
        finally:
            for item in reversed(acquired):
                item.release()
            for key in keys:
                item, n = self._targets[key]
                if n == 1:
                    del self._targets[key]
                else:
                    self._targets[key] = (item, n - 1)
            item, n = self._plans[plan]
            if n == 1:
                del self._plans[plan]
            else:
                self._plans[plan] = (item, n - 1)
