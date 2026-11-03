"""Explicit private-chat organization choice using the existing session store."""
from __future__ import annotations

import hashlib
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from .access import authorized_update


def _token(owner):
    return hashlib.sha256(owner.encode()).hexdigest()[:16]


def _formats(update, context):
    container = context.application.bot_data["container"]
    formats = container.settings.telegram.message_formats
    language = (getattr(update.effective_user, "language_code", None) or "en").split("-")[0]
    return container, formats, language if language in formats.languages else "en"


async def organization_command(update, context):
    container, formats, language = _formats(update, context)
    settings = container.settings
    if not authorized_update(settings, update.effective_user, update.effective_chat):
        return
    if not settings.organizations:
        await update.effective_message.reply_text(formats.label("organization.denied", language))
        return
    if update.effective_chat.type != "private":
        owner = settings.organization_for_chat(update.effective_chat.id)
        name = settings.organizations[owner].name if owner else ""
        await update.effective_message.reply_text(formats.render("organization.current",
            label=formats.label("organization.group", language), name=name))
        return
    owners = settings.organizations_for_user(update.effective_user.id)
    current = await container.sessions.organization_preference(update.effective_chat.id, update.effective_user.id)
    if len(owners) == 1:
        await update.effective_message.reply_text(formats.render("organization.current",
            label=formats.label("organization.selected", language), name=settings.organizations[owners[0]].name))
        return
    rows = [[InlineKeyboardButton(settings.organizations[owner].name,
        callback_data=f"nerdush:organization:{update.effective_user.id}:{_token(owner)}")] for owner in owners]
    text = formats.label("organization.choose", language)
    if current in owners:
        text = formats.render("organization.menu", current=formats.render("organization.current",
            label=formats.label("organization.selected", language), name=settings.organizations[current].name),
            choice=text)
    await update.effective_message.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))


async def organization_callback(update, context):
    container, formats, language = _formats(update, context)
    settings, query = container.settings, update.callback_query
    parts = str(query.data or "").split(":")
    owners = settings.organizations_for_user(update.effective_user.id)
    matches = [owner for owner in owners if len(parts) == 4 and _token(owner) == parts[3]]
    if (not authorized_update(settings, update.effective_user, update.effective_chat)
            or update.effective_chat.type != "private" or len(parts) != 4
            or parts[:2] != ["nerdush", "organization"] or parts[2] != str(update.effective_user.id)
            or len(matches) != 1):
        await query.answer(formats.label("organization.denied", language), show_alert=True)
        return
    owner = matches[0]
    await container.sessions.set_organization_preference(update.effective_chat.id, update.effective_user.id, owner)
    await query.answer()
    try:
        await query.edit_message_text(formats.render("organization.current",
            label=formats.label("organization.selected", language), name=settings.organizations[owner].name))
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


# The outer wrapper still checks membership; these handlers select the context.
organization_command.organization_control = True
organization_callback.organization_control = True
