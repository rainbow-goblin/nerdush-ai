"""Conversation-scoped role and tone menus; selecting a preference never calls an LLM."""

from __future__ import annotations

import hashlib

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from .formatting import markdown_to_telegram_html, markdown_to_plain_text

from nerdush.message_formats import default_message_formats
from nerdush.config import TelegramSettings

from .handlers import (
    _container,
    _conversation_id,
    _runtime,
    _message_formats,
    _send_reply_page,
)


def _language(update) -> str:
    """Use Telegram's interface language without a model or NLP invocation."""
    code = (getattr(update.effective_user, "language_code", None) or "en").split("-")[0]
    return code if code in default_message_formats().languages else "en"


def _menu_scope(update) -> str:
    """Bind buttons to user, chat and topic with a compact fixed-size identity."""
    return hashlib.sha256(_conversation_id(update).encode()).hexdigest()[:16]


def _menu(update, settings, preferences: dict, axis: str = "home", *, formats=None):
    """Build localized buttons from the same task catalogue used by the primary model."""
    formats = formats or default_message_formats()
    language = _language(update)
    title, role, style, auto, reset, back = (
        formats.label("persona." + key, language)
        for key in ("title", "role", "style", "auto", "reset", "back")
    )
    prefix = f"nerdush:persona:{_menu_scope(update)}:"

    def button(label: str, value: str):
        """Bind every option to its owner and forum topic."""
        return InlineKeyboardButton(label, callback_data=prefix + value)

    choices = {}
    for kind, entries in (("role", settings.roles), ("style", settings.styles)):
        key = preferences.get(kind, "auto")
        choices[kind] = entries[key].label(language) if key in entries else auto
    text = formats.render(
        "persona.menu",
        title=title,
        role_label=role,
        role=choices["role"],
        style_label=style,
        style=choices["style"],
    )
    if axis in {"role", "style"}:
        entries = settings.roles if axis == "role" else settings.styles
        options = [
            ("auto", auto),
            *((key, profile.label(language)) for key, profile in entries.items()),
        ]
        buttons = [
            button(
                (
                    formats.render("persona.selected", label=label)
                    if preferences.get(axis, "auto") == key
                    else label
                ),
                f"{axis}:{key}",
            )
            for key, label in options
        ]
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        rows.append([button(back, "home")])
    else:
        rows = [
            [button(role, "roles"), button(style, "styles")],
            [button(reset, "reset")],
        ]
    return text, InlineKeyboardMarkup(rows)


async def persona_command(update, context) -> None:
    """Show persistent choices without creating or resetting a dialogue session."""
    container = _container(context)
    formats = _message_formats(container)
    settings = container.settings.agent.persona
    if not settings.enabled:
        await update.effective_message.reply_text(
            formats.label("persona.unavailable", _language(update))
        )
        return
    async with _runtime(context).conversation_lock(_conversation_id(update)):
        preferences = await container.sessions.persona_preferences(
            _conversation_id(update)
        )
        text, keyboard = _menu(update, settings, preferences, formats=formats)
        await _send_reply_page(
            update,
            text,
            getattr(
                container.settings.telegram,
                "reply_timeout_seconds",
                TelegramSettings.model_fields["reply_timeout_seconds"].default,
            ),
            formats,
            reply_markup=keyboard,
        )


async def persona_callback(update, context) -> None:
    """Validate owner, scope and live catalogue before changing either setting."""
    query = update.callback_query
    container = _container(context)
    formats = _message_formats(container)
    settings = container.settings.agent.persona
    telegram = container.settings.telegram
    language = _language(update)
    parts = str(query.data or "").split(":")
    authorized = update.effective_user.id in telegram.allowed_user_ids and (
        update.effective_chat.type == "private"
        or not telegram.allowed_chat_ids
        or update.effective_chat.id in telegram.allowed_chat_ids
    )
    if (
        not authorized
        or len(parts) not in {4, 5}
        or parts[:2] != ["nerdush", "persona"]
        or parts[2] != _menu_scope(update)
    ):
        await query.answer(
            formats.label("persona.other_conversation", language), show_alert=True
        )
        return
    action = parts[3]
    choices, axis = {}, "home"
    if action in {"role", "style"} and len(parts) == 5:
        entries = settings.roles if action == "role" else settings.styles
        if parts[4] != "auto" and parts[4] not in entries:
            await query.answer(
                formats.label("persona.unavailable", language), show_alert=True
            )
            return
        choices[action] = parts[4]
    elif len(parts) == 4 and action in {"home", "roles", "styles", "reset"}:
        axis = {"roles": "role", "styles": "style"}.get(action, "home")
        if action == "reset":
            choices = {"role": "auto", "style": "auto"}
    else:
        await query.answer(
            formats.label("persona.unavailable", language), show_alert=True
        )
        return
    if not settings.enabled:
        await query.answer(
            formats.label("persona.unavailable", language), show_alert=True
        )
        return
    # Answer the callback immediately; Redis work and edits must not leave a spinner.
    await query.answer()
    async with _runtime(context).conversation_lock(_conversation_id(update)):
        await container.sessions.set_persona_preferences(
            _conversation_id(update), **choices
        )
        preferences = await container.sessions.persona_preferences(
            _conversation_id(update)
        )
        message, keyboard = _menu(update, settings, preferences, axis, formats=formats)
        # Revisiting the same menu is a no-op, avoiding Telegram's 'not modified' error.
        if (
            query.message.text != markdown_to_plain_text(message, formats)
            or query.message.reply_markup != keyboard
        ):
            try:
                await query.edit_message_text(
                    markdown_to_telegram_html(message, formats),
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
            except BadRequest as exc:
                if "not modified" in str(exc).lower():
                    return
                await query.edit_message_text(
                    markdown_to_plain_text(message), reply_markup=keyboard
                )
