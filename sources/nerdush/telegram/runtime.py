from __future__ import annotations

import asyncio
import time
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import AsyncIterator


@dataclass(slots=True)
class ActiveRequest:
    request_id: str
    operation: str
    started_at: float
    state: str = "queued"
    thread_id: str | None = None

    @property
    def age_seconds(self) -> int:
        return max(0, int(time.time() - self.started_at))

    @property
    def started_at_iso(self) -> str:
        return datetime.fromtimestamp(self.started_at, tz=timezone.utc).isoformat(
            timespec="seconds"
        )


class TelegramRuntime:
    """Process-local coordination for concurrent Telegram updates.

    Stateful operations are serialized per Telegram conversation. Read-only live
    commands intentionally do not use these locks.
    """

    def __init__(self) -> None:
        self._conversation_locks: defaultdict[str, asyncio.Lock] = defaultdict(
            asyncio.Lock
        )
        self._active_requests: defaultdict[str, dict[str, ActiveRequest]] = (
            defaultdict(dict)
        )

    def conversation_lock(self, conversation_id: str) -> asyncio.Lock:
        return self._conversation_locks[conversation_id]

    @asynccontextmanager
    async def track_request(
        self,
        conversation_id: str,
        *,
        operation: str,
    ) -> AsyncIterator[ActiveRequest]:
        request = ActiveRequest(
            request_id=str(uuid.uuid4()),
            operation=operation,
            started_at=time.time(),
        )
        self._active_requests[conversation_id][request.request_id] = request
        try:
            yield request
        finally:
            requests = self._active_requests.get(conversation_id)
            if requests is None:
                return
            requests.pop(request.request_id, None)
            if not requests:
                self._active_requests.pop(conversation_id, None)

    def active_requests(self, conversation_id: str) -> tuple[ActiveRequest, ...]:
        requests = self._active_requests.get(conversation_id, {})
        return tuple(sorted(requests.values(), key=lambda item: item.started_at))
