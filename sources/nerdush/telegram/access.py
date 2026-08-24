from __future__ import annotations

from telegram import Message
from telegram.ext.filters import MessageFilter


class AuthorizedMessageFilter(MessageFilter):
    def __init__(self, allowed_user_ids: set[int], allowed_chat_ids: set[int]) -> None:
        super().__init__(name="AuthorizedMessageFilter")
        self.allowed_user_ids = allowed_user_ids
        self.allowed_chat_ids = allowed_chat_ids

    def filter(self, message: Message) -> bool:
        user = message.from_user
        chat = message.chat
        if user is None or user.id not in self.allowed_user_ids:
            return False
        if chat.type == "private":
            return True
        return not self.allowed_chat_ids or chat.id in self.allowed_chat_ids

