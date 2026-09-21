"""Transport control commands and the sole typed lifecycle entry point."""

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
import logging
import time

from nerdush.contracts.lifecycle import RunIdentity, TurnResume, TurnState
from nerdush.contracts.memory_runtime import dynamics
from nerdush.contracts.persistence import ApprovalGrant
from nerdush.storage.redis import RedisError
from nerdush.observability.logging import diagnostics

from .intake import authorized, normalize
from .wire import SendRejected, WirePart

logger = logging.getLogger(__name__)

MESSAGES = {
    "hello": ("🟢 Nerdush AI работает\n🟢 Redis доступен\n🟢 NLP скомпилирован и готов",
        "🟢 Nerdush AI is online\n🟢 Redis is available\n🟢 NLP is compiled and ready",
        "🟢 Nerdush AI מקוון\n🟢 Redis זמין\n🟢 NLP מהודר ומוכן",
        "🟢 Nerdush AI está en línea\n🟢 Redis está disponible\n🟢 NLP está compilado y listo",
        "🟢 Nerdush AI está online\n🟢 Redis está disponível\n🟢 NLP está compilado e pronto"),
    "help": ("Команды", "Commands", "פקודות", "Comandos", "Comandos"),
    "closed": ("Диалог завершён.", "Conversation closed.", "השיחה הסתיימה.", "Conversación finalizada.", "Conversa encerrada."),
    "new": ("Начат новый диалог.", "New conversation started.", "נפתחה שיחה חדשה.", "Nueva conversación iniciada.", "Nova conversa iniciada."),
    "instruction": ("Добавьте свой вопрос к материалу. Содержимое вложений ещё не прочитано.",
        "Add your own question about the material. Attachment content has not been read.",
        "הוסיפו שאלה משלכם על החומר. תוכן הקבצים טרם נקרא.",
        "Añade tu pregunta sobre el material. El contenido de los archivos aún no se ha leído.",
        "Adicione sua pergunta sobre o material. O conteúdo dos arquivos ainda não foi lido."),
    "unsupported": ("Команда не подключена.", "Command unavailable.", "הפקודה אינה זמינה.",
        "Comando no disponible.", "Comando indisponível."),
    "error": ("Запрос не завершён. Проверьте /chat_status перед повторной попыткой.",
        "Request did not complete. Check /chat_status before trying again.", "הבקשה לא הושלמה. בדקו /chat_status לפני ניסיון נוסף.",
        "La solicitud no se completó. Consulta /chat_status antes de reintentar.", "A solicitação não foi concluída. Consulte /chat_status antes de tentar novamente."),
    "approval": ("Требуется подтверждение плана", "Plan approval required", "נדרש אישור לתוכנית", "Se requiere aprobar el plan", "É necessária a aprovação do plano"),
    "none": ("Нет ожидающих подтверждения действий.", "No actions awaiting approval.", "אין פעולות הממתינות לאישור.",
             "No hay acciones pendientes de aprobación.", "Não há ações aguardando aprovação."),
    "invalid": ("Подтверждение недействительно или истекло.",
        "Approval is invalid or expired.", "האישור אינו תקף או שפג תוקפו.",
        "La aprobación no es válida o ha caducado.", "A aprovação é inválida ou expirou."),
    "rejected": ("Действие отклонено.", "Action rejected.", "הפעולה נדחתה.", "Acción rechazada.", "Ação rejeitada."),
    "unknown": ("Результат неизвестен; требуется проверка. Автоматического повтора не будет.",
        "Outcome unknown; reconciliation is required. It will not be retried automatically.",
        "התוצאה אינה ידועה; נדרשת בדיקה. לא יתבצע ניסיון חוזר אוטומטי.",
        "Resultado desconocido; se requiere verificación. No se reintentará automáticamente.",
        "Resultado desconhecido; é necessária verificação. Não haverá repetição automática."),
}
LANGUAGES = ("ru", "en", "he", "es", "pt")

