import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
import yaml
from nerdush.agent.progress import ProgressEvent
from nerdush.config import TelegramActivitySettings
from nerdush.telegram.activity import TelegramActivity
from nerdush.telegram.progress import ProgressTimeline
from telegram.constants import ChatAction, ChatType
from telegram.error import TelegramError


@pytest.fixture(autouse=True)
def progress_catalog(monkeypatch):
    """Exercise the same YAML presentation policy as the runtime."""
    catalog = yaml.safe_load((Path(__file__).parents[1] / "YAML/presentation/progress.yml").read_text())
    original = TelegramActivitySettings.__init__
    def initialize(self, **kwargs):
        kwargs.setdefault("progress_catalog", catalog)
        original(self, **kwargs)
    monkeypatch.setattr(TelegramActivitySettings, "__init__", initialize)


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
        assert "📥 Waiting for execution" in kwargs["text"]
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
                    "parse_mode": "HTML", "text": bot._post.await_args_list[0].args[1]["text"],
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
                "parse_mode": "HTML", "text": bot._post.await_args_list[0].args[1]["text"],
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
        assert "📥 Waiting for execution" in first.kwargs["text"]
        assert "📥 Waiting for execution" not in progress_call.kwargs["text"]
        assert "\n" not in progress_call.kwargs["text"]
        assert "📚 Loading context" in progress_call.kwargs["text"]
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
                    "parse_mode": "HTML", "text": bot._post.await_args_list[0].args[1]["text"],
                    "disable_notification": True,
                },
            ),
            call(
                "editEphemeralMessageText",
                {
                    "chat_id": -1002297313639,
                    "receiver_user_id": 392865341,
                    "ephemeral_message_id": 12345,
                    "parse_mode": "HTML", "text": bot._post.await_args_list[1].args[1]["text"],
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
        assert "🧭 Routing request" in bot._post.await_args_list[1].args[1]["text"]

    asyncio.run(exercise())


def test_timeline_localizes_and_preserves_completed_parallel_operations():
    timeline = ProgressTimeline(TelegramActivitySettings(), "ru")
    for identity in ("first", "second"):
        timeline.publish(ProgressEvent.create(request_id="r", phase="collecting_evidence",
                         operation_id=identity, metadata={"tool": identity, "prompt": "secret"}))
    timeline.publish(ProgressEvent.create(request_id="r", phase="collecting_evidence",
                     status="completed", operation_id="second", elapsed_seconds=0.25,
                     metadata={"tool": "second", "rows": 78}))
    text = timeline.render()
    assert "first" not in text
    assert "\n" not in text
    assert "✅ 🛠 Выполнение инструмента · second" in text
    assert "строк: 78" in text
    assert "secret" not in text
    assert list(timeline.rows) == ["first", "second"]


def test_timeline_repeated_model_calls_and_retry_are_distinct():
    timeline = ProgressTimeline(TelegramActivitySettings(), "en")
    for identity, attempt in (("a", 1), ("b", 2)):
        timeline.publish(ProgressEvent.create(request_id="r", phase="model_call",
                         operation_id=identity, status="completed",
                         metadata={"model": "gpt-6-luna", "attempt": attempt}))
        assert ("🧠" if attempt == 1 else "🔁") + " Calling model" in timeline.render()
        assert "\n" not in timeline.render()
    timeline.publish(ProgressEvent.create(request_id="r", phase="retry_wait", operation_id="wait",
                     metadata={"reason": "rate_limited", "delay_seconds": 3.5, "attempt": 3}))
    text = timeline.render()
    assert "Calling model" not in text
    assert "\n" not in text
    assert "🔁 Waiting before retry" in text
    assert "Provider rate limit" in text and "wait: 3.50 s" in text
    assert len(timeline.rows) == 3


def test_timeline_detected_language_updates_all_retained_rows():
    timeline = ProgressTimeline(TelegramActivitySettings(), "en")
    timeline.publish(ProgressEvent.create(request_id="r", phase="loading_context"))
    timeline.publish(ProgressEvent.create(request_id="r", phase="loading_context", node="detect_language",
                     status="completed", metadata={"language": "he"}))
    assert "זיהוי שפת התשובה" in timeline.render()
    assert "Loading context" not in timeline.render()


def test_timeline_bounds_history_without_hiding_active_operations():
    settings = TelegramActivitySettings(progress_history_rows=5, progress_max_chars=500)
    timeline = ProgressTimeline(settings, "en")
    timeline.publish(ProgressEvent.create(request_id="r", phase="model_call", operation_id="active"))
    for i in range(12):
        timeline.publish(ProgressEvent.create(request_id="r", phase="topology_query", operation_id=str(i),
                         status="completed", metadata={"rows": i}))
    assert "active" in timeline.rows
    assert len(timeline.rows) == 5
    assert len(timeline.render()) <= 500
    assert "Earlier operations:" not in timeline.render()
    assert "Calling model" not in timeline.render()
    assert "\n" not in timeline.render()


def test_timeline_request_failure_closes_active_operations():
    timeline = ProgressTimeline(TelegramActivitySettings(), "ru")
    timeline.publish(ProgressEvent.create(request_id="r", phase="model_call", operation_id="active"))
    timeline.publish(ProgressEvent.create(request_id="r", phase="completed", status="failed"))
    assert timeline.finished
    assert timeline.rows["active"].event.status == "failed"
    assert "⚠️ 🏁" in timeline.render()


def test_activity_final_flush_keeps_fast_completed_stages():
    async def exercise():
        chat = SimpleNamespace(type=ChatType.PRIVATE, send_message_draft=AsyncMock(return_value=True))
        source = SimpleNamespace(message_thread_id=None)
        async with TelegramActivity(source, chat, TelegramActivitySettings()) as activity:
            activity.publish(ProgressEvent.create(request_id="r", phase="model_call", operation_id="m"))
            activity.publish(ProgressEvent.create(request_id="r", phase="model_call", operation_id="m", status="completed"))
            activity.publish(ProgressEvent.create(request_id="r", phase="completed", status="completed"))
        text = chat.send_message_draft.await_args.kwargs["text"]
        assert "✅ 🏁 Request finished" in text
        assert "Calling model" not in text and "\n" not in text
    asyncio.run(exercise())


def test_activity_worker_thread_events_reenter_owning_loop():
    async def exercise():
        chat = SimpleNamespace(type=ChatType.PRIVATE, send_message_draft=AsyncMock(return_value=True))
        source = SimpleNamespace(message_thread_id=None)
        async with TelegramActivity(source, chat, TelegramActivitySettings()) as activity:
            event = ProgressEvent.create(request_id="r", phase="topology_query", operation_id="sql",
                                         status="completed", metadata={"rows": 78})
            await asyncio.to_thread(activity.publish, event)
            await asyncio.sleep(0)
            assert "sql" in activity._timeline.rows
        assert "rows: 78" in chat.send_message_draft.await_args.kwargs["text"]
    asyncio.run(exercise())


def test_timeline_clock_refresh_does_not_invent_stages(monkeypatch):
    import nerdush.telegram.progress as module
    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    timeline = ProgressTimeline(TelegramActivitySettings(), "ru")
    timeline.publish(ProgressEvent.create(request_id="r", phase="model_call", operation_id="m"))
    first = timeline.render()
    clock[0] += 5
    assert timeline.render() != first
    assert "5.0 с" in timeline.render() and len(timeline.rows) == 1


@pytest.mark.parametrize("language", ["en", "ru", "he", "es", "pt"])
def test_progress_policy_covers_each_runtime_stage(language):
    settings = TelegramActivitySettings()
    from nerdush.agent.progress import _NODE_PHASES
    for name in ("load_context", "detect_language", "route_request", "prepare_prompt",
                 "respond", "execute_action", "present_answer", "persist"):
        assert name in settings.progress_catalog["stages"]
        timeline = ProgressTimeline(settings, language)
        timeline.publish(ProgressEvent.create(request_id="r", phase=_NODE_PHASES[name], node=name))
        assert settings.progress_catalog["stages"][name]["label"][language] in timeline.render()


