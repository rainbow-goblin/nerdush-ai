# Translate Telegram updates into agent turns and deliver readable replies.
# Command handlers expose status and read-only tools; message delivery handles retries,
# long output, and conversation identity.

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import re
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from nerdush import __version__
from nerdush.bootstrap import Container
from nerdush.hitl import ActionDecisionRejected, ActionPolicyDenied, ActionProposal
from nerdush.memory.segment_manager import SessionLifecycleRace
from nerdush.memory.turn_receipts import DeliveryStatus
from nerdush.topology.resident_dump import write_resident_dump
from nerdush.topology2.build import build as build_graph2
from nerdush.topology2.build import collect as collect_graph2
from nerdush.topology2.catalogue import load_catalogue
from nerdush.topology2.dump import write_graph2_dump
from nerdush.topology2.livestatus import build_reader
from nerdush.topology2.schema import SchemaError, load_declaration
from telegram import BotCommand, BotCommandScopeAllGroupChats, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TimedOut
from telegram.ext import ContextTypes

from .activity import TelegramActivity
from .formatting import (
    markdown_to_plain_text,
    markdown_to_telegram_html,
    split_message,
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


_TOOL_CATALOG = (
    (
        "Monitoring",
        {
            "find_monitored_objects": "Find Check_MK hosts and services",
            "get_critical_services": "Current actionable CRIT services",
            "get_downtime_problems": "Problems inside scheduled downtime",
            "get_group_problems": "Problems in a Check_MK group",
            "get_host_context": "Host state, services, and dependencies",
            "get_monitoring_summary": "Current Check_MK state totals",
            "get_problem_hosts": "Current problem hosts",
            "get_problem_services": "Current problem services",
            "get_recent_state_changes": "Recent active state changes",
            "get_service_context": "Detailed service metrics and state",
        },
    ),
    (
        "Discovery",
        {
            "discover_network_hosts": "Allow-listed ICMP network discovery",
        },
    ),
    (
        "Memory",
        {
            "get_conversation_segment": "Open an archived conversation segment",
            "search_confirmed_incidents": "Search human-confirmed incidents",
            "search_conversation_segments": "Search archived conversations",
        },
    ),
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
def _age_text(seconds) -> str:
    value = _integer(seconds, -1)
    if value < 0:
        return "n/a"
    if value < 60:
        return f"{value}s"
    if value < 3600:
        return f"{value // 60}m"
    if value < 86_400:
        return f"{value // 3600}h"
    return f"{value // 86_400}d"


# Format one host and its current state for a Telegram list.
def _host_line(item: dict) -> str:
    flags: list[str] = []
    if _integer(item.get("acknowledged")):
        flags.append("ack")
    if _integer(item.get("scheduled_downtime_depth")):
        flags.append("downtime")
    if _integer(item.get("is_flapping")):
        flags.append("flapping")
    suffix = f" [{', '.join(flags)}]" if flags else ""
    return (
        f"🚨 {item.get('state_name', item.get('state', '?'))} "
        f"{item.get('name', '?')} ({_age_text(item.get('state_age_seconds'))})"
        f"{suffix}: {item.get('plugin_output', '')}"
    )


# Format one service alert for a Telegram list.
def _service_line(item: dict) -> str:
    flags: list[str] = []
    if _integer(item.get("acknowledged")):
        flags.append("ack")
    if _integer(item.get("scheduled_downtime_depth")):
        flags.append("downtime")
    if _integer(item.get("is_flapping")):
        flags.append("flapping")
    suffix = f" [{', '.join(flags)}]" if flags else ""
    return (
        f"❗ {item.get('state_name', item.get('state', '?'))} "
        f"{item.get('host_name', '?')} — {item.get('description', '?')} "
        f"({_age_text(item.get('state_age_seconds'))}){suffix}: "
        f"{item.get('plugin_output', '')}"
    )


# Produce large result caption for Telegram presentation and delivery.
def _large_result_caption(text: str) -> str:
    # Telegram does not render Markdown tables. Normalize them into list items,
    # select only complete lines within the preview budget, and then use the same
    # safe HTML renderer as ordinary replies. Selecting before rendering prevents
    # truncation from producing unclosed Telegram HTML entities.
    normalized = _normalize_caption_markdown(text)
    selected: list[str] = []
    visible_chars = 0
    limit = 650
    for line in normalized:
        plain_line = markdown_to_plain_text(line).strip() if line else ""
        added = len(plain_line) + (1 if selected else 0)
        if visible_chars + added <= limit:
            selected.append(line)
            visible_chars += added
            continue
        if not selected and plain_line:
            selected.append(plain_line[: limit - 1].rstrip() + "…")
        break

    preview_markdown = "\n".join(selected).strip() or "Result"
    preview_html = markdown_to_telegram_html(preview_markdown)
    return (
        f"<b>Preview</b>\n\n{preview_html}\n\n"
        f"📎 Full result attached · {len(text)} characters"
    )


# Normalize caption markdown.
def _normalize_caption_markdown(text: str) -> list[str]:
    lines: list[str] = []
    table_headers: list[str] | None = None
    previous_was_blank = False

    for raw_line in text.splitlines():
        line = re.sub(r"<br\s*/?>", "; ", raw_line, flags=re.IGNORECASE).strip()
        if _is_markdown_table_separator(line):
            continue

        cells = _markdown_table_cells(line)
        if cells is not None:
            if table_headers is None:
                table_headers = cells
                continue
            if len(cells) == 2:
                label = re.sub(r"^(?:\*\*|__)(.+)(?:\*\*|__)$", r"\1", cells[0])
                line = f"- **{label}:** {cells[1]}"
            else:
                parts = [
                    f"**{table_headers[index]}:** {value}"
                    if index < len(table_headers)
                    else value
                    for index, value in enumerate(cells)
                ]
                line = "- " + "; ".join(parts)
        else:
            table_headers = None

        line = " ".join(line.split())
        if line:
            lines.append(line)
            previous_was_blank = False
        elif lines and not previous_was_blank:
            lines.append("")
            previous_was_blank = True

    return lines


# Parse the cells in a Markdown table row before Telegram pagination.
def _markdown_table_cells(line: str) -> list[str] | None:
    if not (line.startswith("|") and line.endswith("|")):
        return None
    cells = [cell.strip() for cell in line[1:-1].split("|")]
    return cells if cells and all(cells) else None


# Check whether markdown table separator.
def _is_markdown_table_separator(line: str) -> bool:
    cells = _markdown_table_cells(line)
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def _telegram_table_pages(text: str, rows_per_page: int) -> list[str]:
    """Render Markdown data tables as short Telegram-safe code-block pages."""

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
        table_pages = _render_telegram_table_pages(headers, rows, rows_per_page)
        if prefix:
            table_pages[0] = f"{prefix}\n\n{table_pages[0]}"
        pages.extend(table_pages)
        index = cursor

    flush_prose()
    return pages or [text]


# Render telegram table pages for the response surface.
def _render_telegram_table_pages(
    headers: list[str],
    rows: list[list[str]],
    rows_per_page: int,
) -> list[str]:
    pages: list[str] = []
    display_headers = [markdown_to_plain_text(value).strip() for value in headers]
    display_rows = [
        [markdown_to_plain_text(value).strip() for value in row] for row in rows
    ]
    total = len(display_rows)
    for offset in range(0, total, rows_per_page):
        page_rows = display_rows[offset : offset + rows_per_page]
        widths = [
            max(len(display_headers[column]), *(len(row[column]) for row in page_rows))
            for column in range(len(display_headers))
        ]
        header = "  ".join(
            display_headers[column].ljust(widths[column])
            for column in range(len(display_headers))
        )
        separator = "  ".join("-" * width for width in widths)
        body = [
            "  ".join(
                row[column].ljust(widths[column])
                for column in range(len(display_headers))
            ).rstrip()
            for row in page_rows
        ]
        start = offset + 1
        end = offset + len(page_rows)
        body_text = "\n".join(body)
        pages.append(
            f"> Rows {start}–{end} of {total}\n\n"
            f"```text\n{header}\n{separator}\n{body_text}\n```"
        )
    return pages

# Send a large result as a document and retry Telegram flood-limit responses.
async def _reply_document_with_flood_retry(
    message,
    *,
    text: str,
    filename_prefix: str,
    suffix: str,
    timeout: float,
    max_retries: int = 3,
) -> object:
    attempt = 0
    use_plain_caption = False
    while True:
        payload = io.BytesIO(text.encode("utf-8"))
        filename = (
            f"{filename_prefix}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}{suffix}"
        )
        try:
            delivery_kwargs = {
                "document": payload,
                "filename": filename,
                "caption": (
                    f"Full result attached · {len(text)} characters"
                    if use_plain_caption
                    else _large_result_caption(text)
                ),
                "read_timeout": timeout,
                "write_timeout": timeout,
                "connect_timeout": min(timeout, 10.0),
                "pool_timeout": min(timeout, 10.0),
            }
            if not use_plain_caption:
                delivery_kwargs["parse_mode"] = ParseMode.HTML
            sent_message = await message.reply_document(
                **delivery_kwargs,
            )
            return sent_message
        except BadRequest as exc:
            if use_plain_caption:
                raise
            use_plain_caption = True
            logger.warning(
                "Telegram rejected document caption HTML; retrying with a plain "
                "caption: %s",
                exc,
            )
        except RetryAfter as exc:
            if attempt >= max_retries:
                raise
            attempt += 1
            delay = _retry_after_seconds(exc) + 0.25
            logger.warning(
                "Telegram flood control while sending document; retrying in %.2fs "
                "(attempt %d/%d)",
                delay,
                attempt,
                max_retries,
            )
            await asyncio.sleep(delay)
        except TimedOut:
            if attempt >= max_retries:
                raise
            attempt += 1
            delay = min(4.0, 0.5 * (2 ** (attempt - 1)))
            logger.warning(
                "Telegram timed out while sending document; retrying in %.2fs "
                "(attempt %d/%d; the previous delivery state is unknown)",
                delay,
                attempt,
                max_retries,
            )
            await asyncio.sleep(delay)


# Send normal replies in Telegram-sized chunks with delivery accounting.
async def _reply_text_chunks(
    update: Update,
    text: str,
    container: Container,
) -> None:
    timeout = float(getattr(container.settings.telegram, "reply_timeout_seconds", 30.0))
    threshold = int(
        getattr(container.settings.telegram, "reply_file_threshold_chars", 12_000)
    )
    if len(text) > threshold:
        await _reply_document_with_flood_retry(
            update.effective_message,
            text=text,
            filename_prefix="nerdush-result",
            suffix=".txt",
            timeout=timeout,
        )
        logger.info(
            "TELEGRAM_DELIVERY %s",
            json.dumps(
                {
                    "response_chars": len(text),
                    "delivery_mode": "chat_plus_file",
                    "attachment_chars": len(text),
                    "source": "deterministic",
                },
                sort_keys=True,
            ),
        )
        return
    for chunk in split_message(text, container.settings.telegram.reply_chunk_size):
        await _reply_text_with_flood_retry(
            update.effective_message,
            chunk,
            read_timeout=timeout,
            write_timeout=timeout,
            connect_timeout=min(timeout, 10.0),
            pool_timeout=min(timeout, 10.0),
        )


# Deliver live error through the Telegram reply API.
async def _reply_live_error(update: Update, action: str, exc: Exception) -> None:
    logger.exception("Check_MK command failed action=%s", action)
    await update.effective_message.reply_text(
        f"Check_MK Livestatus query failed: {type(exc).__name__}: {exc}"
    )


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


# Handle the Telegram /start command.
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Nerdush AI is ready. Send a question, forward an alert, or ask me to inspect Check_MK."
    )


# Handle the Telegram /hello command.
async def hello_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    container = _container(context)
    try:
        await container.redis.runtime.ping()
        redis_status = "✅ Redis connected"
    except Exception as exc:
        redis_status = f"❌ Redis error: {exc}"
    await update.effective_message.reply_text(
        "👋 Nerdush AI\n"
        f"Version: {__version__}\n"
        "Status: ready\n"
        f"{redis_status}\n\n"
        "Commands: /live_crit, /chat_status, /chat_new, /chat_end, /resident_dump, "
        "/graph2_dump, /profiling"
    )


# Export this bot process's resident topology snapshots for an authorized operator.
async def resident_dump_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send the in-memory graph, identity index, and host cards to a private chat."""

    container = _container(context)
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if (
        chat is None or chat.type != "private" or user is None
        or user.id not in container.settings.telegram.allowed_user_ids
    ):
        if message is not None:
            await message.reply_text(
                "Дамп доступен только разрешённому пользователю в личном чате с ботом."
            )
        return
    if message is None:
        return

    snapshots = container.topology_repository.capture_resident_snapshots()
    if all(snapshot is None for snapshot in snapshots.values()):
        await message.reply_text("В этом процессе ещё нет резидентных снимков.")
        return
    try:
        with tempfile.NamedTemporaryFile(mode="w+b", prefix="nerdush-resident-", suffix=".zip") as output:
            manifest = await asyncio.to_thread(write_resident_dump, snapshots, output)
            filename = f"nerdush-resident-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.zip"
            details = manifest["snapshots"]
            caption = (
                "Снимки из памяти этого процесса; поля с учётными данными скрыты. "
                f"Граф: {details['graph']['nodes']} узлов, "
                f"карточки: {details['host_cards']['cards']}, "
                f"индекс имён: {details['identity']['references']} записей. "
                "Поколения и время: manifest.json."
            )
            await message.reply_document(
                document=output,
                filename=filename,
                caption=caption,
                read_timeout=120.0,
                write_timeout=120.0,
                connect_timeout=10.0,
                pool_timeout=10.0,
            )
            logger.info(
                "RESIDENT_DUMP sent user_id=%s graph_generation=%s "
                "cards_generation=%s size_bytes=%s",
                user.id,
                details["graph"]["generation"],
                details["host_cards"]["generation"],
                output.seek(0, io.SEEK_END),
            )
    except Exception:
        logger.exception("RESIDENT_DUMP failed user_id=%s", user.id)
        await message.reply_text("Не удалось сформировать или отправить дамп. Проверьте журнал бота.")


# Produce a plain count of the first-generation graph for the comparison report.
def _first_generation_reference(container: Container) -> dict[str, object]:
    """Read only names and counts, so topology2 stays free of the old classes."""

    repository = getattr(container, "topology_repository", None)
    capture = getattr(repository, "capture_resident_snapshots", None)
    if not callable(capture):
        return {}
    graph = getattr(capture().get("graph"), "graph", None) or {}
    nodes = graph.get("nodes") or []
    return {
        "host_names": [
            str(node.get("name")) for node in nodes
            if node.get("type") in {"host", "logical_object"} and node.get("name")
        ],
        "interface_count": sum(1 for node in nodes if node.get("type") == "interface"),
    }


# Export the second-generation topology graph next to the first one for comparison.
async def graph2_dump_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Build the declared-schema graph in this process and send it to a private chat.

    The pass reads Livestatus and the Check_MK HW/SW inventory only. The old
    graph supplies comparison counts, never data for the new graph.
    """

    container = _container(context)
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if (
        chat is None or chat.type != "private" or user is None
        or user.id not in container.settings.telegram.allowed_user_ids
    ):
        if message is not None:
            await message.reply_text(
                "Дамп доступен только разрешённому пользователю в личном чате с ботом."
            )
        return
    if message is None:
        return

    config_dir = Path(__file__).resolve().parents[2] / "topology2"
    try:
        declaration = await asyncio.to_thread(load_declaration, config_dir / "schema.yml")
        catalogue = await asyncio.to_thread(load_catalogue, config_dir / "queries.yml", declaration)
        reader = build_reader(
            container.settings.checkmk.livestatus_socket,
            catalogue,
            declaration=declaration,
            timeout_seconds=container.settings.checkmk.query_timeout_seconds,
            max_concurrent=container.settings.checkmk.max_concurrent_queries,
        )
    except (OSError, SchemaError, ValueError) as exc:
        await message.reply_text(f"Объявление схемы или запросов не загрузилось: {exc}")
        return

    await message.reply_text("Собираю граф второго поколения из Livestatus и inventory.")
    try:
        raw = await collect_graph2(reader)
        snapshot = await asyncio.to_thread(
            build_graph2, raw, declaration, paths=catalogue.document["paths"], catalogue=catalogue
        )
    except Exception:
        logger.exception("GRAPH2_DUMP build failed user_id=%s", user.id)
        await message.reply_text("Сборка не удалась. Проверьте журнал бота.")
        return
    if not snapshot.hosts and not snapshot.monitoring_targets:
        detail = ", ".join(f"{key}: {value}" for key, value in raw.failures.items())
        await message.reply_text(f"Граф пуст. Источники: {detail or 'без ошибок'}.")
        return

    reference = _first_generation_reference(container)
    try:
        with tempfile.NamedTemporaryFile(mode="w+b", prefix="nerdush-graph2-", suffix=".zip") as output:
            manifest = await asyncio.to_thread(
                write_graph2_dump, snapshot, reference, output, declaration=declaration
            )
            comparison = manifest["comparison"]
            caption = (
                f"Граф второго поколения: {manifest['hosts']} хостов, "
                f"{comparison['ports']['new']} портов, "
                f"{comparison['lldp_links']} связей LLDP. "
                f"Объектов мониторинга без регистрации хоста: {manifest['monitoring_targets']}. "
                f"Ошибок источников: {len(manifest['source_failures'])}. "
                f"В старом графе хостов: {comparison['hosts']['old']}. "
                "Сравнение и отчёт о прогонах — внутри архива."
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
                "GRAPH2_DUMP sent user_id=%s hosts=%s runs=%s",
                user.id, manifest["hosts"], manifest["runs"],
            )
    except Exception:
        logger.exception("GRAPH2_DUMP failed user_id=%s", user.id)
        await message.reply_text("Не удалось сформировать или отправить дамп. Проверьте журнал бота.")


# Handle the Telegram /new command.
async def new_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    container = _container(context)
    conversation_id = _conversation_id(update)
    async with _runtime(context).conversation_lock(conversation_id):
        manager = getattr(container, "segment_manager", None)
        if manager is not None:
            thread_id = await manager.new_session(conversation_id)
        else:
            thread_id = await container.sessions.new_thread(conversation_id)
        session_id = thread_id.rsplit(":", 1)[-1]
        await update.effective_message.reply_text(
            f"New conversation started: {session_id}"
        )


# Handle the Telegram /end command.
async def end_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    container = _container(context)
    conversation_id = _conversation_id(update)
    async with _runtime(context).conversation_lock(conversation_id):
        manager = getattr(container, "segment_manager", None)
        if manager is not None:
            thread_id = await manager.close_session(
                conversation_id, reason="explicit_end"
            )
        else:
            thread_id = await container.sessions.end_thread(conversation_id)
        if thread_id is None:
            await update.effective_message.reply_text("No active conversation.")
            return
        session_id = thread_id.rsplit(":", 1)[-1]
        await update.effective_message.reply_text(
            f"Conversation ended: {session_id}\n"
            "The next message will start a new context."
        )


# Produce session timestamp for Telegram presentation and delivery.
def _session_timestamp(raw: object, *, now: datetime) -> str:
    try:
        timestamp = datetime.fromtimestamp(float(raw), tz=UTC)
    except (TypeError, ValueError, OSError):
        return "n/a"
    age = max(0.0, (now - timestamp).total_seconds())
    return f"{timestamp:%Y-%m-%d %H:%M:%S UTC} ({_format_elapsed(age)} ago)"


# Produce understanding cache status for Telegram presentation and delivery.
def _understanding_cache_status(metadata: dict[str, str]) -> str:
    requests = max(0, int(metadata.get("understanding_requests", "0") or 0))
    hits = min(
        requests,
        max(0, int(metadata.get("understanding_cache_hits", "0") or 0)),
    )
    if not requests:
        return "Understand semantic cache: n/a (0/0 measured requests)"
    ratio = hits / requests
    return (
        f"Understand semantic cache: {ratio:.1%} "
        f"({hits}/{requests}; {hits} LLM calls avoided)"
    )


# Handle the Telegram /status command.
# Read the command arguments, use the application container for data access, and send a
# Telegram-sized result.
async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    container = _container(context)
    active_requests = _runtime(context).active_requests(_conversation_id(update))
    thread_id = await _current_thread_id(update, container)
    if thread_id is None:
        await update.effective_message.reply_text(
            "Nerdush AI · chat status\n"
            "No active conversation. Send a message or use /chat_new.",
            do_quote=False,
        )
        return
    metadata = await container.sessions.metadata(thread_id)
    session_id = metadata.get("session_id", thread_id.rsplit(":", 1)[-1])
    state = metadata.get("state", "active")
    turn_count = metadata.get("turn_count", "0")
    now = datetime.now(tz=UTC)
    created_at = _session_timestamp(metadata.get("created_at"), now=now)
    updated_at = _session_timestamp(metadata.get("updated_at"), now=now)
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
        cache_class = "unknown (usage ещё не получен)"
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
    last_model = metadata.get("llm_last_model") or "n/a"
    measured_calls = int(metadata.get("llm_prompt_size_measured_calls", "0") or 0)
    stable_bytes = int(metadata.get("llm_stable_prompt_bytes", "0") or 0)
    dynamic_bytes = int(metadata.get("llm_dynamic_prompt_bytes", "0") or 0)
    last_stable_bytes = int(metadata.get("llm_last_stable_prompt_bytes", "0") or 0)
    last_dynamic_bytes = int(metadata.get("llm_last_dynamic_prompt_bytes", "0") or 0)
    if measured_calls:
        prompt_volume = (
            f"Prompt text UTF-8 ({measured_calls}/{llm_calls} measured calls): "
            f"stable {stable_bytes / 1024:,.1f} KiB; "
            f"dynamic {dynamic_bytes / 1024:,.1f} KiB\n"
            f"Last call text: stable {last_stable_bytes / 1024:,.1f} KiB; "
            f"dynamic {last_dynamic_bytes / 1024:,.1f} KiB\n"
        )
    else:
        prompt_volume = "Prompt text UTF-8: n/a (no measured calls yet)\n"
    recent_attempts = container.request_timings.thread_summary(thread_id)

    request_lines = ["Active requests: none"]
    if active_requests:
        request_lines = [f"Active requests: {len(active_requests)}"]
        request_lines.extend(
            f"- {item.request_id} | {item.state} | {item.operation} | "
            f"started {item.started_at_iso} ({item.age_seconds}s ago)"
            for item in active_requests
        )

    await update.effective_message.reply_text(
        "Nerdush AI · chat status\n"
        f"Session: {session_id}\n"
        f"State: {state}\n"
        f"Started: {created_at}\n"
        f"Last activity: {updated_at}\n"
        f"Turns: {turn_count}\n"
        f"Requests on this worker: {recent_attempts['observed']} observed; "
        f"{recent_attempts['failed']} failed before turn persistence\n"
        f"LLM calls: {llm_calls}\n"
        f"Tokens: {total_tokens:,} total; {prompt_tokens:,} prompt; "
        f"{completion_tokens:,} completion\n"
        f"Prompt cache: {cached_tokens:,}/{prompt_tokens:,} "
        f"({cache_ratio:.1%}, {cache_class}); uncached {uncached_tokens:,}\n"
        f"{prompt_volume}"
        f"{_understanding_cache_status(metadata)}\n"
        f"Last model: {last_model}\n"
        f"Last request: {last_total:,} total; {last_prompt:,} prompt; "
        f"{last_cached:,} cached ({last_ratio:.1%}); "
        f"{last_completion:,} completion\n"
        + "\n".join(request_lines)
    )


# Handle the Telegram /sessions command.
async def sessions_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    container = _container(context)
    sessions = await container.sessions.list_threads(_conversation_id(update))
    if not sessions:
        await update.effective_message.reply_text("No saved conversations.")
        return
    lines = [
        f"{item.get('session_id', item['thread_id'].rsplit(':', 1)[-1])} — "
        f"{item.get('last_user_text', 'empty conversation')}"
        for item in sessions
    ]
    await update.effective_message.reply_text("\n".join(lines))


# Handle the Telegram /resume command.
async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    session_id = " ".join(context.args).strip()
    if not session_id:
        await update.effective_message.reply_text("Usage: /chat_resume <session-id>")
        return
    container = _container(context)
    conversation_id = _conversation_id(update)
    async with _runtime(context).conversation_lock(conversation_id):
        resumed = await container.sessions.resume_thread(conversation_id, session_id)
        await update.effective_message.reply_text(
            "Conversation resumed." if resumed else "Conversation not found or expired."
        )


# Handle the Telegram /live_crit command.
async def live_crit_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    container = _container(context)
    host = " ".join(context.args).strip()
    try:
        hosts = await container.topology.problem_hosts(
            host,
            hard_state_only=True,
            unacknowledged_only=True,
            exclude_downtime=True,
            limit=100,
        )
        services = await container.topology.critical_services(
            host,
            hard_state_only=True,
            unacknowledged_only=True,
            exclude_downtime=True,
            limit=100,
        )
    except Exception as exc:
        await _reply_live_error(update, "live_crit", exc)
        return

    scope = f" for {host}" if host else ""
    services_text = (
        "\n".join(_service_line(item) for item in services)
        if services
        else "✅ No actionable CRIT services."
    )
    hosts_text = (
        "\n".join(_host_line(item) for item in hosts)
        if hosts
        else "✅ No actionable host outages."
    )
    await _reply_text_chunks(
        update,
        f"Critical Check_MK problems{scope}\n"
        "Filters: HARD, unacknowledged, outside scheduled downtime\n\n"
        f"Services ({len(services)}):\n{services_text}\n\n"
        f"Hosts ({len(hosts)}):\n{hosts_text}",
        container,
    )


# Handle the Telegram /live_summary command.
async def live_summary_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    container = _container(context)
    try:
        summary = await container.topology.monitoring_summary()
    except Exception as exc:
        await _reply_live_error(update, "live_summary", exc)
        return
    hosts = summary["hosts"]
    services = summary["services"]
    await update.effective_message.reply_text(
        "Check_MK live summary\n\n"
        f"Hosts: UP {hosts['up']} | DOWN {hosts['down']} | "
        f"UNREACHABLE {hosts['unreachable']} | PENDING {hosts['pending']}\n"
        f"Services: OK {services['ok']} | WARN {services['warn']} | "
        f"CRIT {services['crit']} | UNKNOWN {services['unknown']}"
    )


# Handle the Telegram /live_problems command.
async def live_problems_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    container = _container(context)
    host = " ".join(context.args).strip()
    try:
        hosts = await container.topology.problem_hosts(host, limit=100)
        services = await container.topology.problem_services(host, limit=200)
    except Exception as exc:
        await _reply_live_error(update, "live_problems", exc)
        return
    scope = f" for {host}" if host else ""
    host_text = (
        "\n".join(_host_line(item) for item in hosts)
        if hosts
        else "✅ No problem hosts."
    )
    service_text = (
        "\n".join(_service_line(item) for item in services)
        if services
        else "✅ No problem services."
    )
    await _reply_text_chunks(
        update,
        f"All current Check_MK problems{scope}\n\n"
        f"Hosts ({len(hosts)}):\n{host_text}\n\n"
        f"Services ({len(services)}):\n{service_text}",
        container,
    )


# Handle the Telegram /live_recent command.
async def live_recent_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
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
        await _reply_live_error(update, "live_recent", exc)
        return
    hosts = changes["hosts"]
    services = changes["services"]
    scope = f" for {host}" if host else ""
    lines = [
        f"Active problems changed in the last {changes['window_minutes']}m{scope}",
        "",
        f"Hosts ({len(hosts)}):",
        *([_host_line(item) for item in hosts] or ["None"]),
        "",
        f"Services ({len(services)}):",
        *([_service_line(item) for item in services] or ["None"]),
    ]
    await _reply_text_chunks(update, "\n".join(lines), container)


# Handle the Telegram /live_downtime command.
async def live_downtime_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    container = _container(context)
    host = " ".join(context.args).strip()
    try:
        problems = await container.topology.downtime_problems(host, limit=100)
    except Exception as exc:
        await _reply_live_error(update, "live_downtime", exc)
        return
    hosts = problems["hosts"]
    services = problems["services"]
    scope = f" for {host}" if host else ""
    lines = [
        f"Problems inside scheduled downtime{scope}",
        "",
        f"Hosts ({len(hosts)}):",
        *([_host_line(item) for item in hosts] or ["None"]),
        "",
        f"Services ({len(services)}):",
        *([_service_line(item) for item in services] or ["None"]),
    ]
    await _reply_text_chunks(update, "\n".join(lines), container)


# Handle the Telegram /live_host command.
async def live_host_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    container = _container(context)
    host = " ".join(context.args).strip()
    if not host:
        await update.effective_message.reply_text("Usage: /live_host <exact-host-name>")
        return
    try:
        details = await container.topology.host_context(host)
    except Exception as exc:
        await _reply_live_error(update, "live_host", exc)
        return
    if not details.get("found"):
        await update.effective_message.reply_text(f"Host not found: {host}")
        return
    host_data = details["host"]
    problems = [
        item for item in details["services"] if _integer(item.get("state")) != 0
    ]
    children = details["children"]
    lines = [
        f"Check_MK host: {host}",
        _host_line(host_data),
        f"Address: {host_data.get('address', '')}",
        f"Parents: {', '.join(host_data.get('parents') or []) or 'none'}",
        f"Groups: {', '.join(host_data.get('groups') or []) or 'none'}",
        "",
        f"Problem services ({len(problems)}):",
        *([_service_line(item) for item in problems] or ["None"]),
        "",
        f"Children ({len(children)}): "
        + (", ".join(item.get("name", "?") for item in children) or "none"),
    ]
    if details.get("services_truncated"):
        lines.append("Service list was truncated at 250 entries.")
    await _reply_text_chunks(update, "\n".join(lines), container)


# Handle the Telegram /live_discovery command.
# Read the command arguments, use the application container for data access, and send a
# Telegram-sized result.
async def live_discovery_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    container = _container(context)
    args = [str(item).strip() for item in context.args if str(item).strip()]

    if not args:
        await update.effective_message.reply_text(
            "Usage:\n"
            "/live_discovery fping [network_id|all] - force-refresh reachability\n"
            "/live_discovery nmap [network_id|all] - refresh expired per-host fast/deep stages\n"
            "/live_discovery show [network_id|all] - show Redis caches without scanning"
        )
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
                "Network discovery refreshed (fping)",
                f"Networks: {result['network_count']} | Alive hosts: {result['host_count']}",
                f"Target timeout: {result['fping_timeout_ms']} ms | Redis TTL: {result['cache_ttl_seconds']} s",
            ]
            for network in result["networks"]:
                title = network.get("name") or network["network_id"]
                lines.extend(
                    [
                        "",
                        f"{title} [{network['network_id']}] {network['cidr']}",
                        f"Alive ({network['host_count']}):",
                        *(network["hosts"] or ["None"]),
                    ]
                )

        elif action == "nmap":
            fast_result = await container.network_discovery.discover_nmap(
                network_id=network_id,
                stage="fast",
                force_refresh=False,
            )
            fast_lines = [
                "Fast nmap stage complete — deep scan has not started yet",
                f"Networks: {fast_result['network_count']} | Hosts: {fast_result['host_count']}",
                f"Fast TTL: {fast_result['fast_cache_ttl_seconds']} s",
            ]
            fast_lines.extend(_format_nmap_networks(fast_result["networks"]))
            await _reply_text_chunks(update, "\n".join(fast_lines), container)

            # Publish reverse DNS and current TCP openness before starting the
            # expensive all-port/service/OS/NSE/UDP enrichment. Deep consumes
            # the exact target snapshot returned by fast; it must not reread a
            # concurrently refreshed fping table and introduce unscanned hosts.
            deep_result = await container.network_discovery.discover_nmap(
                network_id=network_id,
                stage="deep",
                force_refresh=False,
                target_hosts_by_network=fast_result["target_hosts_by_network"],
            )
            lines = [
                "Deep nmap stage complete",
                f"Networks: {deep_result['network_count']} | Hosts: {deep_result['host_count']}",
                f"Deep TTL: {deep_result['deep_cache_ttl_seconds']} s",
            ]
            lines.extend(_format_nmap_networks(deep_result["networks"]))

        else:
            fping_cache = await container.network_discovery.get_cached_fping(network_id)
            nmap_cache = await container.network_discovery.get_cached_nmap(network_id)
            lines = ["Discovery Redis cache (no scan)", "", "fping:"]
            for network in fping_cache["networks"]:
                title = network.get("name") or network["network_id"]
                if network.get("cache_missing"):
                    lines.append(f"{title} [{network['network_id']}]: no cached result")
                    continue
                lines.append(
                    f"{title} [{network['network_id']}]: {network['host_count']} alive, "
                    f"TTL {network.get('cache_ttl_remaining_seconds', 0)} s"
                )
            lines.extend(["", "nmap:"])
            lines.extend(
                _format_nmap_networks(nmap_cache["networks"], show_cache_state=True)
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
                f"Network discovery failed: {type(exc).__name__}: {exc}",
                container,
            )
        except TimedOut:
            logger.exception(
                "Telegram delivery also failed for network discovery error "
                "action=%s network_id=%s",
                action,
                network_id,
            )
        return

    try:
        await _reply_text_chunks(update, "\n".join(lines), container)
    except TimedOut:
        logger.exception(
            "Network discovery Telegram delivery failed action=%s network_id=%s; "
            "discovery state is unchanged",
            action,
            network_id,
        )


