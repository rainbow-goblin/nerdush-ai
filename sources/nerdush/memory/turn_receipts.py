from __future__ import annotations

import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from redis.asyncio import Redis

DeliveryStatus = Literal["pending", "complete", "partial", "failed"]


class EvidenceReceiptRef(BaseModel):
    """Content-free evidence provenance retained for feedback attribution."""

    model_config = ConfigDict(extra="forbid")

    evidence_id: str = ""
    evidence_ref: str = ""
    source: str = ""
    tool: str = ""
    collected_at: float | None = None
    fresh_until: float | None = None
    status: str = ""
    payload_hash: str = ""
    origin: str = ""
    visibility: str = ""


class TurnReceiptDraft(BaseModel):
    """Request-local provenance waiting for canonical transcript identifiers."""

    model_config = ConfigDict(extra="forbid")

    request_id: str
    semantic_catalog_hash: str = ""
    route: dict[str, object] = Field(default_factory=dict)
    understanding: dict[str, object] = Field(default_factory=dict)
    model_attempts: list[dict[str, object]] = Field(default_factory=list)
    final_response: dict[str, object] = Field(default_factory=dict)
    evidence: list[EvidenceReceiptRef] = Field(default_factory=list)
    answer_sha256: str
    channel: str = ""
    input_chat_id: int | None = None
    input_user_id: int | None = None
    input_message_id: int | None = None


class TurnReceipt(TurnReceiptDraft):
    """Durable, content-free receipt connecting one turn to its provenance."""

    schema_version: int = 2
    receipt_id: str
    thread_id: str
    turn_id: str
    user_message_record_id: str
    assistant_message_record_id: str
    delivery_status: DeliveryStatus = "pending"
    output_message_ids: list[int] = Field(default_factory=list)
    created_at: float
    expires_at: float


class TurnReceiptRepository:
    """Store and address turn receipts in the session Redis database."""

    KEY_PREFIX = "nerdush:turn-receipt:v1"

    # Initialize TurnReceiptRepository from the supplied settings and collaborators.
    def __init__(
        self, redis: Redis, *, ttl_seconds: int, max_evidence_records: int = 64
    ) -> None:
        self.redis = redis
        self.ttl_seconds = ttl_seconds
        self.max_evidence_records = max_evidence_records

    # Build the receipt key from receipt_id.
    @classmethod
    def _receipt_key(cls, receipt_id: str) -> str:
        return f"{cls.KEY_PREFIX}:receipt:{receipt_id}"

    # Build the request key from request_id.
    @classmethod
    def _request_key(cls, request_id: str) -> str:
        return f"{cls.KEY_PREFIX}:request:{request_id}"

    # Build the turn key from turn_id.
    @classmethod
    def _turn_key(cls, turn_id: str) -> str:
        return f"{cls.KEY_PREFIX}:turn:{turn_id}"

    # Build the message record key from message_record_id.
    @classmethod
    def _message_record_key(cls, message_record_id: str) -> str:
        return f"{cls.KEY_PREFIX}:record:{message_record_id}"

    # Build the telegram key from chat_id and message_id.
    @classmethod
    def _telegram_key(cls, chat_id: int, message_id: int) -> str:
        return f"{cls.KEY_PREFIX}:telegram:{chat_id}:{message_id}"

    def enqueue_create(self, pipeline, receipt: TurnReceipt) -> None:
        """Queue the receipt and its indexes in the caller's transaction."""

        indexes = {
            self._request_key(receipt.request_id): receipt.receipt_id,
            self._turn_key(receipt.turn_id): receipt.receipt_id,
            self._message_record_key(
                receipt.user_message_record_id
            ): receipt.receipt_id,
            self._message_record_key(
                receipt.assistant_message_record_id
            ): receipt.receipt_id,
        }
        if receipt.input_chat_id is not None and receipt.input_message_id is not None:
            indexes[
                self._telegram_key(receipt.input_chat_id, receipt.input_message_id)
            ] = receipt.receipt_id
        pipeline.set(
            self._receipt_key(receipt.receipt_id),
            receipt.model_dump_json(),
            ex=self.ttl_seconds,
        )
        for key, receipt_id in indexes.items():
            pipeline.set(key, receipt_id, ex=self.ttl_seconds)

    # Retrieve the requested value.
    async def get(self, receipt_id: str) -> TurnReceipt | None:
        payload = await self.redis.get(self._receipt_key(receipt_id))
        return TurnReceipt.model_validate_json(payload) if payload else None

    # Retrieve by request id.
    async def get_by_request_id(self, request_id: str) -> TurnReceipt | None:
        receipt_id = await self.redis.get(self._request_key(request_id))
        return await self.get(str(receipt_id)) if receipt_id else None

    # Retrieve by turn id.
    async def get_by_turn_id(self, turn_id: str) -> TurnReceipt | None:
        receipt_id = await self.redis.get(self._turn_key(turn_id))
        return await self.get(str(receipt_id)) if receipt_id else None

    # Retrieve by message record id.
    async def get_by_message_record_id(
        self, message_record_id: str
    ) -> TurnReceipt | None:
        receipt_id = await self.redis.get(
            self._message_record_key(message_record_id)
        )
        return await self.get(str(receipt_id)) if receipt_id else None

    # Retrieve by telegram message.
    async def get_by_telegram_message(
        self, chat_id: int, message_id: int
    ) -> TurnReceipt | None:
        receipt_id = await self.redis.get(self._telegram_key(chat_id, message_id))
        return await self.get(str(receipt_id)) if receipt_id else None

    async def bind_delivery(
        self,
        request_id: str,
        *,
        chat_id: int,
        output_message_ids: list[int] | tuple[int, ...],
        status: DeliveryStatus,
    ) -> TurnReceipt | None:
        """Idempotently bind Telegram output messages to a persisted receipt."""

        receipt = await self.get_by_request_id(request_id)
        if receipt is None:
            return None
        merged_ids = list(
            dict.fromkeys(
                [
                    *receipt.output_message_ids,
                    *(int(value) for value in output_message_ids),
                ]
            )
        )
        remaining_ttl = max(1, int(receipt.expires_at - time.time()))
        status_rank = {"pending": 0, "failed": 1, "partial": 2, "complete": 3}
        effective_status = max(
            (receipt.delivery_status, status),
            key=lambda value: status_rank[value],
        )
        updated = receipt.model_copy(
            update={
                "delivery_status": effective_status,
                "output_message_ids": merged_ids,
            }
        )
        async with self.redis.pipeline(transaction=True) as pipeline:
            pipeline.set(
                self._receipt_key(receipt.receipt_id),
                updated.model_dump_json(),
                ex=remaining_ttl,
            )
            for message_id in merged_ids:
                pipeline.set(
                    self._telegram_key(chat_id, message_id),
                    receipt.receipt_id,
                    ex=remaining_ttl,
                )
            await pipeline.execute()
        return updated


def build_turn_receipt(
    draft: TurnReceiptDraft,
    *,
    thread_id: str,
    turn_id: str,
    user_message_record_id: str,
    assistant_message_record_id: str,
    ttl_seconds: int,
    created_at: float,
) -> TurnReceipt:
    """Finalize a draft without copying transcript content into the receipt."""

    return TurnReceipt(
        **draft.model_dump(),
        receipt_id=draft.request_id,
        thread_id=thread_id,
        turn_id=turn_id,
        user_message_record_id=user_message_record_id,
        assistant_message_record_id=assistant_message_record_id,
        created_at=created_at,
        expires_at=created_at + ttl_seconds,
    )
