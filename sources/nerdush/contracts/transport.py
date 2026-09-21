"""Transport values without Telegram SDK objects or domain routing authority."""

from typing import Literal, Self
from pydantic import model_validator

from .base import FrozenValue, Identifier, NonNegative, Positive, Probability, Timestamp, unique
from .identity import Scope
from .input import QuotedContent
from .lifecycle import TurnRequest, TurnState
from .persistence import PersistedTurn


class TelegramPolicy(FrozenValue):
    schema_id: Literal["nerdush.telegram-policy/v1"] = "nerdush.telegram-policy/v1"
    revision: Identifier
    tenant_id: Identifier
    bot_id: Positive
    bot_username: Identifier
    allowed_user_ids: tuple[Positive, ...]
    allowed_chat_ids: tuple[int, ...] = ()
    allow_any_group: bool = False
    default_language: Literal["ru", "en", "he", "es", "pt"] = "ru"
    request_timeout_seconds: Positive = 30
    poll_timeout_seconds: Positive = 20
    poll_lease_seconds: Positive = 60
    progress_interval_seconds: Positive = 4
    approval_ttl_seconds: Positive = 300
    worker_concurrency: Positive = 2

    @model_validator(mode="after")
    def explicit_access(self) -> Self:
        unique(self.allowed_user_ids, "Telegram users")
        unique(self.allowed_chat_ids, "Telegram chats")
        if self.worker_concurrency > 64:
            raise ValueError("telegram_worker_concurrency_exceeds_limit")
        if self.poll_timeout_seconds >= self.request_timeout_seconds:
            raise ValueError("HTTP timeout must exceed the long poll timeout")
        if self.poll_lease_seconds <= self.request_timeout_seconds:
            raise ValueError("poll lease must exceed the HTTP timeout")
        if not self.bot_username.isascii() or not self.bot_username.replace("_", "").isalnum():
            raise ValueError("invalid bot username")
        return self


class TelegramMessage(FrozenValue):
    schema_id: Literal["nerdush.telegram-message/v1"] = "nerdush.telegram-message/v1"
    bot_id: Positive
    update_id: NonNegative
    message_id: Positive
    chat_id: int
    chat_type: Literal["private", "group", "supergroup"]
    topic_id: Positive | None = None
    user_id: Positive
    received_at: Timestamp
    language: Literal["ru", "en", "he", "es", "pt"]
    language_confidence: Probability | None = None
    user_text: str
    quoted_context: tuple[QuotedContent, ...] = ()
    command: Identifier | None = None
    command_argument: str = ""

    @property
    def actor_id(self) -> str:
        return f"telegram:user:{self.user_id}"

    @property
    def thread_id(self) -> str:
        # A forum topic and actor are separate conversation/privacy boundaries.
        return f"telegram:{self.bot_id}:{self.chat_id}:{self.topic_id or 0}:{self.user_id}"

    @property
    def request_key(self) -> str:
        return f"telegram:{self.bot_id}:{self.chat_id}:{self.message_id}"

    @property
    def destination(self) -> str:
        return f"telegram:{self.bot_id}:{self.chat_id}:{self.topic_id or 0}:{self.message_id}"


class TransportAdmission(FrozenValue):
    schema_id: Literal["nerdush.transport-admission/v1"] = "nerdush.transport-admission/v1"
    message: TelegramMessage
    scope: Scope | None = None
    status: Literal["pending", "running", "waiting_approval", "done", "unknown"] = "pending"
    request: TurnRequest | None = None
    state: TurnState | None = None
    receipt: PersistedTurn | None = None
    notice: str | None = None

    @model_validator(mode="after")
    def bound(self) -> Self:
        if self.status != "pending" and self.scope is None:
            raise ValueError("admitted work requires a scope")
        if self.scope is not None and self.scope.thread_id != self.message.thread_id:
            raise ValueError("transport conversation scope mismatch")
        if self.request is not None:
            turn = self.request.input
            m = self.message
            if (turn.scope, turn.actor_id, turn.request_key, turn.channel, turn.delivery_target,
                    turn.user_text, turn.quoted_context, turn.language,
                    turn.language_confidence, turn.received_at) != (
                    self.scope, m.actor_id, m.request_key, "telegram", m.destination,
                    m.user_text, m.quoted_context, m.language,
                    m.language_confidence, m.received_at):
                raise ValueError("transport request binding mismatch")
        if self.state is not None and self.state.request != self.request:
            raise ValueError("transport state binding mismatch")
        if self.status == "waiting_approval" and (self.state is None or self.state.status != "waiting_approval"):
            raise ValueError("waiting admission requires an actual graph interruption")
        if self.receipt is not None and (self.request is None or self.receipt.scope != self.scope
                or self.receipt.request_key != self.message.request_key):
            raise ValueError("transport receipt binding mismatch")
        return self
