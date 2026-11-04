from __future__ import annotations

from functools import wraps
from telegram import Message
from telegram.ext.filters import MessageFilter
from nerdush.organization import organization_scope


def authorized_update(settings, user, chat) -> bool:
    allowed = getattr(settings.telegram, "enabled_user_ids", settings.telegram.allowed_user_ids)
    if user is None or chat is None or user.id not in allowed:
        return False
    if getattr(settings, "organizations", None):
        if settings.telegram.users:
            memberships = settings.organizations_for_user(user.id)
            if chat.type == "private":
                return chat.id == user.id and bool(memberships)
            return settings.organization_for_chat(chat.id) in memberships
        return settings.organization_for_chat(chat.id) is not None
    return chat.type == "private" or not settings.telegram.allowed_chat_ids or chat.id in settings.telegram.allowed_chat_ids


def scoped_handler(settings, callback):
    """Bind all Telegram entry points, including commands and old callbacks."""
    @wraps(callback)
    async def run(update, context):
        if not authorized_update(settings, update.effective_user, update.effective_chat):
            if update.callback_query is not None:
                await update.callback_query.answer(settings.telegram.message_formats.render(
                    "commands.reply_page_callback.access_denied"), show_alert=True)
            return
        if getattr(callback, "organization_control", False) is True:
            return await callback(update, context)
        owner = settings.organization_for_chat(update.effective_chat.id) if settings.organizations else None
        if settings.organizations and settings.telegram.users and update.effective_chat.type == "private":
            owners = settings.organizations_for_user(update.effective_user.id)
            if len(owners) == 1:
                owner = owners[0]
            else:
                owner = await context.application.bot_data["container"].sessions.organization_preference(
                    update.effective_chat.id, update.effective_user.id)
                if owner not in owners:
                    from .organizations import organization_command
                    if update.callback_query is not None:
                        await update.callback_query.answer()
                    await organization_command(update, context)
                    return
        organization = settings.organizations.get(owner)
        namespace = (organization.conversation_namespace or owner) if organization else "telegram"
        with organization_scope(owner, namespace):
            return await callback(update, context)
    return run


class AuthorizedMessageFilter(MessageFilter):
    # Initialize AuthorizedMessageFilter from the supplied settings and collaborators.
    def __init__(self, allowed_user_ids: set[int], allowed_chat_ids: set[int], *, settings=None) -> None:
        super().__init__(name="AuthorizedMessageFilter")
        self.allowed_user_ids = allowed_user_ids
        self.allowed_chat_ids = allowed_chat_ids
        self.settings = settings

    # Filter the requested value.
    def filter(self, message: Message) -> bool:
        if self.settings is not None:
            return authorized_update(self.settings, message.from_user, message.chat)
        user = message.from_user
        chat = message.chat
        if user is None or user.id not in self.allowed_user_ids:
            return False
        if chat.type == "private":
            return True
        return not self.allowed_chat_ids or chat.id in self.allowed_chat_ids