# Format nmap networks for display.
def _format_nmap_networks(
    networks: list[dict[str, object]], *, show_cache_state: bool = False
) -> list[str]:
    lines: list[str] = []
    for network in networks:
        network_id = str(network.get("network_id", ""))
        title = str(network.get("name") or network_id)
        cidr = str(network.get("cidr", ""))
        if network.get("cache_missing"):
            lines.extend(["", f"{title} [{network_id}] {cidr}", "No cached nmap table"])
            continue

        suffix = ""
        if show_cache_state:
            suffix = (
                f" | fast cached {network.get('fast_cached_host_count', 0)}"
                f" | deep cached {network.get('deep_cached_host_count', 0)}"
            )
        lines.extend(
            [
                "",
                f"{title} [{network_id}] {cidr}",
                f"Hosts ({network.get('host_count', 0)}){suffix}:",
                f"  refreshed: fast {network.get('fast_scanned_host_count', 0)} | deep {network.get('deep_scanned_host_count', 0)}",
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
                heading += f" ({hostname})"
            lines.append(heading)
            attrs = []
            if mac:
                attrs.append(f"MAC {mac}" + (f" [{vendor}]" if vendor else ""))
            if os_name:
                accuracy = f" {os_accuracy}%" if os_accuracy is not None else ""
                attrs.append(f"OS {os_name}{accuracy}")
            if host.get("distance") is not None:
                attrs.append(f"distance {host['distance']} hop(s)")
            if attrs:
                lines.append("  " + " | ".join(attrs))

            stages = host.get("scan_stages")
            if isinstance(stages, dict):
                stage_labels = []
                for stage_name in ("fast", "deep"):
                    stage = stages.get(stage_name)
                    if not isinstance(stage, dict) or not stage.get("available"):
                        stage_labels.append(f"{stage_name}: missing")
                        continue
                    marker = "refreshed" if stage.get("refreshed") else "cached"
                    stage_labels.append(
                        f"{stage_name}: {marker}, TTL {stage.get('ttl_remaining_seconds', 0)} s"
                    )
                lines.append("  scans: " + " | ".join(stage_labels))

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
                    label = f"{port.get('port')}/{port.get('protocol')}"
                    service_name = str(service.get("name") or "")
                    product = str(service.get("product") or "")
                    version = str(service.get("version") or "")
                    details = " ".join(
                        part for part in (service_name, product, version) if part
                    )
                    rendered_ports.append(label + (f" {details}" if details else ""))
                if rendered_ports:
                    lines.append("  open: " + ", ".join(rendered_ports))
            else:
                lines.append("  open: none detected")

        skipped = network.get("deep_skipped_no_fast_hosts", [])
        if isinstance(skipped, list) and skipped:
            rendered = ", ".join(str(ip) for ip in skipped[:10])
            if len(skipped) > 10:
                rendered += f", +{len(skipped) - 10} more"
            lines.append(f"  deep skipped (fast unavailable): {rendered}")

        errors = network.get("scan_errors", [])
        if isinstance(errors, list):
            for error in errors:
                if not isinstance(error, dict):
                    continue
                error_hosts = error.get("hosts", [])
                if not isinstance(error_hosts, list):
                    error_hosts = []
                rendered_hosts = ", ".join(str(ip) for ip in error_hosts[:5])
                if len(error_hosts) > 5:
                    rendered_hosts += f", +{len(error_hosts) - 5} more"
                stage = str(error.get("stage", "nmap"))
                protocol = str(error.get("protocol", ""))
                error_type = str(error.get("error_type", "Error"))
                message = str(error.get("message", ""))
                lines.append(
                    f"  warning: {stage}/{protocol} failed for "
                    f"{rendered_hosts or 'batch'}: {error_type}: {message}"
                )
    return lines


async def tool_run_disabled_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Reject direct name-and-arguments tool execution from Telegram."""

    del context
    await update.effective_message.reply_text(
        "Direct tool execution from Telegram is disabled. "
        "Use the local Nerdush tool CLI for operator testing."
    )


# Handle the Telegram /tools command.
async def tools_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    container = _container(context)
    tools = {item.name: item for item in container.agent.tools}
    lines = [f"Agent tools · {len(tools)}"]
    rendered: set[str] = set()

    for heading, catalog in _TOOL_CATALOG:
        names = sorted(set(tools) & set(catalog))
        if not names:
            continue
        lines.extend(["", heading])
        lines.extend(f"• {name} — {catalog[name]}" for name in names)
        rendered.update(names)

    remaining = sorted(set(tools) - rendered)
    if remaining:
        lines.extend(["", "Other"])
        for name in remaining:
            description = " ".join((tools[name].description or "").split())
            summary = description.split(". ", 1)[0].rstrip(".") or "Agent tool"
            if len(summary) > 88:
                summary = summary[:85].rstrip() + "…"
            lines.append(f"• {name} — {summary}")

    await _reply_text_chunks(update, "\n".join(lines), container)


# Format elapsed for display.
def _format_elapsed(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, remainder = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m {remainder}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m {remainder}s"


# Handle the Telegram /profile command.
# Read the command arguments, use the application container for data access, and send a
# Telegram-sized result.
async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    container = _container(context)
    profiler = container.profiler
    action = context.args[0].lower() if context.args else "status"

    try:
        if action == "status":
            status = profiler.status()
            lines = [
                f"Profiling enabled: {'yes' if status.enabled else 'no'}",
                f"Profiling active: {'yes' if status.active else 'no'}",
            ]
            if status.active:
                lines.extend(
                    [
                        f"Clock: {status.clock_type}",
                        f"Elapsed: {_format_elapsed(status.elapsed_seconds)}",
                    ]
                )
            if status.last_pstat_path:
                lines.append(f"Last pstat: {status.last_pstat_path}")
            if status.last_text_path:
                lines.append(f"Last text report: {status.last_text_path}")
            await _reply_text_chunks(update, "\n".join(lines), container)
            return

        if action == "start":
            clock = context.args[1].lower() if len(context.args) > 1 else None
            if clock is not None and clock not in {"wall", "cpu"}:
                await update.effective_message.reply_text(
                    "Usage: /profiling start [wall|cpu]"
                )
                return
            was_active = profiler.status().active
            status = profiler.start(clock)
            if was_active:
                await update.effective_message.reply_text(
                    f"Profiling is already active ({status.clock_type}, "
                    f"elapsed {_format_elapsed(status.elapsed_seconds)})."
                )
            else:
                await update.effective_message.reply_text(
                    f"Profiling started. Clock: {status.clock_type}."
                )
            return

        if action == "stop":
            report = profiler.stop()
            if report is None:
                await update.effective_message.reply_text("Profiling is not active.")
                return
            lines = [
                "Profiling stopped.",
                f"Clock: {report.clock_type}",
                f"Duration: {_format_elapsed(report.duration_seconds)}",
                f"Functions recorded: {report.function_count}",
                f"pstat: {report.pstat_path}",
                f"Text report: {report.text_path}",
                "Use /profiling top [N] [app|all] to show the slowest functions.",
            ]
            await _reply_text_chunks(update, "\n".join(lines), container)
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
                await update.effective_message.reply_text(
                    "Usage: /profiling top [1-500] [app|all]"
                )
                return
            rows = profiler.top(limit, scope=scope)
            if not rows:
                status = profiler.status()
                message = (
                    "No application functions have been recorded yet."
                    if status.active and scope == "app"
                    else "No profiling report is available."
                )
                await update.effective_message.reply_text(message)
                return
            source = (
                "live snapshot" if profiler.status().active else "last completed report"
            )
            await _reply_text_chunks(
                update,
                f"Top {len(rows)} functions by total time ({scope}, {source}):\n"
                + "\n".join(rows),
                container,
            )
            return

        if action == "requests":
            limit = 5
            if len(context.args) > 1:
                try:
                    limit = int(context.args[1])
                except ValueError:
                    limit = 0
            if limit < 1 or limit > 50:
                await update.effective_message.reply_text(
                    "Usage: /profiling requests [1-50]"
                )
                return
            items = container.request_timings.recent(limit)
            if not items:
                await update.effective_message.reply_text(
                    "No completed agent request timings are available."
                )
                return
            lines = [f"Recent agent request timings ({len(items)}):"]
            for item in items:
                state = "ok" if item.success else "failed"
                lines.append(
                    f"\n{item.request_id} [{state}] total={item.total_seconds or 0.0:.3f}s "
                    f"thread={item.thread_id}"
                )
                for phase, seconds in sorted(
                    item.phases.items(), key=lambda pair: pair[1], reverse=True
                ):
                    lines.append(f"  {phase}: {seconds:.3f}s")
            await _reply_text_chunks(update, "\n".join(lines), container)
            return

        await update.effective_message.reply_text(
            "Usage: /profiling [status|start [wall|cpu]|stop|top [N] [app|all]|requests [N]]"
        )
    except (RuntimeError, ValueError) as exc:
        await update.effective_message.reply_text(f"Profiling error: {exc}")


async def resolved_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Explicit human confirmation; never called by the model."""
    container = _container(context)
    conversation_id = _conversation_id(update)
    async with _runtime(context).conversation_lock(conversation_id):
        last_turn = await container.sessions.last_turn(
            await _thread_id(update, container)
        )
        if last_turn is None:
            await update.effective_message.reply_text(
                "There is no previous incident discussion to confirm."
            )
            return
        problem, assistant_answer = last_turn
        supplied_resolution = " ".join(context.args).strip()
        resolution = supplied_resolution or assistant_answer
        incident_id = await container.incidents.remember_confirmed(
            problem=problem,
            resolution=resolution,
            confirmation_text=_message_text(update.effective_message),
        )
        await update.effective_message.reply_text(
            f"Confirmed resolution stored: {incident_id}"
        )


# Format the action proposal text from proposal.
def _action_proposal_text(proposal: ActionProposal) -> str:
    expires = datetime.fromtimestamp(proposal.expires_at, tz=UTC).isoformat(
        timespec="seconds"
    )
    parameters = ", ".join(
        f"{key}={value}" for key, value in sorted(proposal.parameters.items())
    )
    lines = [
        f"Action: {proposal.title}",
        f"ID: {proposal.proposal_id}",
        f"Status: {proposal.status}",
        f"Risk: {proposal.risk}",
        f"Target: {proposal.target or 'n/a'}",
        f"Expires: {expires}",
        f"Description: {proposal.description}",
    ]
    if parameters:
        lines.append(f"Parameters: {parameters}")
    if proposal.result_code:
        lines.append(f"Result: {proposal.result_code}")
    return "\n".join(lines)


# Handle the Telegram /action_status command.
async def action_status_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    proposal_id = " ".join(context.args).strip()
    if not re.fullmatch(r"[0-9a-f]{32}", proposal_id):
        await update.effective_message.reply_text("Usage: /action_status <action-id>")
        return
    proposal = await _container(context).hitl.get(proposal_id)
    if proposal is None:
        await update.effective_message.reply_text("Action proposal not found.")
        return
    if (
        proposal.requested_by_user_id != update.effective_user.id
        or proposal.chat_id != update.effective_chat.id
    ):
        await update.effective_message.reply_text("Action proposal is not accessible.")
        return
    await update.effective_message.reply_text(_action_proposal_text(proposal))


# Handle the Telegram /_action_decision command.
async def _action_decision_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    approved: bool,
) -> None:
    proposal_id = " ".join(context.args).strip()
    command = "action_approve" if approved else "action_reject"
    if not re.fullmatch(r"[0-9a-f]{32}", proposal_id):
        await update.effective_message.reply_text(f"Usage: /{command} <action-id>")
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
        await update.effective_message.reply_text(f"Action decision denied: {exc}")
        return
    await update.effective_message.reply_text(_action_proposal_text(proposal))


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
    if not await _claim_telegram_update(update, container):
        return
    conversation_id = _conversation_id(update)
    runtime = _runtime(context)

    if _is_forward(update):
        async with runtime.conversation_lock(conversation_id):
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

    routing_text = _message_text(update.effective_message)
    text = _compose_input(update)
    if not text:
        await update.effective_message.reply_text(
            "This file type is not supported yet. Add a text caption or send text."
        )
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
        async with runtime.conversation_lock(conversation_id):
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
                                async with TelegramActivity(
                                    update.effective_message,
                                    update.effective_chat,
                                    container.settings.telegram.activity,
                                ) as activity:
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
                            async with TelegramActivity(
                                update.effective_message,
                                update.effective_chat,
                                container.settings.telegram.activity,
                            ) as activity:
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
                        await asyncio.sleep(0.1 * (attempt + 1))
            except Exception:
                logger.exception(
                    "Agent request failed request_id=%s", request.request_id
                )
                await update.effective_message.reply_text(
                    "I could not complete the request because all configured model "
                    "paths failed. Check the service logs."
                )
                return
            request.state = "replying"
            delivered_message_ids: list[int] = []
            try:
                await _reply_chunks(
                    update,
                    answer,
                    container.settings.telegram.reply_chunk_size,
                    file_threshold_chars=getattr(
                        container.settings.telegram,
                        "reply_file_threshold_chars",
                        12_000,
                    ),
                    reply_timeout_seconds=getattr(
                        container.settings.telegram,
                        "reply_timeout_seconds",
                        30.0,
                    ),
                    table_page_rows=getattr(
                        container.settings.telegram,
                        "reply_table_page_rows",
                        10,
                    ),
                    delivered_message_ids=delivered_message_ids,
                )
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
                status="complete",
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
            await asyncio.sleep(delay)


# Send a response in Telegram-sized pieces while preserving the chosen rendering format.
# This is the final delivery boundary; failures here must not be mistaken for model
# failures.
async def _reply_chunks(
    update: Update,
    text: str,
    chunk_size: int,
    *,
    file_threshold_chars: int | None = None,
    reply_timeout_seconds: float = 30.0,
    table_page_rows: int = 10,
    delivered_message_ids: list[int] | None = None,
) -> tuple[int, ...]:
    delivered_message_ids = (
        delivered_message_ids if delivered_message_ids is not None else []
    )
    pages = _telegram_table_pages(text, table_page_rows)
    table_was_rendered = pages != [text]
    if (
        file_threshold_chars is not None
        and len(text) > file_threshold_chars
        and not table_was_rendered
    ):
        sent_message = await _reply_document_with_flood_retry(
            update.effective_message,
            text=text,
            filename_prefix="nerdush-answer",
            suffix=".md",
            timeout=float(reply_timeout_seconds),
        )
        message_id = getattr(sent_message, "message_id", None)
        if isinstance(message_id, int):
            delivered_message_ids.append(message_id)
        logger.info(
            "TELEGRAM_DELIVERY %s",
            json.dumps(
                {
                    "response_chars": len(text),
                    "delivery_mode": "chat_plus_file",
                    "attachment_chars": len(text),
                    "source": "agent",
                },
                sort_keys=True,
            ),
        )
        return tuple(delivered_message_ids)

    logger.info(
        "TELEGRAM_DELIVERY %s",
        json.dumps(
            {
                "response_chars": len(text),
                "delivery_mode": "chat",
                "attachment_chars": 0,
                "source": "agent",
            },
            sort_keys=True,
        ),
    )
    for page in pages:
        for chunk in split_message(page, chunk_size):
            rendered = markdown_to_telegram_html(chunk)
            try:
                sent_message = await _reply_text_with_flood_retry(
                    update.effective_message,
                    rendered,
                    parse_mode=ParseMode.HTML,
                )
            except BadRequest as exc:
                logger.warning(
                    "Telegram rejected rendered HTML; sending normalized plain text: %s",
                    exc,
                )
                sent_message = await _reply_text_with_flood_retry(
                    update.effective_message,
                    markdown_to_plain_text(chunk),
                )
            message_id = getattr(sent_message, "message_id", None)
            if isinstance(message_id, int):
                delivered_message_ids.append(message_id)
    return tuple(delivered_message_ids)


# Set commands.
async def set_commands(application) -> None:
    commands = [
        BotCommand("hello", "Show Nerdush AI version and health"),
        BotCommand("live_crit", "Show actionable critical problems"),
        BotCommand("chat_status", "Show conversation and LLM usage status"),
        BotCommand("chat_new", "Start a new conversation"),
        BotCommand("chat_end", "End the active conversation"),
        BotCommand("profiling", "Control on-demand Python profiling"),
        BotCommand("resident_dump", "Export resident snapshots (private chat)"),
        BotCommand("graph2_dump", "Export the second-generation graph (private chat)"),
    ]
    await application.bot.set_my_commands(commands)
    await application.bot.set_my_commands(
        commands, scope=BotCommandScopeAllGroupChats()
    )
