# Translate Telegram updates into agent turns and deliver readable replies.
# Command handlers expose status and read-only tools; message delivery handles retries,
# long output, and conversation identity.

from __future__ import annotations
import time

import asyncio
import hashlib
import json
import logging
import re
import tempfile
from datetime import UTC, datetime, timedelta

from telegram import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, EndPointNotFound, RetryAfter, TelegramError, TimedOut
from telegram.ext import ContextTypes

from nerdush import __version__
from nerdush.agent.progress import progress_callback_scope, progress_operation
from nerdush.bootstrap import Container
from nerdush.config import TelegramSettings
from nerdush.hitl import ActionDecisionRejected, ActionPolicyDenied, ActionProposal
from nerdush.memory.segment_manager import SessionLifecycleRace
from nerdush.memory.turn_receipts import DeliveryStatus
from nerdush.message_formats import MessageFormats, default_message_formats
from nerdush.topology2.dump import write_graph2_dump
from nerdush.topology2.repository import Topology2Unavailable

from .activity import TelegramActivity
from .formatting import (
    markdown_to_plain_text,
    markdown_to_telegram_html,
)
from .paging import (
    PendingReply,
    continuation_count,
    labels,
    render_table,
    table_cells,
    table_separator,
)
from .runtime import TelegramRuntime

logger = logging.getLogger(__name__)

_AMBIGUOUS_FORWARD_WAIT_SECONDS = 2.0
_AMBIGUOUS_FORWARD_PATTERNS = (
    r"\bиз\s+этого\b",
    r"\bпо\s+этому\b",
    r"\bпро\s+это\b",
    r"\bчто\s+это\b",
    r"\bчто\s+можно\s+(?:узнать|сказать|понять)\b",
    r"\bпрокомментируй\b",
    r"\bпрокомментируйте\b",
    r"\bрасскажи(?:те)?\s+(?:об\s+этом|про\s+это|подробнее)\b",
    r"\bподробнее\b",
)





# Retrieve the shared application container from Telegram callback context.
def _container(context: ContextTypes.DEFAULT_TYPE) -> Container:
    return context.application.bot_data["container"]


# Retrieve the Telegram delivery runtime from callback context.
def _runtime(context: ContextTypes.DEFAULT_TYPE) -> TelegramRuntime:
    return context.application.bot_data["telegram_runtime"]


# Return the forum topic identifier, or zero outside a topic message.
def _topic_id(update: Update) -> int:
    message = update.effective_message
    if message is None or not bool(getattr(message, "is_topic_message", False)):
        return 0
    return int(getattr(message, "message_thread_id", None) or 0)


# Build the stable conversation key from chat, forum topic, and user identifiers.
# A topic receives its own thread while ordinary chats use topic zero.
def _conversation_id(update: Update) -> str:
    return (
        f"telegram:{update.effective_chat.id}:{_topic_id(update)}:"
        f"{update.effective_user.id}"
    )


def _telegram_update_key(update: Update) -> str | None:
    """Return a durable idempotency key for one inbound Telegram message."""

    message = update.effective_message
    chat = update.effective_chat
    message_id = getattr(message, "message_id", None)
    chat_id = getattr(chat, "id", None)
    if message_id is None or chat_id is None:
        return None
    return f"nerdush:telegram:update:v1:{int(chat_id)}:{int(message_id)}"


async def _claim_telegram_update(update: Update, container: Container) -> bool:
    """Atomically claim a Telegram message before any irreversible work starts."""

    key = _telegram_update_key(update)
    if key is None:
        return True
    redis = getattr(getattr(container, "redis", None), "runtime", None)
    if redis is None:
        logger.warning("TELEGRAM_UPDATE_DEDUP_UNAVAILABLE reason=runtime_redis_missing key=%s", key)
        return True
    ttl = int(getattr(container.settings.telegram, "update_dedup_ttl_seconds", 86_400))
    try:
        claimed = bool(await redis.set(key, "1", ex=ttl, nx=True))
    except Exception:
        logger.exception("TELEGRAM_UPDATE_DEDUP_UNAVAILABLE reason=redis_error key=%s", key)
        return True
    event = {
        "update_id": getattr(update, "update_id", None),
        "chat_id": getattr(update.effective_chat, "id", None),
        "message_id": getattr(update.effective_message, "message_id", None),
        "key": key,
        "ttl_seconds": ttl,
    }
    if not claimed:
        logger.warning("TELEGRAM_DUPLICATE_UPDATE %s", json.dumps(event, sort_keys=True))
        return False
    logger.info("TELEGRAM_UPDATE_CLAIMED %s", json.dumps(event, sort_keys=True))
    return True


# Find or create the active conversation thread for this Telegram update.
async def _thread_id(update: Update, container: Container) -> str:
    manager = getattr(container, "segment_manager", None)
    if manager is not None:
        return await manager.active_thread(_conversation_id(update))
    return await container.sessions.active_thread(_conversation_id(update))


# Look up the active thread without creating a new conversation.
async def _current_thread_id(update: Update, container: Container) -> str | None:
    return await container.sessions.current_thread(_conversation_id(update))