STATUS_TEXT = {
    "title": ("💬 Диалог", "💬 Conversation", "💬 שיחה", "💬 Conversación", "💬 Conversa"),
    "active": ("активен", "active", "פעילה", "activa", "ativa"),
    "closed_status": ("завершён", "closed", "הסתיימה", "finalizada", "encerrada"),
    "turns": ("Ходы", "Turns", "סבבים", "Turnos", "Turnos"),
    "active_segment": ("в активном сегменте", "in active segment", "במקטע הפעיל", "en el segmento activo", "no segmento ativo"),
    "archive": ("Архив", "Archive", "ארכיון", "Archivo", "Arquivo"),
    "ready": ("готово", "ready", "מוכן", "listos", "prontos"),
    "queued": ("в очереди", "queued", "בתור", "en cola", "na fila"),
    "problems": ("проблем", "problems", "בעיות", "problemas", "problemas"),
    "recalled": ("Вспомнено из архива", "Recalled from archive", "נשלף מהארכיון", "Recuperados del archivo", "Recuperados do arquivo"),
    "cache": ("🧠 LLM-кэш", "🧠 LLM cache", "🧠 מטמון LLM", "🧠 Caché LLM", "🧠 Cache LLM"),
    "available": ("доступен", "available", "זמין", "disponible", "disponível"),
    "unavailable": ("недоступен", "unavailable", "לא זמין", "no disponible", "indisponível"),
    "attempts": ("Попытки", "Attempts", "ניסיונות", "Intentos", "Tentativas"),
    "cached": ("Кэшировано", "Cached", "נשמר במטמון", "En caché", "Em cache"),
    "input_tokens": ("входных токенов", "input tokens", "אסימוני קלט", "tokens de entrada", "tokens de entrada"),
    "last_call": ("Последний вызов", "Last call", "קריאה אחרונה", "Última llamada", "Última chamada"),
    "hit": ("попадание", "hit", "פגיעה", "acierto", "acerto"),
    "partial": ("частичное попадание", "partial hit", "פגיעה חלקית", "acierto parcial", "acerto parcial"),
    "miss": ("промах", "miss", "החטאה", "fallo", "falha"),
    "no_data": ("нет данных", "no data", "אין נתונים", "sin datos", "sem dados"),
    "last_request": ("⏱ Последний запрос", "⏱ Last request", "⏱ בקשה אחרונה", "⏱ Última solicitud", "⏱ Última solicitação"),
    "completed": ("выполнен", "completed", "הושלמה", "completada", "concluída"),
    "queue": ("Очередь", "Queue", "תור", "Cola", "Fila"),
    "approvals": ("подтверждения", "approvals", "אישורים", "aprobaciones", "aprovações"),
    "unknown_results": ("неизвестный результат", "unknown outcome", "תוצאה לא ידועה", "resultado desconocido", "resultado desconhecido"),
    "delivery": ("Доставка", "Delivery", "מסירה", "Entrega", "Entrega"),
}


def words(message, code):
    return MESSAGES[code][LANGUAGES.index(message.language)]


def status_word(message, code):
    return STATUS_TEXT[code][LANGUAGES.index(message.language)]


def identity(admission):
    return RunIdentity(scope=admission.scope, request_key=admission.message.request_key, actor_id=admission.message.actor_id)


