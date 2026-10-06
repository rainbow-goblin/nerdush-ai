from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import Self

from telegram.constants import ChatAction, ChatType, ParseMode
from telegram.error import TelegramError

from nerdush.agent.progress import ProgressEvent
from nerdush.config import TelegramActivitySettings

from .progress import ProgressTimeline
from .formatting import markdown_to_telegram_html

logger = logging.getLogger(__name__)


class TelegramActivity:
    """Best-effort, rate-limited progress surface for agent requests.

    The adapter consumes bounded graph progress events. It does not stream model
    tokens or reasoning. Clock updates are configurable and rate-limited:

    * private chats update one ephemeral ``sendMessageDraft`` draft;
    * groups/supergroups use one Bot API ephemeral text message addressed only to
      the requesting user; it is deleted when the request finishes when Telegram
      returns an ephemeral message id;
    * group/supergroup progress edits the same user-scoped ephemeral message;
    * updates are coalesced and rate-limited; if the preferred visual indicator
      cannot be sent, one ``typing`` action is used as a short-lived fallback.

    The group/supergroup path intentionally uses ``Bot._post`` so the project can
    use newly added Bot API ephemeral-message fields even when the installed PTB
    release has not yet exposed dedicated public keyword arguments/methods.

    Activity failures never fail the underlying user request.
    """

    # Initialize TelegramActivity from the supplied settings and collaborators.
    def __init__(self, message, chat, settings: TelegramActivitySettings) -> None:
        self._message = message
        self._chat = chat
        self._settings = settings
        self._draft_id: int | None = None
        self._ephemeral_message_id: int | None = None
        self._ephemeral_receiver_user_id: int | None = None
        self._visual_started = False
        self._progress_queue: asyncio.Queue[tuple[str, ProgressEvent]] = asyncio.Queue(
            maxsize=1
        )
        self._progress_task: asyncio.Task | None = None
        self._last_progress_text = ""
        self._last_progress_update = 0.0
        self._stopped = False
        language = getattr(getattr(message, "from_user", None), "language_code", "en") or "en"
        self._timeline = ProgressTimeline(settings, language)
        self._latest_event: ProgressEvent | None = None
        self._sent_progress_text = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._visual_lock = asyncio.Lock()

    # Asynchronously enter the managed context and return its active resource.
    async def __aenter__(self) -> Self:
        await self.start()
        return self

    # Asynchronously leave the managed context and release its resource.
    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.stop()

    # Start the requested value.
    async def start(self) -> None:
        if not self._settings.enabled:
            return

        self._loop = asyncio.get_running_loop()
        visual_started = False
        initial_text = ""
        if self._settings.progress_enabled and self._settings.progress_catalog:
            event = ProgressEvent.create(request_id="", phase="queued")
            self._timeline.publish(event)
            self._latest_event = event
            initial_text = self._timeline.render()
        if self._settings.spinner_enabled:
            if self._is_private_chat() and self._settings.native_draft_enabled:
                visual_started = await self._send_native_draft(initial_text)
            elif self._is_group_chat() and self._settings.group_ephemeral_enabled:
                visual_started = await self._send_group_ephemeral(initial_text)

        self._visual_started = visual_started
        self._sent_progress_text = initial_text if visual_started else ""
        if visual_started and self._settings.progress_enabled:
            self._progress_task = asyncio.create_task(
                self._progress_worker(),
                name="telegram-progress",
            )

        # One fallback action is intentionally the only extra API call when the
        # preferred visual indicator is unavailable.
        if not visual_started and self._settings.typing_enabled:
            await self._send_typing_once()

    def publish(self, event: ProgressEvent) -> None:
        """Queue the latest safe user-facing phase without blocking the graph."""

        if (
            self._stopped
            or not self._settings.enabled
            or not self._settings.progress_enabled
        ):
            return
        # Worker-thread query events re-enter the owning event loop before queue access.
        if self._loop is not None:
            try:
                owner_loop = asyncio.get_running_loop() is self._loop
            except RuntimeError:
                owner_loop = False
            if not owner_loop:
                self._loop.call_soon_threadsafe(self.publish, event)
                return
        self._timeline.publish(event)
        self._latest_event = event
        text = self._timeline.render()
        if not text or text == self._last_progress_text:
            return
        while self._progress_queue.full():
            try:
                self._progress_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._progress_queue.put_nowait((text, event))
        self._last_progress_text = text

    # Stop the requested value.
    async def stop(self, *, flush_final: bool = True) -> None:
        if self._stopped:
            return
        self._stopped = True

        if self._progress_task is not None:
            self._progress_task.cancel()
            try:
                await self._progress_task
            except asyncio.CancelledError:
                pass
            self._progress_task = None

        # The final status can arrive before the coalesced edit. Flush once so
        # completion/error never disappears merely because the request finished.
        if flush_final:
            await self.flush()

        # sendMessageDraft is a temporary private-chat preview and has no stop
        # method. Group ephemeral messages can be explicitly deleted if Telegram
        # returned an ephemeral message id.
        await self._delete_group_ephemeral()

    async def flush(self) -> None:
        """Deliver the latest status before the permanent answer replaces the draft."""
        if self._visual_started and self._latest_event is not None and self._latest_event.request_id:
            text = self._timeline.render()
            if text != self._sent_progress_text:
                await self._update_visual(text)

    # Check whether private chat.
    def _is_private_chat(self) -> bool:
        chat_type = getattr(self._chat, "type", None)
        return chat_type == ChatType.PRIVATE or chat_type == "private"

    # Check whether group chat.
    def _is_group_chat(self) -> bool:
        chat_type = getattr(self._chat, "type", None)
        return chat_type in {
            ChatType.GROUP,
            ChatType.SUPERGROUP,
            "group",
            "supergroup",
        }

    # Send native draft.
    async def _send_native_draft(self, text: str = "") -> bool:
        send_message_draft = getattr(self._chat, "send_message_draft", None)
        if not callable(send_message_draft):
            logger.debug("Telegram sendMessageDraft unavailable; using fallback activity")
            return False

        try:
            thread_id = getattr(self._message, "message_thread_id", None)
            if self._draft_id is None:
                self._draft_id = secrets.randbelow(2_147_483_646) + 1
            await send_message_draft(
                draft_id=self._draft_id,
                text=markdown_to_telegram_html(text, self._settings.message_formats),
                parse_mode=ParseMode.HTML,
                message_thread_id=thread_id,
            )
            return True
        except TelegramError as exc:
            logger.debug("Telegram native thinking draft failed: %s", exc)
        except Exception:
            logger.exception("Unexpected Telegram native thinking draft failure")
        return False

    # Produce progress worker for Telegram presentation and delivery.
    async def _progress_worker(self) -> None:
        try:
            while True:
                try:
                    text, event = await asyncio.wait_for(
                        self._progress_queue.get(), timeout=self._settings.progress_refresh_seconds
                    )
                except TimeoutError:
                    if self._latest_event is None or self._timeline.finished:
                        continue
                    event = self._latest_event
                    text = self._timeline.render()
                delay = max(
                    0.0,
                    self._settings.progress_min_interval_seconds
                    - (time.monotonic() - self._last_progress_update),
                )
                if delay:
                    await asyncio.sleep(delay)
                while not self._progress_queue.empty():
                    text, event = self._progress_queue.get_nowait()
                text = self._timeline.render()
                if text == self._sent_progress_text:
                    continue
                updated = await self._update_visual(text)
                if updated:
                    self._last_progress_update = time.monotonic()
                    latency = max(0.0, time.time() - event.emitted_at)
                    logger.info(
                        "TELEGRAM_PROGRESS request_id=%s phase=%s latency_seconds=%.3f",
                        event.request_id,
                        event.phase,
                        latency,
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unexpected Telegram progress worker failure")

    # Update visual.
    async def _update_visual(self, text: str) -> bool:
        """Serialize clock/event/final updates and avoid sending stale queued text."""
        async with self._visual_lock:
            text = self._timeline.render()
            updated = await self._update_visual_unlocked(text)
            if updated:
                self._sent_progress_text = text
                self._last_progress_update = time.monotonic()
            return updated

    async def _update_visual_unlocked(self, text: str) -> bool:
        """Update the existing draft or ephemeral message under the visual lock."""
        if self._is_private_chat() and self._draft_id is not None:
            return await self._send_native_draft(text)
        if (
            self._is_group_chat()
            and self._ephemeral_message_id is not None
            and self._ephemeral_receiver_user_id is not None
        ):
            bot = self._get_bot()
            chat_id = getattr(self._chat, "id", None)
            post = getattr(bot, "_post", None) if bot is not None else None
            if not callable(post) or chat_id is None:
                return False
            try:
                await post(
                    "editEphemeralMessageText",
                    {
                        "chat_id": chat_id,
                        "receiver_user_id": self._ephemeral_receiver_user_id,
                        "ephemeral_message_id": self._ephemeral_message_id,
                        "text": markdown_to_telegram_html(text, self._settings.message_formats),
                        "parse_mode": ParseMode.HTML,
                    },
                )
                return True
            except TelegramError as exc:
                logger.debug("Telegram ephemeral progress edit failed: %s", exc)
            except Exception:
                logger.exception("Unexpected Telegram ephemeral progress edit failure")
        return False

    # Send group ephemeral.
    async def _send_group_ephemeral(self, text: str = "") -> bool:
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
            "text": markdown_to_telegram_html(text or self._timeline.text(self._settings.progress_catalog.get("initial", {})) or self._settings.group_ephemeral_text, self._settings.message_formats),
            "parse_mode": ParseMode.HTML,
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

    # Delete group ephemeral.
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

    # Retrieve bot.
    def _get_bot(self):
        for owner in (self._message, self._chat):
            getter = getattr(owner, "get_bot", None)
            if callable(getter):
                try:
                    return getter()
                except RuntimeError:
                    continue
        return None

    # Build the requesting user id from the available state.
    def _requesting_user_id(self) -> int | None:
        from_user = getattr(self._message, "from_user", None)
        user_id = getattr(from_user, "id", None)
        if isinstance(user_id, bool) or not isinstance(user_id, int):
            return None
        return user_id

    # Extract ephemeral message id.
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

    # Send typing once.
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