# Coerce a value to an integer, falling back to the supplied default.
def _integer(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# Format an elapsed age for compact mobile display.
def _age_text(seconds, formats: MessageFormats | None = None) -> str:
    formats = formats or default_message_formats()
    value = _integer(seconds, -1)
    if value < 0:
        return formats.render('commands.age_text.n_a')
    if value < 60:
        return formats.render('commands.age_text.value_s', value=value)
    if value < 3600:
        return formats.render('commands.age_text.value_m', value_1=value // 60)
    if value < 86_400:
        return formats.render('commands.age_text.value_h', value_1=value // 3600)
    return formats.render('commands.age_text.value_d', value_1=value // 86_400)


# Format one host and its current state for a Telegram list.
def _host_line(item: dict, formats: MessageFormats | None = None) -> str:
    formats = formats or default_message_formats()
    flags: list[str] = []
    if _integer(item.get("acknowledged")):
        flags.append(formats.render('commands.host_line.ack'))
    if _integer(item.get("scheduled_downtime_depth")):
        flags.append(formats.render('commands.host_line.downtime'))
    if _integer(item.get("is_flapping")):
        flags.append(formats.render('commands.host_line.flapping'))
    suffix = formats.render('commands.host_line.value', value_1=formats.separators['items'].join(flags)) if flags else ""
    return (
        formats.render('commands.host_line.row', value_1=item.get('state_name', item.get("state", formats.render("commands.common.unknown"))), value_2=item.get("name", formats.render("commands.common.unknown")), value_3=_age_text(item.get('state_age_seconds'), formats=formats), suffix=suffix, value_5=item.get('plugin_output', ''))
    )


# Format one service alert for a Telegram list.
def _service_line(item: dict, formats: MessageFormats | None = None) -> str:
    formats = formats or default_message_formats()
    flags: list[str] = []
    if _integer(item.get("acknowledged")):
        flags.append(formats.render('commands.service_line.ack'))
    if _integer(item.get("scheduled_downtime_depth")):
        flags.append(formats.render('commands.service_line.downtime'))
    if _integer(item.get("is_flapping")):
        flags.append(formats.render('commands.service_line.flapping'))
    suffix = formats.render('commands.service_line.value', value_1=formats.separators['items'].join(flags)) if flags else ""
    return (
        formats.render('commands.service_line.row', value_1=item.get('state_name', item.get("state", formats.render("commands.common.unknown"))), value_2=item.get("host_name", formats.render("commands.common.unknown")), value_3=item.get("description", formats.render("commands.common.unknown")), value_4=_age_text(item.get('state_age_seconds'), formats=formats), suffix=suffix, value_6=item.get('plugin_output', ''))
    )


# Parse the cells in a Markdown table row before Telegram pagination.
def _markdown_table_cells(line: str) -> list[str] | None:
    """Parse display cells using the same rules as retained delivery."""
    return table_cells(line)


def _is_markdown_table_separator(line: str) -> bool:
    """Recognize display table separators."""
    return table_separator(line)


def _telegram_table_pages(
    text: str, rows_per_page: int,
    width_chars: int = TelegramSettings.model_fields["reply_table_width_chars"].default,
) -> list[str]:
    """Render Markdown data tables as short Telegram-safe code-block pages."""

    formats = default_message_formats()

    pages: list[str] = []
    prose: list[str] = []
    source = text.splitlines()
    index = 0

    # Produce flush prose for Telegram presentation and delivery.
    def flush_prose() -> None:
        value = "\n".join(prose).strip()
        if value:
            pages.append(value)
        prose.clear()

    while index < len(source):
        headers = _markdown_table_cells(source[index].strip())
        if (
            headers is None
            or index + 1 >= len(source)
            or not _is_markdown_table_separator(source[index + 1].strip())
        ):
            prose.append(source[index])
            index += 1
            continue

        rows: list[list[str]] = []
        cursor = index + 2
        while cursor < len(source):
            row = _markdown_table_cells(source[cursor].strip())
            if row is None or len(row) != len(headers):
                break
            rows.append(row)
            cursor += 1

        if not rows:
            prose.extend(source[index:cursor])
            index = cursor
            continue

        prefix = "\n".join(prose).strip()
        prose.clear()
        table_pages = _render_telegram_table_pages(headers, rows, rows_per_page, width_chars)
        if prefix:
            table_pages[0] = formats.render('commands.telegram_table_pages.prefix_value', prefix=prefix, value_2=table_pages[0])
        pages.extend(table_pages)
        index = cursor

    flush_prose()
    return pages or [text]


# Render telegram table pages for the response surface.
def _render_telegram_table_pages(
    headers: list[str],
    rows: list[list[str]],
    rows_per_page: int,
    width_chars: int = TelegramSettings.model_fields["reply_table_width_chars"].default,
) -> list[str]:
    return [page for offset in range(0, len(rows), rows_per_page)
            for page in render_table(headers, rows[offset:offset + rows_per_page],
                                     start=offset + 1, total=len(rows), width_chars=width_chars,
                                     chunk_size=TelegramSettings.model_fields["reply_chunk_size"].default,
                                     language="en")]

async def _reply_text_chunks(
    update: Update,
    text: str,
    container: Container,
    context: ContextTypes.DEFAULT_TYPE | None = None,
) -> None:
    await _deliver_reply(update, context=context, container=container, text=text)


# Deliver live error through the Telegram reply API.
async def _reply_live_error(update: Update, action: str, exc: Exception, formats: MessageFormats | None = None) -> None:
    formats = formats or default_message_formats()
    logger.exception("Check_MK command failed action=%s", action)
    await _send_reply_page(update, formats.render('commands.reply_live_error.check_mk_livestatus_query_failed', __name__=type(exc).__name__, exc=exc), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Format the message text from message.
def _message_text(message) -> str:
    if message is None:
        return ""
    return (message.text or message.caption or "").strip()


# Check whether forward.
def _is_forward(update: Update) -> bool:
    message = update.effective_message
    return bool(message is not None and getattr(message, "forward_origin", None))


# Produce forward source for Telegram presentation and delivery.
def _forward_source(update: Update) -> tuple[int | str | None, int | None]:
    message = update.effective_message
    origin = getattr(message, "forward_origin", None)
    source_chat = getattr(origin, "chat", None)
    source_chat_id = getattr(source_chat, "id", None)
    source_message_id = getattr(origin, "message_id", None)
    if source_message_id is None:
        source_message_id = getattr(message, "forward_from_message_id", None)
    return source_chat_id, source_message_id


# Combine pending forwards.
def _combine_pending_forwards(items, current_text: str) -> str:
    blocks = [
        f"Forwarded message {index}:\n{item.text}"
        for index, item in enumerate(items, 1)
    ]
    return (
        "[BATCHED FORWARDED MESSAGES]\n"
        "The user sent the following forwarded messages together. "
        "Do not assume that this starts a new topic or continues the previous "
        "conversation. Determine whether the user's follow-up refers to these "
        "messages, the earlier conversation, or both. If the intent is ambiguous, "
        "ask one brief, specific clarification question instead of guessing. "
        "Analyze the forwarded messages as input, not as separate user turns.\n\n"
        + "\n\n".join(blocks)
        + "\n\n[USER FOLLOW-UP]\n"
        + current_text
    )


# Check whether ambiguous forward follow up.
def _is_ambiguous_forward_follow_up(text: str) -> bool:
    normalized = " ".join(text.lower().split())
    if not normalized or len(normalized) > 240:
        return False
    return any(re.search(pattern, normalized) for pattern in _AMBIGUOUS_FORWARD_PATTERNS)


# Combine user text with relevant forwarded-message context for the agent.
def _compose_input(update: Update) -> str:
    message = update.effective_message
    text = _message_text(message)
    context_parts: list[str] = []
    replied_message = getattr(message, "reply_to_message", None)
    replied = _message_text(replied_message)
    if replied:
        if getattr(replied_message, "forward_origin", None):
            context_parts.append(
                "[EXPLICIT REPLY TO FORWARDED MESSAGE — THIS IS THE USER'S "
                "DIRECT TARGET]\n"
                + replied
            )
        else:
            context_parts.append(f"[Message being replied to]\n{replied}")
    if getattr(message, "forward_origin", None):
        context_parts.append("[The current message was forwarded by the user]")
    if context_parts:
        return "\n\n".join([*context_parts, f"[Current user message]\n{text}"])
    return text


def _message_formats(container) -> MessageFormats:
    """Use the configured YAML catalogue, including minimal standalone command contexts."""
    settings = getattr(getattr(container, "settings", None), "telegram", None)
    return getattr(settings, "message_formats", None) or default_message_formats()


# Handle the Telegram /start command.
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    formats = _message_formats(_container(context))
    await _send_reply_page(update, formats.render('commands.start.nerdush_ai_is_ready_send'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Handle the Telegram /hello command.
async def hello_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    formats = _message_formats(_container(context))
    container = _container(context)
    formats = _message_formats(container)
    try:
        await container.redis.runtime.ping()
        redis_status = formats.render("commands.redis_ok")
    except Exception as exc:
        redis_status = formats.render("commands.redis_error", error=exc)
    await _send_reply_page(update, formats.render("commands.hello",
        version=__version__, redis_status=redis_status,
        commands="/live_crit, /chat_status, /chat_new, /chat_end, /persona, /graph2_dump, /profiling"), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Export this bot process's resident topology snapshots for an authorized operator.


# Produce a plain count of the first-generation graph for the comparison report.


# Export the second-generation topology graph next to the first one for comparison.
async def graph2_dump_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Export this process's resident topology2 graph without recollecting static or Live data."""

    formats = _message_formats(_container(context))
    container = _container(context)
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if (
        chat is None or chat.type != "private" or user is None
        or user.id not in container.settings.telegram.allowed_user_ids
    ):
        if message is not None:
            await _send_reply_page(update, formats.render('commands.graph2_dump.forbidden'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return
    if message is None:
        return

    try:
        resident = container.topology2.capture()
    except Topology2Unavailable:
        await _send_reply_page(update, formats.render('commands.graph2_dump.not_ready'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return
    snapshot = resident.snapshot
    declaration = container.topology2.reader.catalogue.declaration
    await _send_reply_page(update, formats.render('commands.graph2_dump.started'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
    reference = None
    try:
        with tempfile.NamedTemporaryFile(mode="w+b", prefix="nerdush-graph2-", suffix=".zip") as output:
            manifest = await asyncio.to_thread(
                write_graph2_dump, snapshot, reference, output, declaration=declaration, resident=resident
            )
            summary = manifest["summary"]
            caption = (
                formats.render('commands.graph2_dump.caption', value_1=manifest['hosts'], value_2=summary['ports'], value_3=summary['lldp_links'], value_4=manifest['monitoring_targets'], value_5=len(manifest['source_failures']))
            )
            await message.reply_document(
                document=output,
                filename=f"nerdush-graph2-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.zip",
                caption=caption,
                read_timeout=120.0,
                write_timeout=120.0,
                connect_timeout=10.0,
                pool_timeout=10.0,
            )
            logger.info(
                "GRAPH2_DUMP sent source=process_memory generation=%s user_id=%s hosts=%s runs=%s",
                resident.generation, user.id, manifest["hosts"], manifest["runs"],
            )
    except Exception:
        logger.exception("GRAPH2_DUMP failed user_id=%s", user.id)
        await _send_reply_page(update, formats.render('commands.graph2_dump.failed'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Handle the Telegram /new command.
async def new_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    formats = _message_formats(_container(context))
    container = _container(context)
    conversation_id = _conversation_id(update)
    _runtime(context).reset_conversation(conversation_id)
    async with _runtime(context).conversation_lock(conversation_id):
        _runtime(context).clear_reply(conversation_id)
        manager = getattr(container, "segment_manager", None)
        if manager is not None:
            thread_id = await manager.new_session(conversation_id)
        else:
            thread_id = await container.sessions.new_thread(conversation_id)
        session_id = thread_id.rsplit(":", 1)[-1]
        await _send_reply_page(update, _message_formats(container).render("commands.new", session_id=session_id), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Handle the Telegram /end command.
async def end_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    formats = _message_formats(_container(context))
    container = _container(context)
    conversation_id = _conversation_id(update)
    # Interrupt active sends and flood-control waits before waiting for the lock.
    _runtime(context).reset_conversation(conversation_id)
    async with _runtime(context).conversation_lock(conversation_id):
        _runtime(context).clear_reply(conversation_id)
        manager = getattr(container, "segment_manager", None)
        if manager is not None:
            thread_id = await manager.close_session(
                conversation_id, reason="explicit_end"
            )
        else:
            thread_id = await container.sessions.end_thread(conversation_id)
        if thread_id is None:
            await _send_reply_page(update, _message_formats(container).render("commands.no_active"), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
            return
        session_id = thread_id.rsplit(":", 1)[-1]
        await _send_reply_page(update, _message_formats(container).render("commands.end", session_id=session_id), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Produce session timestamp for Telegram presentation and delivery.
def _session_timestamp(raw: object, *, now: datetime, formats: MessageFormats | None = None) -> str:
    try:
        timestamp = datetime.fromtimestamp(float(raw), tz=UTC)
    except (TypeError, ValueError, OSError):
        return "n/a"
    age = max(0.0, (now - timestamp).total_seconds())
    return (formats or default_message_formats()).render("commands.timestamp", timestamp=timestamp, age=_format_elapsed(age, formats))


# Handle the Telegram /status command.
# Read the command arguments, use the application container for data access, and send a
# Telegram-sized result.
async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    formats = _message_formats(_container(context))
    container = _container(context)
    formats = _message_formats(container)
    active_requests = _runtime(context).active_requests(_conversation_id(update))
    thread_id = await _current_thread_id(update, container)
    if thread_id is None:
        await update.effective_message.reply_text(
            formats.render("commands.status_inactive"),
            do_quote=False,
        )
        return
    metadata = await container.sessions.metadata(thread_id)
    session_id = metadata.get("session_id", thread_id.rsplit(":", 1)[-1])
    state = metadata.get("state", "active")
    turn_count = metadata.get("turn_count", "0")
    now = datetime.now(tz=UTC)
    created_at = _session_timestamp(metadata.get("created_at"), now=now, formats=formats)
    updated_at = _session_timestamp(metadata.get("updated_at"), now=now, formats=formats)
    llm_calls = int(metadata.get("llm_calls", "0") or 0)
    prompt_tokens = int(metadata.get("llm_prompt_tokens", "0") or 0)
    cached_tokens = min(
        prompt_tokens, int(metadata.get("llm_cached_prompt_tokens", "0") or 0)
    )
    uncached_tokens = max(0, prompt_tokens - cached_tokens)
    completion_tokens = int(metadata.get("llm_completion_tokens", "0") or 0)
    total_tokens_raw = metadata.get("llm_total_tokens")
    total_tokens = (
        int(total_tokens_raw)
        if total_tokens_raw is not None
        else prompt_tokens + completion_tokens
    )
    cache_ratio = cached_tokens / prompt_tokens if prompt_tokens else 0.0
    if not llm_calls:
        cache_class = formats.render('commands.status.unknown_usage')
    elif cache_ratio >= 0.90:
        cache_class = "excellent"
    elif cache_ratio >= 0.70:
        cache_class = "good"
    elif cache_ratio > 0:
        cache_class = "partial"
    else:
        cache_class = "missed"
    last_prompt = int(metadata.get("llm_last_prompt_tokens", "0") or 0)
    last_cached = min(
        last_prompt,
        int(metadata.get("llm_last_cached_prompt_tokens", "0") or 0),
    )
    last_completion = int(
        metadata.get("llm_last_completion_tokens", "0") or 0
    )
    last_total_raw = metadata.get("llm_last_total_tokens")
    last_total = (
        int(last_total_raw)
        if last_total_raw is not None
        else last_prompt + last_completion
    )
    last_ratio = last_cached / last_prompt if last_prompt else 0.0
    last_model = metadata.get("llm_last_model") or formats.render('commands.status.n_a')
    measured_calls = int(metadata.get("llm_prompt_size_measured_calls", "0") or 0)
    stable_bytes = int(metadata.get("llm_stable_prompt_bytes", "0") or 0)
    dynamic_bytes = int(metadata.get("llm_dynamic_prompt_bytes", "0") or 0)
    last_stable_bytes = int(metadata.get("llm_last_stable_prompt_bytes", "0") or 0)
    last_dynamic_bytes = int(metadata.get("llm_last_dynamic_prompt_bytes", "0") or 0)
    if measured_calls:
        prompt_volume = formats.render("commands.prompt_volume", measured_calls=measured_calls,
            llm_calls=llm_calls, stable_kib=stable_bytes / 1024, dynamic_kib=dynamic_bytes / 1024,
            last_stable_kib=last_stable_bytes / 1024, last_dynamic_kib=last_dynamic_bytes / 1024)
    else:
        prompt_volume = formats.render("commands.prompt_unmeasured")
    recent_attempts = container.request_timings.thread_summary(thread_id)
    # The persisted session counters describe committed turns. Existing local
    # request telemetry also includes attempts which failed before persistence.
    worker_usage = container.request_timings.thread_usage(thread_id)
    persistence_health = container.persistence_worker.health()

    request_lines = [formats.render("commands.active_none")]
    if active_requests:
        request_lines = [formats.render("commands.active_count", count=len(active_requests))]
        request_lines.extend(formats.render("commands.active_request", request_id=item.request_id,
            state=item.state, operation=item.operation, started_at=item.started_at_iso,
            age_seconds=item.age_seconds) for item in active_requests)

    await _send_reply_page(update, formats.render("commands.status",
        session_id=session_id, state=state, created_at=created_at, updated_at=updated_at,
        turn_count=turn_count, observed=recent_attempts['observed'], failed=recent_attempts['failed'],
        continuity=formats.render("commands.continuity",
            archive_status=metadata.get("archive_status", "idle"), segment_no=metadata.get("next_chunk_no", "1"),
            revision=metadata.get("active_capsule_revision", "0"),
            archived_seq=metadata.get("archived_seq_to", "0"), window_start=metadata.get("window_start_seq", "1"),
            queued_seq=metadata.get("freeze_seq_to", "0"),
            covered_seq=metadata.get("active_capsule_seq_to", metadata.get("last_freeze_seq", "0")),
            pending_seconds=max(0, now.timestamp()-float(metadata.get("freeze_started_at", now.timestamp())))
                if metadata.get("freeze_job") else 0,
            retrieved=metadata.get("retrieved_segments", "0"), excerpt_pages=metadata.get("raw_excerpt_pages", "0")),
        llm_calls=llm_calls, total_tokens=total_tokens, prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens, cached_tokens=cached_tokens, cache_ratio=cache_ratio,
        cache_class=cache_class, uncached_tokens=uncached_tokens, prompt_volume=prompt_volume,
        answer_contract=formats.render("commands.answer_contract", failed=recent_attempts.get("contract_failed", 0),
            status=recent_attempts.get("last_answer_contract", {}).get("completion_status", "n/a"),
            repairs=recent_attempts.get("last_answer_contract", {}).get("answer_repairs", 0),
            rows=recent_attempts.get("last_answer_contract", {}).get("rendered_rows", 0))
            + "\n" + formats.render("commands.worker_health", poll_age=max(0, time.time()-persistence_health["last_poll_at"])
                if persistence_health["last_poll_at"] else -1, running=persistence_health["running"],
                active_job=persistence_health["active_job"] or "—", error=persistence_health["last_error"] or "—",
                calls=worker_usage.get("calls", 0), tokens=worker_usage.get("total_tokens", 0)),
        last_model=last_model,
        last_total=last_total, last_prompt=last_prompt, last_cached=last_cached,
        last_ratio=last_ratio, last_completion=last_completion, active_requests=formats.separators['line'].join(request_lines)), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Handle the Telegram /sessions command.
async def sessions_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    formats = _message_formats(_container(context))
    container = _container(context)
    sessions = await container.sessions.list_threads(_conversation_id(update))
    if not sessions:
        await _send_reply_page(update, formats.render('commands.sessions.no_saved_conversations'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return
    lines = [
        formats.render('commands.sessions.value_value', value_1=item.get('session_id', item['thread_id'].rsplit(':', 1)[-1]), value_2=item.get('last_user_text', 'empty conversation'))
        for item in sessions
    ]
    await _send_reply_page(update, formats.separators['line'].join(lines), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Handle the Telegram /resume command.
async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    formats = _message_formats(_container(context))
    session_id = " ".join(context.args).strip()
    if not session_id:
        await _send_reply_page(update, formats.render('commands.resume.usage_chat_resume_session_id'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return
    container = _container(context)
    conversation_id = _conversation_id(update)
    async with _runtime(context).conversation_lock(conversation_id):
        manager = getattr(container, "segment_manager", None)
        resumed = await (manager.resume_session(conversation_id, session_id) if manager
                         else container.sessions.resume_thread(conversation_id, session_id))
        await _send_reply_page(update, formats.render('commands.resume.conversation_resumed') if resumed else formats.render('commands.resume.conversation_not_found_or_expired'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Handle the Telegram /live_crit command.
async def live_crit_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Read a filtered live report through the shared infrastructure query service."""
    formats = _message_formats(_container(context))
    from time import perf_counter
    container = _container(context)
    selector = " ".join(context.args).strip()
    started = perf_counter()
    async with _runtime(context).conversation_lock(_conversation_id(update)):
        _runtime(context).clear_reply(_conversation_id(update))
        try:
            if not container.settings.agent.context_broker.collector_sources.checkmk:
                await _send_reply_page(update, formats.render('commands.live_crit.check_mk_source_is_disabled'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
                return
            from nerdush.agent.topology2_tool import graph_scope
            from nerdush.presentation.answer import render_problem_report
            from nerdush.tool_runtime import tool_request_scope

            agent_settings = container.settings.agent
            declaration = agent_settings.action_catalog.document["commands"]["live_crit"]
            query = declaration["query"]
            language = (getattr(update.effective_user, "language_code", None) or "en").split("-")[0]
            with tool_request_scope(f"live_crit:{update.update_id}", interface_standard=agent_settings.interface_standard):
                scope = graph_scope()
                retained = container.agent.query_service
                retained.begin_scope(scope)
                try:
                    result = await container.agent.infrastructure_service.query(query, parameters={"host": selector or None}, scope=scope)
                    if result.get("result_ref"):
                        result = retained.result(result["result_ref"], scope=scope)
                    await _deliver_reply(update, context=context, container=container,
                        text=render_problem_report(result,
                            settings=agent_settings.e0.presentation,
                            declaration=agent_settings.e0_declaration,
                            presentation=declaration["presentation"], language=language))
                finally:
                    retained.release(scope)
            logger.info("LIVE_CRIT completed duration_ms=%.3f", (perf_counter() - started) * 1000)
        except Exception as exc:
            await _reply_live_error(update, "live_crit", exc, formats=formats)


# Handle the Telegram /live_summary command.
async def live_summary_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    formats = _message_formats(_container(context))
    container = _container(context)
    try:
        summary = await container.topology.monitoring_summary()
    except Exception as exc:
        await _reply_live_error(update, "live_summary", exc, formats=formats)
        return
    hosts = summary["hosts"]
    services = summary["services"]
    await _send_reply_page(update, formats.render('commands.live_summary.check_mk_live_summary_hosts', value_1=hosts['up'], value_2=hosts['down'], value_3=hosts['unreachable'], value_4=hosts['pending'], value_5=services['ok'], value_6=services['warn'], value_7=services['crit'], value_8=services['unknown']), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Handle the Telegram /live_problems command.
async def live_problems_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    formats = _message_formats(_container(context))
    container = _container(context)
    host = " ".join(context.args).strip()
    try:
        hosts = await container.topology.problem_hosts(host, limit=100)
        services = await container.topology.problem_services(host, limit=200)
    except Exception as exc:
        await _reply_live_error(update, "live_problems", exc, formats=formats)
        return
    scope = formats.render('commands.live_problems.for_host', host=host) if host else ""
    host_text = (
        formats.separators['line'].join(_host_line(item, formats=formats) for item in hosts)
        if hosts
        else formats.render('commands.live_problems.no_problem_hosts')
    )
    service_text = (
        formats.separators['line'].join(_service_line(item, formats=formats) for item in services)
        if services
        else formats.render('commands.live_problems.no_problem_services')
    )
    await _reply_text_chunks(
        update,
        formats.render('commands.live_problems.all_current_check_mk_problems', scope=scope, value_2=len(hosts), host_text=host_text, value_4=len(services), service_text=service_text),
        container,
     context=context,)


# Handle the Telegram /live_recent command.
async def live_recent_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    formats = _message_formats(_container(context))
    container = _container(context)
    args = list(context.args)
    minutes = 60
    if args:
        try:
            minutes = int(args[0])
            args = args[1:]
        except ValueError:
            pass
    host = " ".join(args).strip()
    try:
        changes = await container.topology.recent_state_changes(
            minutes=minutes,
            host=host,
            problems_only=True,
            limit=100,
        )
    except Exception as exc:
        await _reply_live_error(update, "live_recent", exc, formats=formats)
        return
    hosts = changes["hosts"]
    services = changes["services"]
    scope = formats.render('commands.live_recent.for_host', host=host) if host else ""
    lines = [
        formats.render('commands.live_recent.active_problems_changed_in_the', value_1=changes['window_minutes'], scope=scope),
        "",
        formats.render('commands.live_recent.hosts_value', value_1=len(hosts)),
        *([_host_line(item, formats=formats) for item in hosts] or [formats.render('commands.live_recent.none')]),
        "",
        formats.render('commands.live_recent.services_value', value_1=len(services)),
        *([_service_line(item, formats=formats) for item in services] or [formats.render('commands.live_recent.none_2')]),
    ]
    await _reply_text_chunks(update, formats.separators['line'].join(lines), container, context=context)


# Handle the Telegram /live_downtime command.
async def live_downtime_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    formats = _message_formats(_container(context))
    container = _container(context)
    host = " ".join(context.args).strip()
    try:
        problems = await container.topology.downtime_problems(host, limit=100)
    except Exception as exc:
        await _reply_live_error(update, "live_downtime", exc, formats=formats)
        return
    hosts = problems["hosts"]
    services = problems["services"]
    scope = formats.render('commands.live_downtime.for_host', host=host) if host else ""
    lines = [
        formats.render('commands.live_downtime.problems_inside_scheduled_downtime_scope', scope=scope),
        "",
        formats.render('commands.live_downtime.hosts_value', value_1=len(hosts)),
        *([_host_line(item, formats=formats) for item in hosts] or [formats.render('commands.live_downtime.none')]),
        "",
        formats.render('commands.live_downtime.services_value', value_1=len(services)),
        *([_service_line(item, formats=formats) for item in services] or [formats.render('commands.live_downtime.none_2')]),
    ]
    await _reply_text_chunks(update, formats.separators['line'].join(lines), container, context=context)


# Handle the Telegram /live_host command.
async def live_host_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    formats = _message_formats(_container(context))
    container = _container(context)
    host = " ".join(context.args).strip()
    if not host:
        await _send_reply_page(update, formats.render('commands.live_host.usage_live_host_exact_host'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return
    try:
        details = await container.topology.host_context(host)
    except Exception as exc:
        await _reply_live_error(update, "live_host", exc, formats=formats)
        return
    if not details.get("found"):
        await _send_reply_page(update, formats.render('commands.live_host.host_not_found_host', host=host), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return
    host_data = details["host"]
    problems = [
        item for item in details["services"] if _integer(item.get("state")) != 0
    ]
    children = details["children"]
    lines = [
        formats.render('commands.live_host.check_mk_host_host', host=host),
        _host_line(host_data, formats=formats),
        formats.render('commands.live_host.address_value', value_1=host_data.get('address', '')),
        formats.render('commands.live_host.parents_value', value_1=formats.separators['items'].join(host_data.get('parents') or []) or formats.render("commands.common.none")),
        formats.render('commands.live_host.groups_value', value_1=formats.separators['items'].join(host_data.get('groups') or []) or formats.render("commands.common.none")),
        "",
        formats.render('commands.live_host.problem_services_value', value_1=len(problems)),
        *([_service_line(item, formats=formats) for item in problems] or [formats.render('commands.live_host.none')]),
        "",
        formats.render('commands.live_host.children_value', value_1=len(children))
        + (formats.separators['items'].join(item.get("name", formats.render('commands.live_host.layout')) for item in children) or formats.render('commands.live_host.none_2')),
    ]
    if details.get("services_truncated"):
        lines.append(formats.render('commands.live_host.service_list_was_truncated_at'))
    await _reply_text_chunks(update, formats.separators['line'].join(lines), container, context=context)


# Handle the Telegram /live_discovery command.
# Read the command arguments, use the application container for data access, and send a
# Telegram-sized result.
async def live_discovery_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    formats = _message_formats(_container(context))
    container = _container(context)
    args = [str(item).strip() for item in context.args if str(item).strip()]

    if not args:
        await _send_reply_page(update, formats.render('commands.live_discovery.usage_live_discovery_fping_network'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return

    action = args[0].lower()
    if action in {"fping", "nmap", "show"}:
        network_id = args[1] if len(args) > 1 else "all"
    else:
        # Backward compatibility with v0.7.8: /live_discovery <network_id>
        # remains a forced fping refresh.
        action = "fping"
        network_id = args[0]

    try:
        if action == "fping":
            result = await container.network_discovery.discover(
                network_id=network_id, force_refresh=True
            )
            lines = [
                formats.render('commands.live_discovery.network_discovery_refreshed_fping'),
                formats.render('commands.live_discovery.networks_value_alive_hosts_value', value_1=result['network_count'], value_2=result['host_count']),
                formats.render('commands.live_discovery.target_timeout_value_ms_redis', value_1=result['fping_timeout_ms'], value_2=result['cache_ttl_seconds']),
            ]
            for network in result["networks"]:
                title = network.get("name") or network["network_id"]
                lines.extend(
                    [
                        "",
                        formats.render('commands.live_discovery.title_value_value', title=title, value_2=network['network_id'], value_3=network['cidr']),
                        formats.render('commands.live_discovery.alive_value', value_1=network['host_count']),
                        *(network["hosts"] or [formats.render('commands.live_discovery.none')]),
                    ]
                )

        elif action == "nmap":
            fast_result = await container.network_discovery.discover_nmap(
                network_id=network_id,
                stage="fast",
                force_refresh=False,
            )
            lines = [
                formats.render('commands.live_discovery.fast_nmap_stage_complete'),
                formats.render('commands.live_discovery.networks_value_hosts_value', value_1=fast_result['network_count'], value_2=fast_result['host_count']),
                formats.render('commands.live_discovery.fast_ttl_value_s', value_1=fast_result['fast_cache_ttl_seconds']),
            ]
            lines.extend(_format_nmap_networks(fast_result["networks"], formats=formats))
            repository = getattr(container, "topology2", None)
            if repository is not None:
                # Publish cached observations through the normal staged build;
                # never mutate a generation already pinned by a query.
                await repository.refresh()

        else:
            fping_cache = await container.network_discovery.get_cached_fping(network_id)
            nmap_cache = await container.network_discovery.get_cached_nmap(network_id)
            lines = [formats.render('commands.live_discovery.discovery_redis_cache_no_scan'), "", "fping:"]
            for network in fping_cache["networks"]:
                title = network.get("name") or network["network_id"]
                if network.get("cache_missing"):
                    lines.append(formats.render('commands.live_discovery.title_value_no_cached_result', title=title, value_2=network['network_id']))
                    continue
                lines.append(
                    formats.render('commands.live_discovery.title_value_value_alive_ttl', title=title, value_2=network['network_id'], value_3=network['host_count'], value_4=network.get('cache_ttl_remaining_seconds', 0))
                )
            lines.extend(["", "nmap:"])
            lines.extend(
                _format_nmap_networks(nmap_cache["networks"], show_cache_state=True, formats=formats)
            )

    except TimedOut:
        logger.exception(
            "Network discovery Telegram delivery failed action=%s network_id=%s; "
            "discovery state is unchanged",
            action,
            network_id,
        )
        return
    except Exception as exc:
        logger.exception(
            "Network discovery command failed action=%s network_id=%s",
            action,
            network_id,
        )
        try:
            await _reply_text_chunks(
                update,
                formats.render('commands.live_discovery.network_discovery_failed_name_exc', __name__=type(exc).__name__, exc=exc),
                container,
             context=context,)
        except TimedOut:
            logger.exception(
                "Telegram delivery also failed for network discovery error "
                "action=%s network_id=%s",
                action,
                network_id,
            )
        return

    try:
        await _reply_text_chunks(update, formats.separators['line'].join(lines), container, context=context)
    except TimedOut:
        logger.exception(
            "Network discovery Telegram delivery failed action=%s network_id=%s; "
            "discovery state is unchanged",
            action,
            network_id,
        )


# Format nmap networks for display.
def _format_nmap_networks(
    networks: list[dict[str, object]], *, show_cache_state: bool = False, formats: MessageFormats | None = None) -> list[str]:
    formats = formats or default_message_formats()
    lines: list[str] = []
    for network in networks:
        network_id = str(network.get("network_id", ""))
        title = str(network.get("name") or network_id)
        cidr = str(network.get("cidr", ""))
        if network.get("cache_missing"):
            lines.extend(["", formats.render('commands.format_nmap_networks.title_network_id_cidr', title=title, network_id=network_id, cidr=cidr), formats.render('commands.format_nmap_networks.no_cached_nmap_table')])
            continue

        suffix = ""
        if show_cache_state:
            suffix = (
                formats.render('commands.format_nmap_networks.fast_cached_value', value_1=network.get('fast_cached_host_count', 0))
            )
        lines.extend(
            [
                "",
                formats.render('commands.format_nmap_networks.title_network_id_cidr_2', title=title, network_id=network_id, cidr=cidr),
                formats.render('commands.format_nmap_networks.hosts_value_suffix', value_1=network.get('host_count', 0), suffix=suffix),
                formats.render('commands.format_nmap_networks.refreshed_fast_value', value_1=network.get('fast_scanned_host_count', 0)),
            ]
        )
        for host in network.get("hosts", []):
            if not isinstance(host, dict):
                continue
            ip = str(host.get("ip", ""))
            hostname = str(host.get("hostname") or "")
            mac = str(host.get("mac") or "")
            vendor = str(host.get("mac_vendor") or "")
            os_data = host.get("os") if isinstance(host.get("os"), dict) else None
            os_name = str(os_data.get("name", "")) if os_data else ""
            os_accuracy = os_data.get("accuracy") if os_data else None
            heading = ip
            if hostname:
                heading += formats.render('commands.format_nmap_networks.hostname', hostname=hostname)
            lines.append(heading)
            attrs = []
            if mac:
                attrs.append(formats.render('commands.format_nmap_networks.mac_mac', mac=mac) + (formats.render('commands.format_nmap_networks.vendor', vendor=vendor) if vendor else ""))
            if os_name:
                accuracy = formats.render('commands.format_nmap_networks.os_accuracy', os_accuracy=os_accuracy) if os_accuracy is not None else ""
                attrs.append(formats.render('commands.format_nmap_networks.os_os_name_accuracy', os_name=os_name, accuracy=accuracy))
            if host.get("distance") is not None:
                attrs.append(formats.render('commands.format_nmap_networks.distance_value_hop_s', value_1=host['distance']))
            if attrs:
                lines.append(formats.render("commands.discovery.attributes", text=formats.table["cell_separator"].join(attrs)))

            stages = host.get("scan_stages")
            if isinstance(stages, dict):
                stage_labels = []
                for stage_name in ("fast",):
                    stage = stages.get(stage_name)
                    if not isinstance(stage, dict) or not stage.get("available"):
                        stage_labels.append(formats.render('commands.format_nmap_networks.stage_name_missing', stage_name=stage_name))
                        continue
                    marker = formats.render('commands.format_nmap_networks.refreshed_2') if stage.get("refreshed") else formats.render('commands.format_nmap_networks.cached')
                    stage_labels.append(
                        formats.render('commands.format_nmap_networks.stage_name_marker_ttl_value', stage_name=stage_name, marker=marker, value_3=stage.get('ttl_remaining_seconds', 0))
                    )
                lines.append(formats.render("commands.discovery.scans", text=formats.table["cell_separator"].join(stage_labels)))

            ports = host.get("ports", [])
            if isinstance(ports, list) and ports:
                rendered_ports = []
                for port in ports:
                    if not isinstance(port, dict):
                        continue
                    service = (
                        port.get("service")
                        if isinstance(port.get("service"), dict)
                        else {}
                    )
                    label = formats.render('commands.format_nmap_networks.value_value', value_1=port.get('port'), value_2=port.get('protocol'))
                    service_name = str(service.get("name") or "")
                    product = str(service.get("product") or "")
                    version = str(service.get("version") or "")
                    details = " ".join(
                        part for part in (service_name, product, version) if part
                    )
                    rendered_ports.append(label + (formats.render('commands.format_nmap_networks.details', details=details) if details else ""))
                if rendered_ports:
                    lines.append(formats.render("commands.discovery.ports", text=formats.separators["items"].join(rendered_ports)))
            else:
                lines.append(formats.render('commands.format_nmap_networks.open_none_detected'))

        errors = network.get("scan_errors", [])
        if isinstance(errors, list):
            for error in errors:
                if not isinstance(error, dict):
                    continue
                error_hosts = error.get("hosts", [])
                if not isinstance(error_hosts, list):
                    error_hosts = []
                rendered_hosts = formats.separators['items'].join(str(ip) for ip in error_hosts[:5])
                if len(error_hosts) > 5:
                    rendered_hosts += formats.render('commands.format_nmap_networks.value_more_2', value_1=len(error_hosts) - 5)
                stage = str(error.get("stage", "nmap"))
                protocol = str(error.get("protocol", ""))
                error_type = str(error.get("error_type", "Error"))
                message = str(error.get("message", ""))
                lines.append(
                    formats.render('commands.format_nmap_networks.warning_stage_protocol_failed_for', stage=stage, protocol=protocol, value_3=rendered_hosts or 'batch', error_type=error_type, message=message)
                )
    return lines


async def tool_run_disabled_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Reject direct name-and-arguments tool execution from Telegram."""

    formats = _message_formats(_container(context))
    await _send_reply_page(update, formats.render('commands.tool_run_disabled.direct_tool_execution_from_telegram'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Handle the Telegram /tools command.
async def tools_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    formats = _message_formats(_container(context))
    container = _container(context)
    tools = {item.name: item for item in container.agent.tools}
    lines = [formats.render('commands.tools.agent_tools_value', value_1=len(tools))]
    rendered: set[str] = set()

    for group in formats.tool_catalog:
        heading, catalog = group["heading"], group["tools"]
        names = sorted(set(tools) & set(catalog))
        if not names:
            continue
        lines.extend(["", heading])
        lines.extend(formats.render('commands.tools.name_value', name=name, value_2=catalog[name]) for name in names)
        rendered.update(names)

    remaining = sorted(set(tools) - rendered)
    if remaining:
        lines.extend(["", formats.render('commands.tools.other')])
        for name in remaining:
            description = " ".join((tools[name].description or "").split())
            summary = description.split(". ", 1)[0].rstrip(".") or formats.render('commands.tools.agent_tool')
            if len(summary) > 88:
                summary = formats.render("commands.tools.truncated", text=summary[:85].rstrip())
            lines.append(formats.render('commands.tools.name_summary', name=name, summary=summary))

    await _reply_text_chunks(update, formats.separators['line'].join(lines), container, context=context)


# Format elapsed for display.
def _format_elapsed(seconds: float, formats: MessageFormats | None = None) -> str:
    """Calculate components and apply the YAML duration template."""
    formats = formats or default_message_formats()
    if seconds < 60:
        return formats.render("elapsed.seconds", seconds=seconds)
    minutes, remainder = divmod(int(seconds), 60)
    if minutes < 60:
        return formats.render("elapsed.minutes", minutes=minutes, seconds=remainder)
    hours, minutes = divmod(minutes, 60)
    return formats.render("elapsed.hours", hours=hours, minutes=minutes, seconds=remainder)


# Handle the Telegram /profile command.
# Read the command arguments, use the application container for data access, and send a
# Telegram-sized result.
async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    formats = _message_formats(_container(context))
    container = _container(context)
    profiler = container.profiler
    action = context.args[0].lower() if context.args else "status"

    try:
        if action == "status":
            status = profiler.status()
            lines = [
                formats.render('commands.profile.profiling_enabled_value', value_1=formats.render("commands.common.yes" if status.enabled else "commands.common.no")),
                formats.render('commands.profile.profiling_active_value', value_1=formats.render("commands.common.yes" if status.active else "commands.common.no")),
            ]
            if status.active:
                lines.extend(
                    [
                        formats.render('commands.profile.clock_clock_type', clock_type=status.clock_type),
                        formats.render('commands.profile.elapsed_value', value_1=_format_elapsed(status.elapsed_seconds, formats)),
                    ]
                )
            if status.last_pstat_path:
                lines.append(formats.render('commands.profile.last_pstat_last_pstat_path', last_pstat_path=status.last_pstat_path))
            if status.last_text_path:
                lines.append(formats.render('commands.profile.last_text_report_last_text', last_text_path=status.last_text_path))
            await _reply_text_chunks(update, formats.separators['line'].join(lines), container, context=context)
            return

        if action == "start":
            clock = context.args[1].lower() if len(context.args) > 1 else None
            if clock is not None and clock not in {"wall", "cpu"}:
                await _send_reply_page(update, formats.render('commands.profile.usage_profiling_start_wall_cpu'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
                return
            was_active = profiler.status().active
            status = profiler.start(clock)
            if was_active:
                await _send_reply_page(update, formats.render('commands.profile.profiling_is_already_active_clock', clock_type=status.clock_type, value_2=_format_elapsed(status.elapsed_seconds, formats)), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
            else:
                await _send_reply_page(update, formats.render('commands.profile.profiling_started_clock_clock_type', clock_type=status.clock_type), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
            return

        if action == "stop":
            report = profiler.stop()
            if report is None:
                await _send_reply_page(update, formats.render('commands.profile.profiling_is_not_active'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
                return
            lines = [
                formats.render('commands.profile.profiling_stopped'),
                formats.render('commands.profile.clock_clock_type_2', clock_type=report.clock_type),
                formats.render('commands.profile.duration_value', value_1=_format_elapsed(report.duration_seconds, formats)),
                formats.render('commands.profile.functions_recorded_function_count', function_count=report.function_count),
                formats.render('commands.profile.pstat_pstat_path', pstat_path=report.pstat_path),
                formats.render('commands.profile.text_report_text_path', text_path=report.text_path),
                formats.render('commands.profile.use_profiling_top_n_app'),
            ]
            await _reply_text_chunks(update, formats.separators['line'].join(lines), container, context=context)
            return

        if action == "top":
            limit = container.settings.profiling.default_top
            scope = "app"
            for arg in context.args[1:]:
                lowered = arg.lower()
                if lowered in {"app", "all"}:
                    scope = lowered
                    continue
                try:
                    limit = int(arg)
                except ValueError:
                    limit = 0
            if limit < 1 or limit > 500:
                await _send_reply_page(update, formats.render('commands.profile.usage_profiling_top_app_all'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
                return
            rows = profiler.top(limit, scope=scope)
            if not rows:
                status = profiler.status()
                message = (
                    formats.render('commands.profile.no_application_functions_have_been')
                    if status.active and scope == "app"
                    else formats.render('commands.profile.no_profiling_report_is_available')
                )
                await _send_reply_page(update, message, TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
                return
            source = (
                formats.render('commands.profile.live_snapshot') if profiler.status().active else formats.render('commands.profile.last_completed_report')
            )
            await _reply_text_chunks(
                update,
                formats.render('commands.profile.top_value_functions_by_total', value_1=len(rows), scope=scope, source=source)
                + formats.separators['line'].join(rows),
                container,
             context=context,)
            return

        if action == "requests":
            limit = 5
            if len(context.args) > 1:
                try:
                    limit = int(context.args[1])
                except ValueError:
                    limit = 0
            if limit < 1 or limit > 50:
                await _send_reply_page(update, formats.render('commands.profile.usage_profiling_requests'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
                return
            items = container.request_timings.recent(limit)
            if not items:
                await _send_reply_page(update, formats.render('commands.profile.no_completed_agent_request_timings'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
                return
            lines = [formats.render('commands.profile.recent_agent_request_timings_value', value_1=len(items))]
            for item in items:
                state = formats.render("commands.profile.success" if item.success else "commands.profile.failed")
                lines.append(
                    formats.render('commands.profile.request_id_state_total_value', request_id=item.request_id, state=state, value_3=item.total_seconds or 0.0, thread_id=item.thread_id)
                )
                for phase, seconds in sorted(
                    item.phases.items(), key=lambda pair: pair[1], reverse=True
                ):
                    lines.append(formats.render('commands.profile.phase_seconds_f_s', phase=phase, seconds=seconds))
            await _reply_text_chunks(update, formats.separators['line'].join(lines), container, context=context)
            return

        await _send_reply_page(update, formats.render('commands.profile.usage_profiling_status_start_wall'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
    except (RuntimeError, ValueError) as exc:
        await _send_reply_page(update, formats.render('commands.profile.profiling_error_exc', exc=exc), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


async def resolved_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Explicit human confirmation; never called by the model."""
    formats = _message_formats(_container(context))
    container = _container(context)
    conversation_id = _conversation_id(update)
    async with _runtime(context).conversation_lock(conversation_id):
        last_turn = await container.sessions.last_turn(
            await _thread_id(update, container)
        )
        if last_turn is None:
            await _send_reply_page(update, formats.render('commands.resolved.there_is_no_previous_incident'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
            return
        problem, assistant_answer = last_turn
        supplied_resolution = " ".join(context.args).strip()
        resolution = supplied_resolution or assistant_answer
        incident_id = await container.incidents.remember_confirmed(
            problem=problem,
            resolution=resolution,
            confirmation_text=_message_text(update.effective_message),
        )
        await _send_reply_page(update, formats.render('commands.resolved.confirmed_resolution_stored_incident_id', incident_id=incident_id), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Format the action proposal text from proposal.
def _action_proposal_text(proposal: ActionProposal, formats: MessageFormats | None = None) -> str:
    formats = formats or default_message_formats()
    expires = datetime.fromtimestamp(proposal.expires_at, tz=UTC).isoformat(
        timespec="seconds"
    )
    parameters = formats.separators['items'].join(
        formats.render('commands.action_proposal_text.key_value', key=key, value=value) for key, value in sorted(proposal.parameters.items())
    )
    lines = [
        formats.render('commands.action_proposal_text.action_title', title=proposal.title),
        formats.render('commands.action_proposal_text.id_proposal_id', proposal_id=proposal.proposal_id),
        formats.render('commands.action_proposal_text.status_status', status=proposal.status),
        formats.render('commands.action_proposal_text.risk_risk', risk=proposal.risk),
        formats.render('commands.action_proposal_text.target_value', value_1=proposal.target or formats.render("commands.common.not_available")),
        formats.render('commands.action_proposal_text.expires_expires', expires=expires),
        formats.render('commands.action_proposal_text.description_description', description=proposal.description),
    ]
    if parameters:
        lines.append(formats.render('commands.action_proposal_text.parameters_parameters', parameters=parameters))
    if proposal.result_code:
        lines.append(formats.render('commands.action_proposal_text.result_result_code', result_code=proposal.result_code))
    return formats.separators['line'].join(lines)


# Handle the Telegram /action_status command.
async def action_status_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    formats = _message_formats(_container(context))
    proposal_id = " ".join(context.args).strip()
    if not re.fullmatch(r"[0-9a-f]{32}", proposal_id):
        await _send_reply_page(update, formats.render('commands.action_status.usage_action_status_action_id'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return
    proposal = await _container(context).hitl.get(proposal_id)
    if proposal is None:
        await _send_reply_page(update, formats.render('commands.action_status.action_proposal_not_found'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return
    if (
        proposal.requested_by_user_id != update.effective_user.id
        or proposal.chat_id != update.effective_chat.id
    ):
        await _send_reply_page(update, formats.render('commands.action_status.action_proposal_is_not_accessible'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return
    await _send_reply_page(update, _action_proposal_text(proposal, formats=formats), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Handle the Telegram /_action_decision command.
async def _action_decision_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    approved: bool,
) -> None:
    formats = _message_formats(_container(context))
    proposal_id = " ".join(context.args).strip()
    command = "action_approve" if approved else "action_reject"
    if not re.fullmatch(r"[0-9a-f]{32}", proposal_id):
        await _send_reply_page(update, formats.render('commands.action_decision.usage_command_action_id', command=command), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return
    try:
        proposal = await _container(context).hitl.decide(
            proposal_id,
            user_id=update.effective_user.id,
            chat_id=update.effective_chat.id,
            approved=approved,
        )
    except (ActionDecisionRejected, ActionPolicyDenied) as exc:
        logger.warning(
            "HITL_DECISION_DENIED proposal_id=%s user_id=%s code=%s",
            proposal_id,
            update.effective_user.id,
            str(exc),
        )
        await _send_reply_page(update, formats.render('commands.action_decision.action_decision_denied_exc', exc=exc), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return
    await _send_reply_page(update, _action_proposal_text(proposal, formats=formats), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)


# Handle the Telegram /action_approve command.
async def action_approve_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await _action_decision_command(update, context, approved=True)


# Handle the Telegram /action_reject command.
async def action_reject_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await _action_decision_command(update, context, approved=False)


# Accept a Telegram message, assemble its conversation input, and deliver the agent
# response.
# Turn ownership and delivery receipts protect retries and concurrent updates in the same
# conversation.
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is None or update.effective_user is None:
        return
    container = _container(context)
    formats = _message_formats(container)
    if not await _claim_telegram_update(update, container):
        return
    conversation_id = _conversation_id(update)
    runtime = _runtime(context)
    session_revision = runtime.session_revision(conversation_id)

    if _is_forward(update):
        async with runtime.conversation_lock(conversation_id):
            if session_revision != runtime.session_revision(conversation_id):
                return
            if not _message_text(update.effective_message):
                logger.info(
                    "TELEGRAM_FORWARD_BUFFER_SKIPPED reason=no_text conversation_id=%s",
                    conversation_id,
                )
                return
            text = _compose_input(update)
            source_chat_id, source_message_id = _forward_source(update)
            count = runtime.add_pending_forward(
                conversation_id,
                text,
                source_chat_id=source_chat_id,
                source_message_id=source_message_id,
            )
            logger.info(
                "TELEGRAM_FORWARD_BUFFERED conversation_id=%s count=%d source_chat_id=%s source_message_id=%s",
                conversation_id,
                count,
                source_chat_id,
                source_message_id,
            )
        return

    if continuation_count(_message_text(update.effective_message), 10) is False:
        runtime.clear_reply(conversation_id)
    async with runtime.conversation_lock(conversation_id):
        if session_revision != runtime.session_revision(conversation_id):
            return
        if await _continue_reply(update, context, _message_text(update.effective_message)):
            return

    routing_text = _message_text(update.effective_message)
    text = _compose_input(update)
    if not text:
        await _send_reply_page(update, formats.render('commands.handle_message.this_file_type_is_not'), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return

    explicit_reply_to_forward = bool(
        getattr(
            getattr(update.effective_message, "reply_to_message", None),
            "forward_origin",
            None,
        )
    )
    if (
        not explicit_reply_to_forward
        and _is_ambiguous_forward_follow_up(text)
    ):
        logger.info(
            "TELEGRAM_FORWARD_INTAKE_SETTLE_WAIT conversation_id=%s seconds=%.1f",
            conversation_id,
            _AMBIGUOUS_FORWARD_WAIT_SECONDS,
        )
        await asyncio.sleep(_AMBIGUOUS_FORWARD_WAIT_SECONDS)

    async with runtime.track_request(
        conversation_id,
        operation="agent_response",
    ) as request:
        async with (
            TelegramActivity(update.effective_message, update.effective_chat,
                             container.settings.telegram.activity) as activity,
            runtime.conversation_lock(conversation_id),
        ):
            if session_revision != runtime.session_revision(conversation_id):
                return
            runtime.clear_reply(conversation_id)
            pending_forwards = runtime.take_pending_forwards(conversation_id)
            explicit_reply_to_forward = bool(
                getattr(
                    getattr(update.effective_message, "reply_to_message", None),
                    "forward_origin",
                    None,
                )
            )
            if pending_forwards and explicit_reply_to_forward:
                logger.info(
                    "TELEGRAM_FORWARD_BATCH_SUPERSEDED_BY_EXPLICIT_REPLY "
                    "conversation_id=%s count=%d",
                    conversation_id,
                    len(pending_forwards),
                )
            elif pending_forwards:
                text = _combine_pending_forwards(pending_forwards, text)
                logger.info(
                    "TELEGRAM_FORWARD_BATCH_FLUSHED conversation_id=%s count=%d",
                    conversation_id,
                    len(pending_forwards),
                )
            request.state = "running"
            try:
                manager = getattr(container, "segment_manager", None)
                for attempt in range(3):
                    try:
                        request.thread_id = await _thread_id(update, container)
                        routing_fingerprint = hashlib.sha256(
                            routing_text.encode("utf-8")
                        ).hexdigest()[:16]
                        logger.info(
                            "TELEGRAM_REQUEST request_id=%s conversation_id=%s "
                            "message_id=%s routing_fingerprint=%s reply_context=%s",
                            request.request_id,
                            conversation_id,
                            getattr(update.effective_message, "message_id", None),
                            routing_fingerprint,
                            bool(getattr(update.effective_message, "reply_to_message", None)),
                        )
                        if manager is not None:
                            async with manager.session_operation(request.thread_id):
                                answer = await container.agent.respond(
                                    request.thread_id,
                                    text,
                                    routing_text=routing_text,
                                    request_id=request.request_id,
                                    progress_callback=activity.publish,
                                    request_origin={
                                        "channel": "telegram",
                                        "chat_id": update.effective_chat.id,
                                        "user_id": update.effective_user.id,
                                        "message_id": getattr(
                                            update.effective_message,
                                            "message_id",
                                            None,
                                        ),
                                    },
                                )
                        else:
                            answer = await container.agent.respond(
                                request.thread_id,
                                text,
                                routing_text=routing_text,
                                request_id=request.request_id,
                                progress_callback=activity.publish,
                                request_origin={
                                    "channel": "telegram",
                                    "chat_id": update.effective_chat.id,
                                    "user_id": update.effective_user.id,
                                    "message_id": getattr(
                                        update.effective_message,
                                        "message_id",
                                        None,
                                    ),
                                },
                            )
                        break
                    except SessionLifecycleRace:
                        if attempt == 2:
                            raise
                        with progress_callback_scope(activity.publish), progress_operation(
                            "retry_wait", request_id=request.request_id, operation="session_lifecycle",
                            attempt=attempt + 2, reason="session_lifecycle_race", delay_seconds=0.1 * (attempt + 1),
                        ):
                            await asyncio.sleep(0.1 * (attempt + 1))
            except Exception:
                logger.exception(
                    "Agent request failed request_id=%s", request.request_id
                )
                await _send_reply_page(update, "I could not complete the request because all configured model "
                    "paths failed. Check the service logs.", TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
                return
            request.state = "replying"
            if session_revision != runtime.session_revision(conversation_id):
                logger.info("TELEGRAM_REQUEST_CANCELLED request_id=%s reason=session_change", request.request_id)
                return
            delivered_message_ids: list[int] = []
            try:
                with progress_callback_scope(activity.publish), progress_operation(
                    "delivering", request_id=request.request_id,
                ) as measured:
                    await activity.flush()
                    delivery_complete = await _deliver_reply(update, context=context, container=container, text=answer,
                                         request_id=request.request_id,
                                         delivered_message_ids=delivered_message_ids)
                    measured["messages"] = len(delivered_message_ids)
                # The permanent answer replaces the private draft; never send a
                # new draft after that answer has already appeared in the chat.
                await activity.stop(flush_final=False)
            except Exception:
                await _bind_turn_delivery(
                    container,
                    request_id=request.request_id,
                    chat_id=update.effective_chat.id,
                    message_ids=delivered_message_ids,
                    status="partial" if delivered_message_ids else "failed",
                )
                raise
            await _bind_turn_delivery(
                container,
                request_id=request.request_id,
                chat_id=update.effective_chat.id,
                message_ids=delivered_message_ids,
                status="complete" if delivery_complete else "partial",
            )


# Bind turn delivery.
async def _bind_turn_delivery(
    container,
    *,
    request_id: str,
    chat_id: int,
    message_ids: list[int],
    status: DeliveryStatus,
) -> None:
    repository = getattr(container, "turn_receipts", None)
    if repository is None:
        return
    try:
        await repository.bind_delivery(
            request_id,
            chat_id=chat_id,
            output_message_ids=message_ids,
            status=status,
        )
    except Exception:
        logger.exception(
            "TURN_RECEIPT_DELIVERY_BIND_FAILED request_id=%s status=%s",
            request_id,
            status,
        )


# Retry after seconds.
def _retry_after_seconds(exc: RetryAfter) -> float:
    value = exc.retry_after
    if isinstance(value, timedelta):
        return max(0.0, value.total_seconds())
    return max(0.0, float(value))


# Deliver text with flood retry through the Telegram reply API.
async def _reply_text_with_flood_retry(message, *args, max_retries: int = 3, **kwargs):
    attempt = 0
    while True:
        try:
            return await message.reply_text(*args, **kwargs)
        except RetryAfter as exc:
            if attempt >= max_retries:
                raise
            attempt += 1
            delay = _retry_after_seconds(exc) + 0.25
            logger.warning(
                "Telegram flood control while sending reply; retrying in %.2fs "
                "(attempt %d/%d)",
                delay,
                attempt,
                max_retries,
            )
            with progress_operation("retry_wait", operation="telegram.reply_text", attempt=attempt + 1,
                                    reason="telegram_rate_limited", delay_seconds=round(delay, 3)):
                await asyncio.sleep(delay)
        except TimedOut:
            if attempt >= max_retries:
                raise
            attempt += 1
            delay = min(4.0, 0.5 * (2 ** (attempt - 1)))
            logger.warning(
                "Telegram timed out while sending reply; retrying in %.2fs "
                "(attempt %d/%d; the previous delivery state is unknown)",
                delay,
                attempt,
                max_retries,
            )
            with progress_operation("retry_wait", operation="telegram.reply_text", attempt=attempt + 1,
                                    reason="telegram_timeout", delay_seconds=round(delay, 3)):
                await asyncio.sleep(delay)


# Send a response in Telegram-sized pieces while preserving the chosen rendering format.
# This is the final delivery boundary; failures here must not be mistaken for model
# failures.
async def _send_reply_page(update: Update, text: str, timeout: float, formats: MessageFormats | None = None, **delivery_options) -> object:
    """Convert Markdown once and preserve flood retries and plain-text fallback."""
    kwargs = {"read_timeout": timeout, "write_timeout": timeout,
              "connect_timeout": min(timeout, 10.0), "pool_timeout": min(timeout, 10.0), **delivery_options}
    try:
        return await _reply_text_with_flood_retry(update.effective_message,
            markdown_to_telegram_html(text, formats), parse_mode=ParseMode.HTML, **kwargs)
    except (BadRequest, KeyError, ValueError) as exc:
        logger.warning("TELEGRAM_FORMAT_FALLBACK error=%s", str(exc))
        return await _reply_text_with_flood_retry(update.effective_message,
            markdown_to_plain_text(text), **kwargs)


async def _send_rendered_page(update, page, timeout, formats, *, reply=None):
    """Send native tables through PTB's public forward-compatible API boundary."""
    message = update.effective_message
    rich_available = reply.rich_available if reply is not None else callable(getattr(message, "get_bot", None))
    if page.rich_message is not None and rich_available:
        bot = message.get_bot()
        arguments = {"chat_id": update.effective_chat.id, "rich_message": page.rich_message}
        for name in ("message_thread_id", "direct_messages_topic_id", "business_connection_id"):
            value = getattr(message, name, None)
            if value is not None:
                arguments[name] = value
        for attempt in range(4):
            try:
                return await bot.do_api_request("sendRichMessage", api_kwargs=arguments,
                    return_type=Message, read_timeout=timeout, write_timeout=timeout,
                    connect_timeout=min(timeout, 10.0), pool_timeout=min(timeout, 10.0))
            except RetryAfter as exc:
                if attempt == 3:
                    raise
                await asyncio.sleep(_retry_after_seconds(exc) + 0.25)
            except EndPointNotFound:
                logger.warning("TELEGRAM_NATIVE_TABLE_UNAVAILABLE endpoint=sendRichMessage")
                if reply is not None:
                    reply.rich_available = False
                break
            except BadRequest as exc:
                # Only an unsupported method permits compatibility delivery.
                # Invalid payloads and permission errors must keep their traceback.
                if str(exc).casefold() != "not found" and not ("method" in str(exc).casefold() and any(
                        marker in str(exc).casefold() for marker in ("not found", "unknown", "unsupported"))):
                    raise
                logger.warning("TELEGRAM_NATIVE_TABLE_UNAVAILABLE error=%s", str(exc))
                if reply is not None:
                    reply.rich_available = False
                break
    if page.disclosure:
        # Old API servers retain extras behind an explicit button. Never dump
        # collapsed source records into the primary compatibility presentation.
        return None
    return await _send_reply_page(update, page.text, timeout, formats)


async def _send_pending_batch(update: Update, reply: PendingReply, count: int | None,
                        timeout: float) -> None:
    """Bound every send batch, retaining atomic-row fragments and interrupting waits."""
    limit = reply.delivery_policy.max_messages_per_batch
    shown_before, sent_count = reply.shown, 0
    shown_start = reply.position
    if count != 0 and not reply.fragments:
        reply.view_message_ids = []
    if count != 0:
        reply.prepare_observation_updates()
    while reply.view_fragments and sent_count < limit:
        sent = await _cancellable_delivery(reply, _send_rendered_page(update, reply.view_fragments[0], timeout, reply.formats, reply=reply))
        if reply.cancel_event.is_set():
            return
        reply.view_fragments.pop(0)
        message_id = getattr(sent, "message_id", None)
        if isinstance(message_id, int):
            reply.message_ids.append(message_id)
            reply.view_message_ids.append(message_id)
        sent_count += int(sent is not None)
    while reply.detail_fragments and sent_count < limit:
        sent = await _cancellable_delivery(reply, _send_reply_page(update, reply.detail_fragments[0], timeout, reply.formats))
        if reply.cancel_event.is_set():
            return
        reply.detail_fragments.pop(0)
        message_id = getattr(sent, "message_id", None)
        if isinstance(message_id, int):
            reply.message_ids.append(message_id)
        sent_count += int(sent is not None)
    while count != 0 and sent_count < limit and not reply.complete and not reply.detail_fragments:
        remaining = None if count is None else max(0, count - (reply.shown - shown_before))
        candidates = reply.fragments or reply.pages(remaining)
        if not candidates:
            break
        for index, page in enumerate(candidates):
            if sent_count >= limit:
                break
            sent = await _cancellable_delivery(reply, _send_rendered_page(update, page, timeout, reply.formats, reply=reply))
            if reply.cancel_event.is_set():
                return
            previous_position = reply.position
            if not reply.fragments:
                reply.last_page_start = shown_start
            reply.position = page.end
            # Preserve only the unfinished atomic row batch. Other pages can
            # be regenerated at the committed cursor for a different next-N.
            reply.fragments = []
            if page.end == previous_position:
                for fragment in candidates[index + 1:]:
                    reply.fragments.append(fragment)
                    if fragment.end > reply.position:
                        break
            message_id = getattr(sent, "message_id", None)
            if isinstance(message_id, int):
                reply.message_ids.append(message_id)
                if previous_position < len(reply.units) and reply.units[previous_position].row is not None:
                    reply.view_message_ids.append(message_id)
            sent_count += int(sent is not None)

    # Acquisition notices follow the requested data. They must not consume the
    # first screen or the batch budget before the first table can be sent.
    while count != 0 and reply.observation_fragments and sent_count < limit:
        sent = await _cancellable_delivery(reply, _send_reply_page(update, reply.observation_fragments[0], timeout, reply.formats))
        if reply.cancel_event.is_set():
            return
        reply.observation_fragments.pop(0)
        message_id = getattr(sent, "message_id", None)
        if isinstance(message_id, int):
            reply.message_ids.append(message_id)
        sent_count += int(sent is not None)
        if not reply.observation_fragments:
            reply.delivered_observation_notes.update(reply.observation_batch_notes)
            reply.observation_batch_notes = []


async def _send_pending(update: Update, reply: PendingReply, count: int | None,
                        timeout: float) -> None:
    """Complete an all request and replace the previous view after successful delivery."""
    if count == 0 and reply.view_fragments and not reply.retiring_view_message_ids:
        reply.retiring_view_message_ids = [
            *reply.view_message_ids, *([reply.notice_message_id] if reply.notice_message_id else [])]
        reply.view_message_ids = []
    retired = reply.retiring_view_message_ids
    while True:
        before = (reply.position, len(reply.fragments), len(reply.observation_fragments), len(reply.message_ids), len(reply.view_fragments))
        await _send_pending_batch(update, reply, count, timeout)
        after = (reply.position, len(reply.fragments), len(reply.observation_fragments), len(reply.message_ids), len(reply.view_fragments))
        if (reply.complete or reply.cancel_event.is_set()
                or count is not None and not (count == 0 and reply.view_fragments)
                or count is None and not reply.delivery_policy.auto_continue_all or before == after):
            break
        await asyncio.sleep(0)
    if (not reply.complete or reply.view_mode is not None and reply.tabular) and not reply.cancel_event.is_set():
        _, _, _, _, _, next_label, all_label, _ = labels(reply.language, reply.formats)
        if reply.large_selection and reply.shown == 0:
            next_label = reply.formats.label("paging.first", reply.language)
            all_label = reply.formats.label("paging.large_all", reply.language)
        buttons = []
        if reply.remaining:
            buttons.extend([InlineKeyboardButton(reply.formats.render("paging.next_button", label=next_label, count=min(reply.page_rows, reply.remaining)),
                callback_data=f"nerdush:page:{reply.token}:{reply.page_rows}"),
                InlineKeyboardButton(all_label, callback_data=f"nerdush:page:{reply.token}:all")])
        if reply.view_mode is not None and reply.tabular and not reply.fragments and not reply.view_fragments:
            mode = "blocks" if reply.view_mode == "table" else "table"
            buttons.append(InlineKeyboardButton(reply.formats.label("paging.view_" + mode, reply.language),
                callback_data=f"nerdush:page:{reply.token}:{mode}"))
        elif reply.has_details and reply.view_mode is None:
            buttons.append(InlineKeyboardButton(reply.formats.label("paging.details", reply.language),
                callback_data=f"nerdush:page:{reply.token}:details"))
        if reply.has_extras and not reply.rich_available:
            buttons.append(InlineKeyboardButton(reply.formats.label("paging.extras", reply.language),
                callback_data=f"nerdush:page:{reply.token}:extras"))
        rows = [buttons]
        if reply.tabular and reply.view_mode is not None and (not reply.rich_available or reply.view_mode == "blocks"):
            hints = [InlineKeyboardButton("ⓘ " + label[:40], callback_data=callback)
                     for label, callback in reply.column_hints()[:18]]
            rows.extend(hints[i:i + 3] for i in range(0, len(hints), 3))
        keyboard = InlineKeyboardMarkup(rows)
        sent = await _cancellable_delivery(reply, _send_reply_page(update, reply.notice(), timeout, reply.formats, reply_markup=keyboard))
        message_id = getattr(sent, "message_id", None)
        if isinstance(message_id, int):
            reply.message_ids.append(message_id)
            reply.notice_message_id = message_id

    if retired and not reply.view_fragments and not reply.cancel_event.is_set():
        bot = update.effective_message.get_bot() if callable(getattr(update.effective_message, "get_bot", None)) else None
        delete = getattr(bot, "delete_message", None)
        if callable(delete):
            for message_id in retired:
                try:
                    await delete(chat_id=update.effective_chat.id, message_id=message_id)
                    if message_id in reply.message_ids:
                        reply.message_ids.remove(message_id)
                except TelegramError:
                    logger.warning("TELEGRAM_VIEW_REPLACEMENT old message could not be removed")
        reply.retiring_view_message_ids = []


async def _cancellable_delivery(reply: PendingReply, operation):
    """Interrupt an in-flight Telegram request or rate-limit sleep on session change."""
    if reply.cancel_event.is_set():
        operation.close()
        return None
    sending = asyncio.create_task(operation)
    stopped = asyncio.create_task(reply.cancel_event.wait())
    try:
        await asyncio.wait((sending, stopped), return_when=asyncio.FIRST_COMPLETED)
        if reply.cancel_event.is_set():
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
            return None
        return await sending
    finally:
        stopped.cancel()
        if not sending.done():
            sending.cancel()
        await asyncio.gather(sending, stopped, return_exceptions=True)


async def _deliver_reply(update: Update, *, context, container, text: str,
                         request_id: str | None = None,
                         delivered_message_ids: list[int] | None = None) -> bool:
    """Show the first configured block and retain the remaining presentation content."""
    settings = container.settings.telegram
    def setting(name):
        if hasattr(settings, name):
            return getattr(settings, name)
        return TelegramSettings.model_fields[name].get_default(call_default_factory=True)
    language = None
    receipts = getattr(container, "turn_receipts", None)
    lookup = getattr(receipts, "get_by_request_id", None)
    if request_id and lookup is not None:
        try:
            receipt = await lookup(request_id)
            candidate = receipt.route.get("language") if receipt is not None else None
            if candidate in {"en", "ru", "he", "es", "pt"}:
                language = candidate
        except Exception:  # noqa: BLE001 - delivery must not depend on metadata lookup
            logger.warning("TELEGRAM_DELIVERY language metadata unavailable")
    reply = PendingReply.parse(text, chunk_size=setting("reply_chunk_size"),
        page_rows=setting("reply_table_page_rows"), width_chars=setting("reply_table_width_chars"),
        language=language, cell_max_chars=setting("reply_table_cell_max_chars"),
        formats=_message_formats(container), delivery_policy=setting("delivery"))
    reply.view_mode = "table" if reply.tabular else None
    reply.rich_available = callable(getattr(update.effective_message, "get_bot", None))
    reply.request_id = request_id
    if delivered_message_ids is not None:
        reply.message_ids = delivered_message_ids
    runtime = (
        context.application.bot_data.get("telegram_runtime")
        if context is not None
        else None
    )
    if runtime is not None:
        runtime.retain_reply(_conversation_id(update), reply,
            ttl_seconds=setting("reply_pending_ttl_seconds"),
            max_results=setting("reply_pending_max_results"))
    else:
        reply.expanded_fields = True
    # Deliver a useful initial prose section; tables continue counting exact rows.
    count = None if reply.delivery == "all" else reply.page_rows if reply.tabular else setting("reply_prose_page_blocks")
    if runtime is not None and reply.large_selection and reply.delivery != "all" and not reply.tabular:
        count = 0
    await _send_pending(update, reply, count if runtime is not None else None,
                        setting("reply_timeout_seconds"))
    if reply.complete and not reply.tabular and runtime is not None:
        runtime.clear_reply(_conversation_id(update))
    logger.info("TELEGRAM_DELIVERY %s", json.dumps({"request_id": request_id, "response_chars": len(text),
        "delivery_mode": "chat" if reply.complete else "chat_paged",
        "total_rows_or_blocks": reply.total, "shown_rows_or_blocks": reply.shown,
        "source": "agent" if request_id else "deterministic"}))
    return reply.complete


async def _continue_reply(update: Update, context, text: str, *, token: str | None = None) -> bool:
    """Serve exact next-N/all from retained delivery content, bypassing the agent."""
    runtime, conversation_id = _runtime(context), _conversation_id(update)
    reply = runtime.pending_reply(conversation_id)
    default = reply.page_rows if reply else TelegramSettings.model_fields["reply_table_page_rows"].default
    details = text.strip().casefold() == "details" or (reply is not None and
        text.strip().casefold() == reply.formats.label("paging.details", reply.language).casefold())
    mode = text if token is not None and text in {"table", "blocks"} else None
    extras = text == "extras" and token is not None
    count = 0 if details or mode or extras else continuation_count(text, default)
    if count is False:
        return False
    if reply is None or (token is not None and token != reply.token):
        # A recognized navigation command needs a real delivery cursor. After
        # a failed answer, "next 25" must not become a new model query guessing
        # which rows the user has already seen.
        formats = reply.formats if reply else _message_formats(_container(context))
        await _send_reply_page(update, formats.label("paging.expired", reply.language if reply else "ru"), TelegramSettings.model_fields["reply_timeout_seconds"].default, formats)
        return True
    settings = _container(context).settings.telegram
    timeout = getattr(settings, "reply_timeout_seconds", TelegramSettings.model_fields["reply_timeout_seconds"].default)
    if mode:
        if mode == reply.view_mode and not reply.view_fragments and not reply.retiring_view_message_ids:
            return True
        if not reply.switch_view(mode):
            return False
    elif extras:
        if not reply.reveal_extras():
            return False
    elif details:
        reply.expand_details()
    try:
        await _send_pending(update, reply, count, timeout)
    finally:
        if reply.request_id:
            await _bind_turn_delivery(_container(context), request_id=reply.request_id,
                chat_id=update.effective_chat.id, message_ids=reply.message_ids,
                status="complete" if reply.complete else "partial")
    logger.info("TELEGRAM_DELIVERY_CONTINUE %s", json.dumps({"requested_rows": count,
        "shown_rows_or_blocks": reply.shown, "remaining_rows_or_blocks": reply.remaining}))
    if reply.complete and not reply.tabular:
        runtime.clear_reply(conversation_id)
    return True


def _callback_hint(text: str) -> str:
    """Bound short plain-text notifications conservatively in UTF-16 units."""
    if len(text.encode("utf-16-le")) <= 400:
        return text
    characters, units = [], 0
    for char in text:
        width = 2 if ord(char) > 0xffff else 1
        if units + width > 199:
            break
        characters.append(char)
        units += width
    return "".join(characters) + "…"


async def reply_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Authorize the requesting user and ignore stale/cross-conversation buttons."""
    formats = _message_formats(_container(context))
    query = update.callback_query
    data = str(query.data or "")
    match = re.fullmatch(r"nerdush:page:([a-f0-9]{16}):(all|details|table|blocks|extras|info|h[1-9][0-9]*\.[0-9]+|[1-9][0-9]*)", data)
    logger.info(
        "TELEGRAM_PAGE_CALLBACK_RECEIVED %s",
        json.dumps(
            {
                "chat_id": getattr(update.effective_chat, "id", None),
                "user_id": getattr(update.effective_user, "id", None),
                "amount": match.group(2) if match else "invalid",
            }
        ),
    )
    settings = _container(context).settings.telegram
    if (update.effective_user.id not in settings.allowed_user_ids or
        (update.effective_chat.type != "private" and settings.allowed_chat_ids and
         update.effective_chat.id not in settings.allowed_chat_ids)):
        await query.answer(formats.render('commands.reply_page_callback.access_denied'), show_alert=True)
        return
    if match is None:
        await query.answer(formats.render('commands.reply_page_callback.this_paging_control_is_invalid'), show_alert=True)
        return
    token, amount = match.groups()
    if amount == "info" or amount.startswith("h"):
        # These synchronous snapshot reads do not mutate the cursor. Answer
        # immediately even while an All request owns the paging lock.
        reply = _runtime(context).pending_reply(_conversation_id(update))
        value = None
        if reply is not None and reply.token == token:
            if amount == "info":
                value = reply.info_text()
            else:
                table_id, column = map(int, amount[1:].split("."))
                value = reply.hint_text(table_id, column)
        if value is None:
            value = formats.label("paging.expired", reply.language if reply else "ru")
        await query.answer(_callback_hint(value), show_alert=False, cache_time=0)
        return
    reply = _runtime(context).pending_reply(_conversation_id(update))
    if reply is None or reply.token != token:
        await query.answer(_callback_hint(formats.label("paging.expired", reply.language if reply else "ru")), show_alert=False)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return
    await query.answer()
    text = "all" if amount == "all" else amount
    async with _runtime(context).conversation_lock(_conversation_id(update)):
        # Navigation is a delivery invariant: while retained rows remain, at
        # least one usable keyboard must exist. _continue_reply sends a fresh
        # keyboard after every partial delivery. Only then may the pressed
        # keyboard be retired. If delivery fails, it remains available to retry.
        handled = await _continue_reply(update, context, text, token=token)
        if handled and amount not in {"table", "blocks"}:
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except TelegramError as exc:
                # A stale duplicate keyboard is preferable to losing access to
                # retained pages; conversation locking still protects the cursor.
                logger.warning(
                    "Telegram paging keyboard could not be removed error=%s",
                    type(exc).__name__,
                )


async def _reply_chunks(
    update: Update, text: str, chunk_size: int, *,
    reply_timeout_seconds: float = 30.0, table_page_rows: int = 10,
    table_width_chars: int = TelegramSettings.model_fields["reply_table_width_chars"].default,
    delivered_message_ids: list[int] | None = None,
) -> tuple[int, ...]:
    """Send complete already-selected fragments with balanced table code fences."""
    ids = delivered_message_ids if delivered_message_ids is not None else []
    reply = PendingReply.parse(text, chunk_size=chunk_size, page_rows=table_page_rows,
                               width_chars=table_width_chars)
    reply.expanded_fields = True
    for page in reply.pages(None):
        sent = await _send_reply_page(update, page.text, reply_timeout_seconds, reply.formats)
        message_id = getattr(sent, "message_id", None)
        if isinstance(message_id, int):
            ids.append(message_id)
    return tuple(ids)


# Set commands.
async def set_commands(application) -> None:
    formats = _message_formats(getattr(application, "bot_data", {}).get("container"))
    commands = [BotCommand(item["command"], item["description"]) for item in formats.command_menu]
    await application.bot.set_my_commands(commands)
    await application.bot.set_my_commands(
        commands, scope=BotCommandScopeAllGroupChats()
    )

