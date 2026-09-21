"""Best-effort colorful Telegram lifecycle progress without durable authority."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress

from nerdush.observability.progress import LifecycleProgress

logger = logging.getLogger(__name__)

_LABELS = {
    "ru": {
        "queued": "⏳ Обрабатываю запрос",
        "intake": "📚 Загружаю контекст",
        "understand_turn": "🧭 Определяю смысл запроса",
        "compile_plan": "🗺️ Формирую план",
        "execute_plan": "🔎 Собираю данные",
        "compose_answer": "✍️ Готовлю ответ",
        "validate_outcome": "✅ Проверяю результат",
        "persist_turn": "💾 Сохраняю диалог",
    },
    "en": {
        "queued": "⏳ Processing request",
        "intake": "📚 Loading context",
        "understand_turn": "🧭 Understanding request",
        "compile_plan": "🗺️ Building plan",
        "execute_plan": "🔎 Collecting data",
        "compose_answer": "✍️ Preparing response",
        "validate_outcome": "✅ Validating result",
        "persist_turn": "💾 Saving conversation",
    },
    "he": {
        "queued": "⏳ מעבד את הבקשה",
        "intake": "📚 טוען הקשר",
        "understand_turn": "🧭 מבין את הבקשה",
        "compile_plan": "🗺️ בונה תוכנית",
        "execute_plan": "🔎 אוסף נתונים",
        "compose_answer": "✍️ מכין תשובה",
        "validate_outcome": "✅ מאמת את התוצאה",
        "persist_turn": "💾 שומר את השיחה",
    },
    "es": {
        "queued": "⏳ Procesando la solicitud",
        "intake": "📚 Cargando contexto",
        "understand_turn": "🧭 Interpretando la solicitud",
        "compile_plan": "🗺️ Preparando el plan",
        "execute_plan": "🔎 Recopilando datos",
        "compose_answer": "✍️ Preparando la respuesta",
        "validate_outcome": "✅ Validando el resultado",
        "persist_turn": "💾 Guardando la conversación",
    },
    "pt": {
        "queued": "⏳ Processando a solicitação",
        "intake": "📚 Carregando contexto",
        "understand_turn": "🧭 Interpretando a solicitação",
        "compile_plan": "🗺️ Preparando o plano",
        "execute_plan": "🔎 Coletando dados",
        "compose_answer": "✍️ Preparando a resposta",
        "validate_outcome": "✅ Validando o resultado",
        "persist_turn": "💾 Salvando a conversa",
    },
}


class TelegramProgress:
    """Coalesce graph phases into one private draft or user-scoped group item."""

    def __init__(self, api, policy, message):
        self.api, self.policy, self.message = api, policy, message
        self.handle = None
        self.queue = asyncio.Queue(maxsize=1)
        self.worker = None
        self.typing = None
        self.last_text = ""
        self.last_update = 0.0

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.stop()

    def text(self, phase):
        return _LABELS.get(self.message.language, _LABELS["en"]).get(phase, "")

    async def start(self):
        initial = self.text("queued")
        try:
            self.handle = await asyncio.wait_for(
                self.api.begin_progress(self.message, initial), timeout=2
            )
        except Exception:  # Visual progress is advisory.
            logger.debug("Telegram visual progress unavailable", exc_info=True)
        if self.handle is not None:
            self.last_text = initial
            self.last_update = time.monotonic() - self.policy.progress_interval_seconds
            self.worker = asyncio.create_task(self._updates())
        else:
            self.typing = asyncio.create_task(self._typing())

    def publish(self, event: LifecycleProgress):
        if event.status != "started" or event.request_key != self.message.request_key:
            return
        text = self.text(event.phase)
        if not text or text == self.last_text:
            return
        while self.queue.full():
            with suppress(asyncio.QueueEmpty):
                self.queue.get_nowait()
        self.queue.put_nowait(text)
        self.last_text = text

    async def _updates(self):
        while True:
            text = await self.queue.get()
            delay = max(0, self.policy.progress_interval_seconds
                        - (time.monotonic() - self.last_update))
            if delay:
                await asyncio.sleep(delay)
            while not self.queue.empty():
                text = self.queue.get_nowait()
            try:
                changed = await asyncio.wait_for(
                    self.api.update_progress(self.message, self.handle, text), timeout=2
                )
                if changed:
                    self.last_update = time.monotonic()
            except Exception:  # A failed indicator must not fail the request.
                logger.debug("Telegram progress update failed", exc_info=True)

    async def _typing(self):
        while True:
            with suppress(Exception):
                await asyncio.wait_for(self.api.typing(self.message.destination), timeout=2)
            await asyncio.sleep(self.policy.progress_interval_seconds)

    async def stop(self):
        for task in (self.worker, self.typing):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        if self.handle is not None:
            with suppress(Exception):
                await asyncio.wait_for(
                    self.api.end_progress(self.message, self.handle), timeout=2
                )
