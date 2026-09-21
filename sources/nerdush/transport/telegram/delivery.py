"""Ordered delivery from canonical receipts; remote ambiguity never auto-retries."""

import asyncio
from datetime import datetime, timezone
import logging
import time

from nerdush.contracts.base import digest
from nerdush.contracts.identity import Problem
from nerdush.contracts.persistence import DeliveryPart, DeliveryState
from nerdush.observability.logging import diagnostics
from .intake import destination
from .wire import SendRejected, WirePart, split_text

logger = logging.getLogger(__name__)
_PUBLIC_ATTACHMENT_TYPES = {"answer_file"}


def aggregate(parts):
    states = {p.status for p in parts}
    return ("sent" if states == {"sent"} else "unknown" if "unknown" in states else
            "partial" if "sent" in states else "failed" if "failed" in states else "pending")


def changed(state, index, part, now):
    parts = tuple(part if n == index else p for n, p in enumerate(state.parts))
    return state.model_copy(update={"parts": parts, "status": aggregate(parts), "updated_at": now})


class TelegramDelivery:
    def __init__(self, *, memory, artifacts, api, policy, authorize, clock=lambda: datetime.now(timezone.utc)):
        self.memory, self.artifacts, self.api = memory, artifacts, api
        self.policy, self.authorize, self.clock = policy, authorize, clock

    async def plan(self, record):
        turn, receipt = record.commit.input, record.receipt
        if turn.channel != "telegram":
            raise ValueError("delivery_channel_mismatch")
        destination(turn.delivery_target, self.policy.bot_id)
        wire = [WirePart(text=t) for t in split_text(receipt.canonical.assistant_text)]
        for index, ref in enumerate(receipt.canonical.attachment_refs):
            # Composition receipts are internal integrity evidence. Only artifacts
            # explicitly produced as user-facing files may cross the transport boundary.
            if ref.data_type not in _PUBLIC_ATTACHMENT_TYPES:
                continue
            if ref.scope != turn.scope:
                raise ValueError("delivery_attachment_scope_mismatch")
            value = await self.artifacts.read(turn.scope, ref)
            if value.fingerprint() != ref.content_digest:
                raise ValueError("delivery_attachment_digest_mismatch")
            data = value.encoded.encode("utf-8")
            if len(data) > 50_000_000:
                raise ValueError("telegram_document_exceeds_api_limit")
            wire.append(WirePart(filename=f"attachment-{index + 1}.json", data=data))
        parts = tuple(DeliveryPart(part_id="telegram-part:" + digest([receipt.fingerprint(), n, p.fingerprint()]),
            content_digest=p.fingerprint(), status="pending", attempts=0) for n, p in enumerate(wire))
        state = DeliveryState(turn_id=turn.turn_id, scope=turn.scope, persisted_turn_digest=receipt.fingerprint(),
            delivery_key="telegram-delivery:" + digest([turn.scope.fingerprint(), turn.request_key]), channel="telegram",
            destination=turn.delivery_target, updated_at=self.clock(), status="pending", parts=parts)
        return state, tuple(wire)

    async def run_once(self, scope):
        claim = await self.memory.claim_job(scope, "delivery")
        if claim is None:
            return None
        request_key = claim.payload.unpack()["receipt"]["request_key"]
        record = await self.memory.committed(scope, request_key)
        if record is None or claim.job_id not in record.receipt.outbox_job_ids:
            raise ValueError("delivery_job_binding_mismatch")
        expected, wire = await self.plan(record)
        state = await self.memory.delivery(scope, request_key)
        if state is None:
            state = await self.memory.save_delivery(scope, request_key, expected)
        if (state.destination != expected.destination or state.persisted_turn_digest != expected.persisted_turn_digest
                or tuple((p.part_id, p.content_digest) for p in state.parts) != tuple((p.part_id, p.content_digest) for p in expected.parts)):
            raise ValueError("delivery_plan_changed")
        if any(p.status == "unknown" for p in state.parts):
            logger.warning("TELEGRAM_DELIVERY_BLOCKED status=unknown")
            return state
        policy = diagnostics()
        identity = f" request_key={request_key}" if policy.request_ids else ""
        logger.info("TELEGRAM_DELIVERY_START parts=%s%s", len(state.parts), identity)
        for index, part in enumerate(state.parts):
            if part.status == "sent":
                continue
            # Recheck current channel permission immediately before EACH dispatch.
            if not await self.authorize(record.commit.input):
                raise PermissionError("delivery_access_revoked")
            started = changed(state, index, part.model_copy(update={"status": "unknown", "attempts": part.attempts + 1,
                "problem": Problem(code="telegram_send_in_flight", message="Remote acknowledgement is not yet known.")}), self.clock())
            state = await self.memory.advance_delivery(claim, request_key, started, expected=state.fingerprint(), dispatch=True)
            sent_at = time.perf_counter()
            logger.debug("TELEGRAM_DELIVERY_PART_START index=%s%s", index + 1, identity)
            try:
                ack = await asyncio.wait_for(self.api.send(state.destination, wire[index]), self.policy.request_timeout_seconds)
                if not isinstance(ack, str) or not ack or any(c.isspace() for c in ack):
                    raise ValueError("invalid_telegram_acknowledgement")
                final_part = state.parts[index].model_copy(update={"status": "sent", "remote_ack": ack, "problem": None})
            except SendRejected as error:
                related = () if error.retry_after is None else (f"retry_after:{error.retry_after}",)
                final_part = state.parts[index].model_copy(update={"status": "failed", "problem": Problem(
                    code=f"telegram_rejected_{error.code}", message="Telegram rejected this send.",
                    retryable=error.code == 429, related_ids=related)})
                logger.warning("TELEGRAM_DELIVERY_PART_REJECTED index=%s code=%s%s",
                               index + 1, error.code, identity)
            except asyncio.CancelledError:
                raise  # already durable unknown, including a still-running HTTP thread
            except Exception as error:
                elapsed = (f" duration_seconds={time.perf_counter() - sent_at:.6f}"
                           if policy.timings else "")
                logger.error("TELEGRAM_DELIVERY_PART_UNKNOWN index=%s error_type=%s%s%s",
                    index + 1, type(error).__name__, elapsed, identity,
                    exc_info=policy.exception_tracebacks)
                return state  # no retry, no false failure/acknowledgement
            updated = changed(state, index, final_part, self.clock())
            state = await self.memory.advance_delivery(claim, request_key, updated, expected=state.fingerprint(), dispatch=False)
            elapsed = (f" duration_seconds={time.perf_counter() - sent_at:.6f}"
                       if policy.timings else "")
            logger.info("TELEGRAM_DELIVERY_PART_COMPLETE index=%s status=%s%s%s",
                        index + 1, final_part.status, elapsed, identity)
            if final_part.status == "failed":
                break
        logger.info("TELEGRAM_DELIVERY_COMPLETE status=%s%s", state.status, identity)
        return state

    async def retry_confirmed_failure(self, scope, request_key, *, expected):
        state = await self.memory.delivery(scope, request_key)
        if state is None or state.fingerprint() != expected:
            raise ValueError("delivery_retry_state_changed")
        for part in state.parts:
            for value in (() if part.problem is None else part.problem.related_ids):
                if value.startswith("retry_after:") and (self.clock() - state.updated_at).total_seconds() < int(value.split(":")[1]):
                    raise ValueError("telegram_retry_after_not_elapsed")
        return await self.memory.retry_delivery(scope, request_key, expected=expected)