class TelegramTransport:
    def __init__(self, *, store, memory, intake, lifecycle, api, policy,
                 language_detector=None, clock=lambda: datetime.now(timezone.utc)):
        self.store, self.memory, self.intake, self.lifecycle = store, memory, intake, lifecycle
        self.api, self.policy, self.clock = api, policy, clock
        self.language_detector = language_detector
        self.timings, self.model_cache = None, None

    def ingest(self, update):
        message = normalize(update, self.policy)
        if (message is not None and message.command is None
                and message.user_text.strip() and self.language_detector is not None):
            language, confidence = self.language_detector.detect(message.user_text)
            message = message.model_copy(update={"language": language,
                                                 "language_confidence": confidence})
            identity = (f" request_key={message.request_key}"
                        if diagnostics().request_ids else "")
            logger.debug("TELEGRAM_LANGUAGE_DETECTED language=%s confidence=%s%s",
                         language, confidence, identity)
        if message is not None:
            identity = (f" request_key={message.request_key}"
                        if diagnostics().request_ids else "")
            logger.debug("TELEGRAM_REQUEST_ADMITTED command=%s language=%s%s",
                         message.command or "text", message.language, identity)
        return None if message is None else self.store.receive(message)

    async def delivery_allowed(self, turn):
        admission = self.store.get(turn.request_key)
        return (admission is not None and admission.request is not None and admission.request.input == turn
                and authorized(admission.message, self.policy))

    def _finish(self, admission, *, notice=None, **changes):
        return self.store.save(admission, admission.model_copy(update={"status": "done", "notice": notice, **changes}), notice=notice)

    async def recover_committed(self, key):
        admission = self.store.get(key)
        if admission is None or admission.request is None or admission.receipt is not None:
            return admission
        record = await self.memory.committed(admission.scope, key)
        if record is None:
            return admission
        if record.commit.input != admission.request.input:
            raise ValueError("recovered_commit_input_mismatch")
        return self._finish(admission, receipt=record.receipt)

    async def reconcile_unresolved(self, key):
        """Resolve interrupted work without automatically executing it again."""
        admission = await self.recover_committed(key)
        if admission is None or admission.status not in {'running', 'unknown'}:
            return admission
        result = self.store.finish_unresolved(
            key, words(admission.message, "unknown"))
        policy = diagnostics()
        identity = f" request_key={key}" if policy.request_ids else ""
        logger.warning(
            "TELEGRAM_REQUEST_RECONCILED from_status=%s to_status=%s%s",
            admission.status, result.status, identity,
        )
        return result

    @asynccontextmanager
    async def _progress(self, message):
        async def pulse():
            while True:
                if not authorized(message, self.policy):
                    return
                with suppress(Exception):
                    await asyncio.wait_for(self.api.typing(message.destination), timeout=2)
                await asyncio.sleep(self.policy.progress_interval_seconds)
        task = asyncio.create_task(pulse())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def process(self, key):
        admission = await self.recover_committed(key)
        if admission is None or admission.status != "pending":
            return admission
        admission = self.store.claim(key)
        if admission is None:
            return self.store.get(key)
        return await self.process_claimed(admission)

    async def process_claimed(self, admission):
        key = admission.message.request_key
        if admission.status != "running" or self.store.get(key) != admission:
            raise ValueError("telegram_claim_changed_before_processing")
        policy = diagnostics()
        identity = f" request_key={key}" if policy.request_ids else ""
        started = time.perf_counter()
        logger.info("TELEGRAM_REQUEST_START%s", identity)
        if (self.timings is None or admission.message.command == "hello"
                or not authorized(admission.message,self.policy)):
            result = await self._process_claimed(admission)
        else:
            with self.timings.measure(admission.message.thread_id,key) as timing:
                result = await self._process_claimed(admission)
                timing['status'] = result.status
        elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                   if policy.timings else "")
        logger.info("TELEGRAM_REQUEST_COMPLETE status=%s%s%s",
                    result.status if result is not None else "missing", elapsed, identity)
        return result

    async def _process_claimed(self, admission):
        key = admission.message.request_key
        try:
            message = admission.message
            if not authorized(message, self.policy):
                return self._finish(admission)
            if message.command in getattr(self.intake, "fast_commands", ()):
                return await self._command(admission)
            await self.memory.open(admission.scope)
            if message.command and message.command not in getattr(self.intake, "turn_commands", ()):
                return await self._command(admission)
            if not message.user_text.strip():
                return self._finish(admission, notice=words(message, "instruction"))
            request = await self.intake.prepare(message, admission.scope)
            admission = self.store.save(admission, admission.model_copy(update={"request": request}))
            # The durable admission was written before ANY lifecycle effect.
            async with self._progress(message):
                state = TurnState.model_validate(await self.lifecycle.run(request))
            return await self._result(admission, state)
        except asyncio.CancelledError:
            current = self.store.get(key)
            if current is not None and current.status == "running":
                self.store.save(current, current.model_copy(update={"status": "unknown"}))
                logger.warning(
                    "TELEGRAM_REQUEST_STATE from_status=running "
                    "to_status=unknown reason=cancelled"
                )
            raise
        except Exception as error:
            policy = diagnostics()
            identity = f" request_key={key}" if policy.request_ids else ""
            logger.error("TELEGRAM_REQUEST_FAILED error_type=%s%s",
                         type(error).__name__, identity,
                         exc_info=policy.exception_tracebacks)
            current = await self.recover_committed(key)
            if current.status == "done":
                return current
            if current.request is None and current.message.command is None:
                return self._finish(current, notice=words(current.message, "error"))
            result = self.store.save(current, current.model_copy(
                update={"status": "unknown", "notice": words(current.message, "error")}),
                notice=words(current.message, "error"))
            logger.warning(
                "TELEGRAM_REQUEST_STATE from_status=%s to_status=unknown "
                "reason=processing_error%s",
                current.status, identity,
            )
            return result

    async def _result(self, admission, state):
        if state.request != admission.request:
            raise ValueError("transport_lifecycle_binding_mismatch")
        if state.status == "completed":
            record = await self.memory.committed(admission.scope, admission.message.request_key)
            if record is None or record.commit.input != admission.request.input or record.receipt != state.receipt:
                raise ValueError("transport_requires_canonical_receipt")
            return self._finish(admission, state=state, receipt=record.receipt)
        if state.status == "waiting_approval":
            updated = admission.model_copy(update={"state": state, "status": "waiting_approval"})
            return self.store.save(admission, updated, notice=self._approval_text(updated))
        if state.status == "failed":
            recovered = await self.recover_committed(admission.message.request_key)
            if recovered.receipt:
                return recovered
            return self.store.save(admission, admission.model_copy(update={"state": state, "status": "unknown"}),
                                   notice=words(admission.message, "unknown"))
        return self._finish(admission, state=state, notice=words(admission.message, "rejected" if state.status == "cancelled" else "error"))

    def _approval_text(self, admission):
        state = admission.state
        targets = ", ".join(t.canonical_name for t in state.plan.targets)
        challenge = state.approval_request.challenge_id
        # Show exact action identifiers and target scope, never an LLM-generated confirmation.
        actions = "\n".join(s.binding_id + " " + s.arguments.encoded for s in state.plan.steps
                            if s.operation == "action" or s.binding_id in state.plan.mutating_tools)
        return (f"{words(admission.message, 'approval')}\n{actions}\n{targets}\n"
                f"Plan: {state.plan.fingerprint()}\nChallenge: {challenge}")

    async def _command(self, admission):
        message, command = admission.message, admission.message.command
        if command == "hello":
            # Reaching this path proves Telegram polling and Redis admission.
            # Polling starts only after the compiled NLP service is ready.
            notice = words(message, "hello")
        elif command in getattr(self.intake, "fast_commands", ()) and hasattr(self.intake, "fast_command"):
            notice = await self.intake.fast_command(command, message.command_argument, message.language)
        elif command == 'system_profile' and hasattr(self.intake,'profile_command'):
            notice = self.intake.profile_command(message.command_argument,message.thread_id)
        elif command in {"chat_new", "chat_end"}:
            snapshot = await self.memory.load(admission.scope)
            await self.memory.close(admission.scope, expected=snapshot.fingerprint(), operation_key=message.request_key)
            self.store.end_session(admission, replace=command == "chat_new")
            notice = words(message, "new" if command == "chat_new" else "closed")
        elif command == "chat_status":
            notice = await self._chat_status(admission)
        elif command == "action_status":
            barriers = self.store.barriers(message.thread_id)
            waiting = tuple(b for b in barriers if b.status == "waiting_approval")
            notice = "\n\n".join(self._approval_text(b) for b in waiting) if waiting else words(message, "none")
        elif command in {"action_approve", "action_reject"}:
            return await self._decision(admission, self.store.barriers(message.thread_id))
        else:
            notice = words(message, "unsupported")
        return self._finish(admission, notice=notice)

    async def _chat_status(self, admission):
        message, scope = admission.message, admission.scope
        snapshot = await self.memory.load(scope)
        state = dynamics(snapshot)
        delivery, archive = await asyncio.gather(
            self.memory.jobs(scope, "delivery"), self.memory.jobs(scope, "archive"))
        counts = self.store.status_counts(message.thread_id, exclude=message.request_key)

        archive_ready = sum(job.status == "done" for job in archive)
        archive_queued = sum(job.status in {"pending", "running"} for job in archive)
        archive_problems = sum(job.status in {"failed", "unknown"} for job in archive)
        delivery_queued = sum(job.status in {"pending", "running"} for job in delivery)
        delivery_problems = sum(job.status in {"failed", "unknown"} for job in delivery)
        delivery_text = "OK" if not delivery_queued and not delivery_problems else (
            f'{delivery_queued} {status_word(message, "queued")}, '
            f'{delivery_problems} {status_word(message, "problems")}')

        turns = state.next_sequence if state is not None else len(snapshot.turns)
        conversation = status_word(message, "closed_status" if state is not None and state.closed else "active")
        lines = [
            f'{status_word(message, "title")}: {conversation}',
            f'{status_word(message, "turns")}: {turns} ({status_word(message, "active_segment")}: {len(snapshot.turns)})',
            (f'{status_word(message, "archive")}: {archive_ready} {status_word(message, "ready")}, '
             f'{archive_queued} {status_word(message, "queued")}, '
             f'{archive_problems} {status_word(message, "problems")}'),
            f'{status_word(message, "recalled")}: {len(snapshot.retrieved_segments)}',
            "",
            *await self._cache_status(message, scope),
            "",
            self._last_request_status(message),
            (f'{status_word(message, "queue")}: {counts.get("pending", 0) + counts.get("running", 0)}; '
             f'{status_word(message, "approvals")}: {counts.get("waiting_approval", 0)}; '
             f'{status_word(message, "unknown_results")}: {counts.get("unknown", 0)}'),
            f'{status_word(message, "delivery")}: {delivery_text}',
        ]
        if counts.get("unknown", 0):
            lines.extend(("", words(message, "unknown")))
        return "\n".join(lines)

    async def _cache_status(self, message, scope):
        title = status_word(message, "cache")
        if self.model_cache is None:
            return (f'{title}: {status_word(message, "unavailable")}',)
        try:
            report, observations = await asyncio.gather(
                asyncio.to_thread(self.model_cache.report, scope),
                asyncio.to_thread(self.model_cache.observations, scope))
        except (RedisError, ValueError):
            return (f'{title}: {status_word(message, "unavailable")}',)
        last = observations[-1] if observations else None
        last_result = "no_data"
        if last is not None and last.status != "unknown" and last.usage.input_tokens is not None and last.usage.cached_input_tokens is not None:
            if last.usage.cached_input_tokens == 0:
                last_result = "miss"
            elif last.usage.cached_input_tokens == last.usage.input_tokens:
                last_result = "hit"
            else:
                last_result = "partial"
        fraction = status_word(message, "no_data")
        if report.cached_fraction is not None:
            fraction = (f'{report.cached_fraction:.1%} ({report.reported_cached_tokens}/'
                        f'{report.reported_input_tokens} {status_word(message, "input_tokens")})')
        return (
            f'{title}: {status_word(message, "available")}',
            f'{status_word(message, "attempts")}: {report.attempts}',
            f'{status_word(message, "cached")}: {fraction}',
            f'{status_word(message, "last_call")}: {status_word(message, last_result)}',
        )

    def _last_request_status(self, message):
        title = status_word(message, "last_request")
        if self.timings is None:
            return f'{title}: {status_word(message, "no_data")}'
        try:
            recent = self.timings.recent(message.thread_id, 1)
        except (RedisError, ValueError):
            recent = ()
        if not recent:
            return f'{title}: {status_word(message, "no_data")}'
        value = recent[0]
        status = status_word(message, "completed") if value["status"] == "done" else value["status"]
        return f'{title}: {status}, {value["elapsed_seconds"]:.2f} s'

    async def _decision(self, control, barriers):
        candidates = tuple(b for b in barriers if b.status == "waiting_approval" and b.state.approval_request.challenge_id == control.message.command_argument)
        if len(candidates) != 1:
            return self._finish(control, notice=words(control.message, "invalid"))
        target = candidates[0]
        if target.scope != control.scope or target.message.actor_id != control.message.actor_id:
            return self._finish(control, notice=words(control.message, "invalid"))
        now = self.clock()
        expires = min(target.state.approval_request.authority_valid_until,
                      target.message.received_at + timedelta(seconds=self.policy.approval_ttl_seconds))
        if control.message.command == "action_approve":
            if now >= expires:
                return self._finish(control, notice=words(control.message, "invalid"))
            current = await self.intake.current_authority(target.request)
            if current != target.request.authority or not current.valid_from <= now < current.expires_at:
                return self._finish(control, notice=words(control.message, "invalid"))
        else:
            # Cancelling one's own paused plan cannot authorize an effect. It must
            # remain possible after its execution authority/approval TTL expires.
            expires = now + timedelta(seconds=self.policy.approval_ttl_seconds)
        checkpoint = await self.lifecycle.inspect(identity(target))
        if checkpoint != target.state:
            self.store.save(target, target.model_copy(update={"status": "unknown"}), notice=words(target.message, "unknown"))
            return self._finish(control, notice=words(control.message, "unknown"))
        grant = ApprovalGrant(approval_id=control.message.request_key, scope=target.scope, actor_id=target.message.actor_id,
            plan_digest=target.state.plan.fingerprint(), decision="approved" if control.message.command == "action_approve" else "rejected",
            decided_at=now, expires_at=expires)
        reply = TurnResume(request_digest=target.request.fingerprint(), challenge_id=target.state.approval_request.challenge_id, grant=grant)
        target = self.store.save(target, target.model_copy(update={"status": "running"}))
        try:
            async with self._progress(target.message):
                state = TurnState.model_validate(await self.lifecycle.resume(identity(target), reply))
            await self._result(target, state)
        except BaseException:
            value = self.store.get(target.message.request_key)
            if value.status == "running":
                self.store.save(value, value.model_copy(update={"status": "unknown"}))
            raise
        return self._finish(control)

    async def flush_notice(self):
        item = self.store.claim_notice()
        if item is None:
            return None
        key, target, text = item
        # Notices are noncanonical, but still require durable ambiguity handling.
        try:
            source_key = key.rsplit(":", 2)[0]
            source = self.store.get(source_key)
            if source is None or not authorized(source.message, self.policy):
                self.store.finish_notice(key, rejected=True)
                return key
            ack = await asyncio.wait_for(self.api.send(target, WirePart(text=text)), self.policy.request_timeout_seconds)
            if not isinstance(ack, str) or not ack or any(c.isspace() for c in ack):
                raise ValueError("invalid_telegram_acknowledgement")
            self.store.finish_notice(key, acknowledgement=ack)
        except SendRejected:
            self.store.finish_notice(key, rejected=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass  # unknown is already durable
        return key
