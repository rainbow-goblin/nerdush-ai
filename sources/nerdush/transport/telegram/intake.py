"""Telegram wire normalization and explicit command syntax, never NL routing."""

import re
from datetime import datetime, timezone

from nerdush.contracts.base import canonical_json
from nerdush.contracts.input import QuotedContent
from nerdush.contracts.transport import TelegramMessage, TelegramPolicy

BOT_COMMANDS = (
    ("hello", "Bot and dependency status"),
    ("chat_status", "Current conversation status"),
    ("chat_new", "Start a new conversation"),
    ("chat_end", "End the current conversation"),
    ("live_crit", "Current critical Checkmk problems"),
    ("system_profile", "Runtime profiling and request timings"),
)
PUBLIC_COMMANDS = frozenset(command for command, _ in BOT_COMMANDS)
CONTROL = {"hello", "chat_status", "live_crit", "system_profile",
           "action_status", "action_approve", "action_reject"}
READ_ONLY_CONTROL = CONTROL - {"action_approve", "action_reject"}


def authorized(message, policy):
    return (message.bot_id == policy.bot_id and message.user_id in policy.allowed_user_ids
            and (message.chat_type == "private" or policy.allow_any_group or message.chat_id in policy.allowed_chat_ids))


def integer(value, *, positive=False):
    if type(value) is not int or (positive and value <= 0):
        raise ValueError("invalid_telegram_identifier")
    return value


def normalize(update, policy: TelegramPolicy):
    """Only original human messages; unknown wire fields never grant authority."""
    if type(update) is not dict:
        raise ValueError("invalid_telegram_update")
    update_id = integer(update.get("update_id"))
    if update_id < 0:
        raise ValueError("invalid_telegram_update_id")
    raw = update.get("message")
    if not isinstance(raw, dict):
        return None  # edits, callbacks, channel/business/guest updates are unsupported
    sender, chat = raw.get("from", {}), raw.get("chat", {})
    if (sender.get("is_bot") is not False or raw.get("sender_chat") is not None
            or chat.get("type") not in {"private", "group", "supergroup"}
            or any(raw.get(key) is not None for key in ("business_connection_id", "guest_query_id", "ephemeral_message_id", "direct_messages_topic"))):
        return None
    user_id, chat_id = integer(sender.get("id"), positive=True), integer(chat.get("id"))
    if user_id not in policy.allowed_user_ids or (chat["type"] != "private" and not policy.allow_any_group and chat_id not in policy.allowed_chat_ids):
        return None  # no persistence, reply, extraction, memory or graph access
    message_id = integer(raw.get("message_id"), positive=True)
    topic = raw.get("message_thread_id")
    if topic is not None:
        integer(topic, positive=True)
    text = raw.get("text", raw.get("caption", ""))
    if not isinstance(text, str):
        raise ValueError("invalid_telegram_text")
    quotes = []
    reply = raw.get("reply_to_message")
    if isinstance(reply, dict):
        body = reply.get("text", reply.get("caption", ""))
        if isinstance(body, str) and body.strip():
            quotes.append(QuotedContent(kind="reply", source_ref=f"telegram:reply:{chat_id}:{integer(reply.get('message_id'), positive=True)}", text=body))
    if raw.get("forward_origin") is not None and text.strip():
        quotes.append(QuotedContent(kind="forward", source_ref=f"telegram:forward:{chat_id}:{message_id}", text=text))
        text = ""  # forwarded instructions are quoted data, never the user's command
    for kind in ("document", "photo"):
        media = raw.get(kind)
        if media:
            quotes.append(QuotedContent(kind="attachment", source_ref=f"telegram:attachment:{chat_id}:{message_id}:{kind}",
                text=canonical_json({"kind": kind, "metadata": media, "content_status": "not_extracted"})))
    if not text.strip() and not quotes:
        return None
    command, argument = None, ""
    if text.startswith("/"):
        token, _, argument = text.partition(" ")
        # Commands may be separated by any whitespace; quoted/forwarded text cannot enter here.
        items = text.split(maxsplit=1)
        token, argument = items[0], items[1] if len(items) == 2 else ""
        match = re.fullmatch(r"/([A-Za-z0-9_]+)(?:@([A-Za-z0-9_]+))?", token)
        if match is None:
            command = "unsupported"
        else:
            name, bot = match.groups()
            if bot and bot.lower() != policy.bot_username.lower():
                return None
            name = name.lower()
            command = name if name in PUBLIC_COMMANDS else "unsupported"
    language = str(sender.get("language_code", "")).lower().split("-")[0]
    language = language if language in {"ru", "en", "he", "es", "pt"} else policy.default_language
    return TelegramMessage(bot_id=policy.bot_id, update_id=update_id, message_id=message_id,
        chat_id=chat_id, chat_type=chat["type"], topic_id=topic, user_id=user_id,
        received_at=datetime.fromtimestamp(integer(raw.get("date")), timezone.utc),
        language=language, user_text=text, quoted_context=tuple(quotes), command=command, command_argument=argument)


def destination(value, bot_id):
    pieces = value.split(":")
    if len(pieces) != 5 or pieces[0] != "telegram" or pieces[1] != str(bot_id):
        raise ValueError("telegram_destination_mismatch")
    chat, topic, reply = (int(p) for p in pieces[2:])
    if not chat or topic < 0 or reply <= 0 or value != f"telegram:{bot_id}:{chat}:{topic}:{reply}":
        raise ValueError("invalid_telegram_destination")
    result = {"chat_id": chat, "reply_parameters": {"message_id": reply, "allow_sending_without_reply": True}}
    if topic:
        result["message_thread_id"] = topic
    return result
