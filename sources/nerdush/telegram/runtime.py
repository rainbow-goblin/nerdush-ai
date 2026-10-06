from __future__ import annotations

import asyncio
import time
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

from .paging import PendingReply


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
        self._pending_replies: dict[str, PendingReply] = {}
        self._session_revisions: defaultdict[str, int] = defaultdict(int)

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

    def retain_reply(self, conversation_id: str, reply: PendingReply, *, ttl_seconds: int,
                     max_results: int) -> None:
        """Keep only bounded, expiring presentation content; never a second graph."""
        now = time.monotonic()
        for key, value in list(self._pending_replies.items()):
            if value.expires <= now:
                self._pending_replies.pop(key, None)
        self.clear_reply(conversation_id)
        while len(self._pending_replies) >= max_results:
            self._pending_replies.pop(next(iter(self._pending_replies)))
        reply.expires = now + ttl_seconds
        self._pending_replies[conversation_id] = reply

    def pending_reply(self, conversation_id: str) -> PendingReply | None:
        """Read a valid reply cursor isolated by chat, topic and requesting user."""
        reply = self._pending_replies.get(conversation_id)
        if reply is not None and reply.expires <= time.monotonic():
            self.clear_reply(conversation_id)
            return None
        return reply

    def clear_reply(self, conversation_id: str) -> None:
        """Discard delivery state on a new question or session change."""
        reply = self._pending_replies.pop(conversation_id, None)
        if reply is not None:
            reply.cancel_event.set()

    def session_revision(self, conversation_id: str) -> int:
        """Identify the session generation captured when an update arrives."""
        return self._session_revisions[conversation_id]

    def reset_conversation(self, conversation_id: str) -> None:
        """Interrupt delivery and invalidate queued updates from the previous session."""
        self._session_revisions[conversation_id] += 1
        self.clear_reply(conversation_id)
        self._pending_forwards.pop(conversation_id, None)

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
