import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from nerdush.observability.progress import LifecycleProgress
from nerdush.transport.telegram.intake import normalize
from nerdush.transport.telegram.progress import TelegramProgress

from tests.transport.fixtures import policy, update


class API:
    def __init__(self, *, available=True):
        self.available = available
        self.started, self.updated, self.ended, self.typings = [], [], [], []

    async def begin_progress(self, message, text):
        self.started.append((message, text))
        if not self.available:
            raise RuntimeError("not supported")
        return "handle"

    async def update_progress(self, message, handle, text):
        self.updated.append((message, handle, text))
        return True

    async def end_progress(self, message, handle):
        self.ended.append((message, handle))

    async def typing(self, destination):
        self.typings.append(destination)


class TelegramProgressTests(IsolatedAsyncioTestCase):
    async def test_visual_indicator_tracks_latest_lifecycle_phase(self):
        api = API()
        message = normalize(update(language="ru"), policy())
        activity = TelegramProgress(
            api, SimpleNamespace(progress_interval_seconds=0.01), message
        )
        async with activity:
            activity.publish(
                LifecycleProgress(
                    request_key=message.request_key,
                    phase="understand_turn",
                    status="started",
                    emitted_at=0,
                )
            )
            await asyncio.sleep(0.03)
        self.assertEqual(api.started[0][1], "⏳ Обрабатываю запрос")
        self.assertEqual(api.updated[0][2], "🧭 Определяю смысл запроса")
        self.assertEqual(api.ended, [(message, "handle")])
        self.assertFalse(api.typings)

    async def test_visual_failure_falls_back_to_typing(self):
        api = API(available=False)
        message = normalize(update(), policy())
        async with TelegramProgress(
            api, SimpleNamespace(progress_interval_seconds=0.01), message
        ):
            await asyncio.sleep(0.03)
        self.assertTrue(api.started)
        self.assertTrue(api.typings)
        self.assertFalse(api.updated or api.ended)
