from __future__ import annotations

import logging
import secrets

from telegram.constants import ChatAction, ChatType
from telegram.error import TelegramError

from nerdush.config import TelegramActivitySettings

logger = logging.getLogger(__name__)


class TelegramActivity:
    """Best-effort activity indicator for long-running agent requests.

    v0.7.7 avoids periodic Telegram API traffic and avoids visible media bubbles
    in group chats:

    * private chats use one ephemeral ``sendMessageDraft`` call with empty text,
      which Telegram renders as its native ``Thinking…`` placeholder;
    * groups/supergroups use one Bot API ephemeral text message addressed only to
      the requesting user; it is deleted when the request finishes when Telegram
      returns an ephemeral message id;
    * if the preferred visual indicator cannot be sent, one ``typing`` action is
      used as a short-lived fallback.

    The group/supergroup path intentionally uses ``Bot._post`` so the project can
    use newly added Bot API ephemeral-message fields even when the installed PTB
    release has not yet exposed dedicated public keyword arguments/methods.

    Activity failures never fail the underlying user request.
    """

    def __init__(self, message, chat, settings: TelegramActivitySettings) -> None:
        self._message = message
        self._chat = chat
        self._settings = settings
        self._ephemeral_message_id: int | None = None
        self._ephemeral_receiver_user_id: int | None = None
        self._stopped = False

    async def __aenter__(self) -> "TelegramActivity":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.stop()

    async def start(self) -> None:
        if not self._settings.enabled:
            return

        visual_started = False
        if self._settings.spinner_enabled:
            if self._is_private_chat() and self._settings.native_draft_enabled:
                visual_started = await self._send_native_draft()
            elif self._is_group_chat() and self._settings.group_ephemeral_enabled:
                visual_started = await self._send_group_ephemeral()

        # Do not keep a heartbeat. One fallback action is intentionally the only
        # extra API call when the preferred visual indicator is unavailable.
        if not visual_started and self._settings.typing_enabled:
            await self._send_typing_once()

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True

        # sendMessageDraft is a temporary private-chat preview and has no stop
        # method. Group ephemeral messages can be explicitly deleted if Telegram
        # returned an ephemeral message id.
        await self._delete_group_ephemeral()

    def _is_private_chat(self) -> bool:
        chat_type = getattr(self._chat, "type", None)
        return chat_type == ChatType.PRIVATE or chat_type == "private"

    def _is_group_chat(self) -> bool:
        chat_type = getattr(self._chat, "type", None)
        return chat_type in {
            ChatType.GROUP,
            ChatType.SUPERGROUP,
            "group",
            "supergroup",
        }

    async def _send_native_draft(self) -> bool:
        send_message_draft = getattr(self._chat, "send_message_draft", None)
        if not callable(send_message_draft):
            logger.debug("Telegram sendMessageDraft unavailable; using fallback activity")
            return False

        try:
            thread_id = getattr(self._message, "message_thread_id", None)
            draft_id = secrets.randbelow(2_147_483_646) + 1
            await send_message_draft(
                draft_id=draft_id,
                text="",
                message_thread_id=thread_id,
            )
            return True
        except TelegramError as exc:
            logger.debug("Telegram native thinking draft failed: %s", exc)
        except Exception:
            logger.exception("Unexpected Telegram native thinking draft failure")
        return False

    async def _send_group_ephemeral(self) -> bool:
        bot = self._get_bot()
        receiver_user_id = self._requesting_user_id()
        chat_id = getattr(self._chat, "id", None)
        post = getattr(bot, "_post", None) if bot is not None else None
        if not callable(post) or receiver_user_id is None or chat_id is None:
            logger.debug(
                "Telegram ephemeral activity unavailable; missing bot, chat id, or requester id"
            )
            return False

        data = {
            "chat_id": chat_id,
            "receiver_user_id": receiver_user_id,
            "text": self._settings.group_ephemeral_text,
            "disable_notification": True,
        }
        thread_id = getattr(self._message, "message_thread_id", None)
        if thread_id is not None:
            data["message_thread_id"] = thread_id

        try:
            result = await post("sendMessage", data)
            ephemeral_id = self._extract_ephemeral_message_id(result)
            self._ephemeral_receiver_user_id = receiver_user_id
            self._ephemeral_message_id = ephemeral_id
            if ephemeral_id is None:
                logger.debug(
                    "Telegram ephemeral activity sent without a returned ephemeral_message_id; "
                    "it will expire client-side"
                )
            return True
        except TelegramError as exc:
            logger.debug("Telegram group ephemeral activity failed: %s", exc)
        except Exception:
            logger.exception("Unexpected Telegram group ephemeral activity failure")
        return False

    async def _delete_group_ephemeral(self) -> None:
        if self._ephemeral_message_id is None or self._ephemeral_receiver_user_id is None:
            return

        bot = self._get_bot()
        chat_id = getattr(self._chat, "id", None)
        post = getattr(bot, "_post", None) if bot is not None else None
        if not callable(post) or chat_id is None:
            return

        data = {
            "chat_id": chat_id,
            "receiver_user_id": self._ephemeral_receiver_user_id,
            "ephemeral_message_id": self._ephemeral_message_id,
        }
        try:
            await post("deleteEphemeralMessage", data)
        except TelegramError as exc:
            logger.debug("Telegram ephemeral activity delete failed: %s", exc)
        except Exception:
            logger.exception("Unexpected Telegram ephemeral activity delete failure")
        finally:
            self._ephemeral_message_id = None
            self._ephemeral_receiver_user_id = None

    def _get_bot(self):
        for owner in (self._message, self._chat):
            getter = getattr(owner, "get_bot", None)
            if callable(getter):
                try:
                    return getter()
                except RuntimeError:
                    continue
        return None

    def _requesting_user_id(self) -> int | None:
        from_user = getattr(self._message, "from_user", None)
        user_id = getattr(from_user, "id", None)
        if isinstance(user_id, bool) or not isinstance(user_id, int):
            return None
        return user_id

    @staticmethod
    def _extract_ephemeral_message_id(result) -> int | None:
        if isinstance(result, dict):
            value = result.get("ephemeral_message_id")
        else:
            value = getattr(result, "ephemeral_message_id", None)
            if value is None:
                api_kwargs = getattr(result, "api_kwargs", None)
                if isinstance(api_kwargs, dict):
                    value = api_kwargs.get("ephemeral_message_id")
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    async def _send_typing_once(self) -> None:
        try:
            thread_id = getattr(self._message, "message_thread_id", None)
            await self._chat.send_action(
                action=ChatAction.TYPING,
                message_thread_id=thread_id,
            )
        except TelegramError as exc:
            logger.debug("Telegram typing fallback failed: %s", exc)
        except Exception:
            logger.exception("Unexpected Telegram typing fallback failure")
