import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

from nerdush.agent.progress import ProgressEvent
from nerdush.config import TelegramActivitySettings
from nerdush.telegram.activity import TelegramActivity
from telegram.constants import ChatAction, ChatType
from telegram.error import TelegramError


# Regression case: private activity uses one native thinking draft without heartbeat.
def test_private_activity_uses_one_native_thinking_draft_without_heartbeat() -> None:
    # Set up the test scenario for exercise.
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


# Regression case: group activity uses one user scoped ephemeral message and deletes it.
def test_group_activity_uses_one_user_scoped_ephemeral_message_and_deletes_it() -> None:
    # Set up the test scenario for exercise.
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
                    "text": "Processing request…",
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


# Regression case: group activity without ephemeral id does not send periodic calls.
def test_group_activity_without_ephemeral_id_does_not_send_periodic_calls() -> None:
    # Set up the test scenario for exercise.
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
                "text": "Processing request…",
                "disable_notification": True,
            },
        )
        chat.send_action.assert_not_awaited()

    asyncio.run(exercise())


# Regression case: activity falls back to one typing action when ephemeral is rejected.
def test_activity_falls_back_to_one_typing_action_when_ephemeral_is_rejected() -> None:
    # Set up the test scenario for exercise.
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


# Regression case: activity can be disabled without telegram calls.
def test_activity_can_be_disabled_without_telegram_calls() -> None:
    # Set up the test scenario for exercise.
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


# Regression case: private activity coalesces graph progress into one draft.
def test_private_activity_coalesces_graph_progress_into_one_draft() -> None:
    # Set up the test scenario for exercise.
    async def exercise() -> None:
        source_message = SimpleNamespace(message_thread_id=77)
        chat = SimpleNamespace(
            type=ChatType.PRIVATE,
            send_message_draft=AsyncMock(return_value=True),
            send_action=AsyncMock(),
        )
        settings = TelegramActivitySettings(progress_min_interval_seconds=0.1)

        async with TelegramActivity(source_message, chat, settings) as activity:
            activity.publish(
                ProgressEvent.create(request_id="request-1", phase="queued")
            )
            activity.publish(
                ProgressEvent.create(
                    request_id="request-1", phase="loading_context"
                )
            )
            await asyncio.sleep(0.02)

        assert chat.send_message_draft.await_count == 2
        first, progress_call = chat.send_message_draft.await_args_list
        assert first.kwargs["text"] == ""
        assert progress_call.kwargs["text"] == "📚 Loading context"
        assert progress_call.kwargs["draft_id"] == first.kwargs["draft_id"]

    asyncio.run(exercise())


# Regression case: group activity rate limits ephemeral progress edits.
def test_group_activity_rate_limits_ephemeral_progress_edits() -> None:
    # Set up the test scenario for exercise.
    async def exercise() -> None:
        bot = SimpleNamespace(
            _post=AsyncMock(
                side_effect=[
                    {"ephemeral_message_id": 12345},
                    True,
                    True,
                ]
            )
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
        settings = TelegramActivitySettings(progress_min_interval_seconds=0.1)

        async with TelegramActivity(source_message, chat, settings) as activity:
            activity.publish(
                ProgressEvent.create(request_id="request-1", phase="queued")
            )
            activity.publish(
                ProgressEvent.create(request_id="request-1", phase="routing")
            )
            await asyncio.sleep(0.02)

        assert bot._post.await_args_list == [
            call(
                "sendMessage",
                {
                    "chat_id": -1002297313639,
                    "receiver_user_id": 392865341,
                    "text": "Processing request…",
                    "disable_notification": True,
                },
            ),
            call(
                "editEphemeralMessageText",
                {
                    "chat_id": -1002297313639,
                    "receiver_user_id": 392865341,
                    "ephemeral_message_id": 12345,
                    "text": "🧭 Selecting route",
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

    asyncio.run(exercise())


# Regression case: activity renders safe inner tool progress details.
def test_activity_renders_safe_inner_tool_progress_details() -> None:
    evidence = ProgressEvent.create(
        request_id="request-1",
        phase="collecting_evidence",
        current=3,
    )
    delegation = ProgressEvent.create(
        request_id="request-1",
        phase="delegating",
        detail="E3",
    )
    unsafe_detail = ProgressEvent.create(
        request_id="request-1",
        phase="delegating",
        detail="host=node2",
    )

    assert TelegramActivity._render_progress(evidence) == (
        "🔎 Collecting evidence · source 3"
    )
    assert TelegramActivity._render_progress(delegation) == (
        "🧠 Consulting specialist model · E3"
    )
    assert TelegramActivity._render_progress(unsafe_detail) == (
        "🧠 Consulting specialist model"
    )


# Regression case: progress labels do not use hourglass.
def test_progress_labels_do_not_use_hourglass() -> None:
    assert TelegramActivity._render_progress(
        ProgressEvent.create(request_id="request-1", phase="queued")
    ) == "Processing request"
