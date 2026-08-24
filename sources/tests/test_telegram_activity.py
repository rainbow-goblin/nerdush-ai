import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

from nerdush.config import TelegramActivitySettings
from nerdush.telegram.activity import TelegramActivity
from telegram.constants import ChatAction, ChatType
from telegram.error import TelegramError


def test_private_activity_uses_one_native_thinking_draft_without_heartbeat() -> None:
    async def exercise() -> None:
        source_message = SimpleNamespace(message_thread_id=77)
        chat = SimpleNamespace(
            type=ChatType.PRIVATE,
            send_message_draft=AsyncMock(return_value=True),
            send_action=AsyncMock(),
        )
        settings = TelegramActivitySettings()

        async with TelegramActivity(source_message, chat, settings):
            await asyncio.sleep(0.01)

        chat.send_message_draft.assert_awaited_once()
        kwargs = chat.send_message_draft.await_args.kwargs
        assert kwargs["draft_id"] != 0
        assert kwargs["text"] == ""
        assert kwargs["message_thread_id"] == 77
        chat.send_action.assert_not_awaited()

    asyncio.run(exercise())


def test_group_activity_uses_one_user_scoped_ephemeral_message_and_deletes_it() -> None:
    async def exercise() -> None:
        bot = SimpleNamespace(
            _post=AsyncMock(
                side_effect=[
                    {"ephemeral_message_id": 12345},
                    True,
                ]
            )
        )
        source_message = SimpleNamespace(
            message_thread_id=77,
            from_user=SimpleNamespace(id=392865341),
            get_bot=lambda: bot,
        )
        chat = SimpleNamespace(
            id=-1002297313639,
            type=ChatType.SUPERGROUP,
            send_action=AsyncMock(),
        )
        settings = TelegramActivitySettings()

        async with TelegramActivity(source_message, chat, settings):
            # Waiting must not create periodic editMessageText/sendChatAction calls.
            await asyncio.sleep(0.05)

        assert bot._post.await_args_list == [
            call(
                "sendMessage",
                {
                    "chat_id": -1002297313639,
                    "receiver_user_id": 392865341,
                    "text": "⏳",
                    "disable_notification": True,
                    "message_thread_id": 77,
                },
            ),
            call(
                "deleteEphemeralMessage",
                {
                    "chat_id": -1002297313639,
                    "receiver_user_id": 392865341,
                    "ephemeral_message_id": 12345,
                },
            ),
        ]
        chat.send_action.assert_not_awaited()

    asyncio.run(exercise())


def test_group_activity_without_ephemeral_id_does_not_send_periodic_calls() -> None:
    async def exercise() -> None:
        bot = SimpleNamespace(_post=AsyncMock(return_value={"message_id": 1}))
        source_message = SimpleNamespace(
            message_thread_id=None,
            from_user=SimpleNamespace(id=392865341),
            get_bot=lambda: bot,
        )
        chat = SimpleNamespace(
            id=-1002297313639,
            type=ChatType.GROUP,
            send_action=AsyncMock(),
        )
        settings = TelegramActivitySettings()

        async with TelegramActivity(source_message, chat, settings):
            await asyncio.sleep(0.05)

        bot._post.assert_awaited_once_with(
            "sendMessage",
            {
                "chat_id": -1002297313639,
                "receiver_user_id": 392865341,
                "text": "⏳",
                "disable_notification": True,
            },
        )
        chat.send_action.assert_not_awaited()

    asyncio.run(exercise())


def test_activity_falls_back_to_one_typing_action_when_ephemeral_is_rejected() -> None:
    async def exercise() -> None:
        bot = SimpleNamespace(
            _post=AsyncMock(side_effect=TelegramError("ephemeral not permitted"))
        )
        source_message = SimpleNamespace(
            message_thread_id=None,
            from_user=SimpleNamespace(id=392865341),
            get_bot=lambda: bot,
        )
        chat = SimpleNamespace(
            id=-1002297313639,
            type=ChatType.SUPERGROUP,
            send_action=AsyncMock(),
        )
        settings = TelegramActivitySettings()

        async with TelegramActivity(source_message, chat, settings):
            await asyncio.sleep(0.01)

        chat.send_action.assert_awaited_once_with(
            action=ChatAction.TYPING,
            message_thread_id=None,
        )

    asyncio.run(exercise())


def test_activity_can_be_disabled_without_telegram_calls() -> None:
    async def exercise() -> None:
        bot = SimpleNamespace(_post=AsyncMock())
        source_message = SimpleNamespace(
            message_thread_id=None,
            from_user=SimpleNamespace(id=392865341),
            get_bot=lambda: bot,
        )
        chat = SimpleNamespace(
            id=392865341,
            type=ChatType.PRIVATE,
            send_message_draft=AsyncMock(),
            send_action=AsyncMock(),
        )
        settings = TelegramActivitySettings(enabled=False)

        async with TelegramActivity(source_message, chat, settings):
            await asyncio.sleep(0)

        chat.send_message_draft.assert_not_awaited()
        chat.send_action.assert_not_awaited()
        bot._post.assert_not_awaited()

    asyncio.run(exercise())
