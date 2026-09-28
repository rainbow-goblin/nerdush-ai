from __future__ import annotations

import asyncio
import time
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(slots=True)
class ActiveRequest:
    request_id: str
    operation: str
    started_at: float
    state: str = "queued"
    thread_id: str | None = None

    # Produce age seconds for Telegram presentation and delivery.
    @property
    def age_seconds(self) -> int:
        return max(0, int(time.time() - self.started_at))

    # Produce started at iso for Telegram presentation and delivery.
    @property
    def started_at_iso(self) -> str:
        return datetime.fromtimestamp(self.started_at, tz=timezone.utc).isoformat(
            timespec="seconds"
        )


@dataclass(slots=True)
class PendingForward:
    text: str
    received_at: float
    source_chat_id: int | str | None = None
    source_message_id: int | None = None


class TelegramRuntime:
    """Process-local coordination for concurrent Telegram updates.

    Stateful operations are serialized per Telegram conversation. Read-only live
    commands intentionally do not use these locks.
    """

    # Initialize TelegramRuntime from the supplied settings and collaborators.
    def __init__(self) -> None:
        self._conversation_locks: defaultdict[str, asyncio.Lock] = defaultdict(
            asyncio.Lock
        )
        self._active_requests: defaultdict[str, dict[str, ActiveRequest]] = (
            defaultdict(dict)
        )
        self._pending_forwards: defaultdict[str, list[PendingForward]] = defaultdict(list)
        self._pending_forward_ttl_seconds = 86_400

    # Produce conversation lock for Telegram presentation and delivery.
    def conversation_lock(self, conversation_id: str) -> asyncio.Lock:
        return self._conversation_locks[conversation_id]

    def add_pending_forward(
        self,
        conversation_id: str,
        text: str,
        *,
        source_chat_id: int | str | None = None,
        source_message_id: int | None = None,
    ) -> int:
        """Buffer a forwarded message without starting an agent request."""
        self.expire_pending_forwards()
        self._pending_forwards[conversation_id].append(
            PendingForward(
                text=text,
                received_at=time.time(),
                source_chat_id=source_chat_id,
                source_message_id=source_message_id,
            )
        )
        return len(self._pending_forwards[conversation_id])

    def take_pending_forwards(self, conversation_id: str) -> tuple[PendingForward, ...]:
        """Atomically remove and return buffered forwards for one conversation."""
        self.expire_pending_forwards()
        items = tuple(self._pending_forwards.pop(conversation_id, []))
        return items

    def expire_pending_forwards(self) -> int:
        """Drop stale unconfirmed forwarded messages from transient memory."""
        cutoff = time.time() - self._pending_forward_ttl_seconds
        expired = 0
        for conversation_id, items in list(self._pending_forwards.items()):
            kept = [item for item in items if item.received_at >= cutoff]
            expired += len(items) - len(kept)
            if kept:
                self._pending_forwards[conversation_id] = kept
            else:
                self._pending_forwards.pop(conversation_id, None)
        return expired

    # Produce track request for Telegram presentation and delivery.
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
            # No early return here: a `return` inside `finally` would
            # silently swallow any exception still propagating from `yield`
            # whenever this conversation's tracking entry was already gone
            # (e.g. a concurrent request for the same conversation finishing
            # and popping it first). The idempotent no-op stays; only the
            # early exit that discarded exceptions is removed.
            requests = self._active_requests.get(conversation_id)
            if requests is not None:
                requests.pop(request.request_id, None)
                if not requests:
                    self._active_requests.pop(conversation_id, None)

    # Produce active requests for Telegram presentation and delivery.
    def active_requests(self, conversation_id: str) -> tuple[ActiveRequest, ...]:
        requests = self._active_requests.get(conversation_id, {})
        return tuple(sorted(requests.values(), key=lambda item: item.started_at))
