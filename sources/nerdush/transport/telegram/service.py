"""Transport control commands and the sole typed lifecycle entry point."""

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone

from nerdush.contracts.lifecycle import RunIdentity, TurnResume, TurnState
from nerdush.contracts.persistence import ApprovalGrant
from .intake import authorized, normalize
from .wire import SendRejected, WirePart


MESSAGES = {
    "help": ("Команды", "Commands", "פקודות", "Comandos", "Comandos"),
    "closed": ("Диалог завершён.", "Conversation closed.", "השיחה הסתיימה.", "Conversación finalizada.", "Conversa encerrada."),
    "new": ("Начат новый диалог.", "New conversation started.", "נפתחה שיחה חדשה.", "Nueva conversación iniciada.", "Nova conversa iniciada."),
    "instruction": ("Добавьте свой вопрос к материалу. Содержимое вложений ещё не прочитано.",
        "Add your own question about the material. Attachment content has not been read.",
        "הוסיפו שאלה משלכם על החומר. תוכן הקבצים טרם נקרא.",
        "Añade tu pregunta sobre el material. El contenido de los archivos aún no se ha leído.",
        "Adicione sua pergunta sobre o material. O conteúdo dos arquivos ainda não foi lido."),
    "unsupported": ("Команда не подключена. Используйте /start для списка команд.",
        "Command unavailable. Use /start for supported commands.", "הפקודה אינה זמינה. לרשימת הפקודות: /start",
        "Comando no disponible. Usa /start para ver los comandos.", "Comando indisponível. Use /start para ver os comandos."),
    "error": ("Запрос не завершён. Проверьте /chat_status перед повторной попыткой.",
        "Request did not complete. Check /chat_status before trying again.", "הבקשה לא הושלמה. בדקו /chat_status לפני ניסיון נוסף.",
        "La solicitud no se completó. Consulta /chat_status antes de reintentar.", "A solicitação não foi concluída. Consulte /chat_status antes de tentar novamente."),
    "approval": ("Требуется подтверждение плана", "Plan approval required", "נדרש אישור לתוכנית", "Se requiere aprobar el plan", "É necessária a aprovação do plano"),
    "none": ("Нет ожидающих подтверждения действий.", "No actions awaiting approval.", "אין פעולות הממתינות לאישור.",
             "No hay acciones pendientes de aprobación.", "Não há ações aguardando aprovação."),
    "invalid": ("Подтверждение недействительно или истекло. Проверьте /action_status.",
        "Approval is invalid or expired. Check /action_status.", "האישור אינו תקף או שפג תוקפו. בדקו /action_status.",
        "La aprobación no es válida o ha caducado. Consulta /action_status.", "A aprovação é inválida ou expirou. Consulte /action_status."),
    "rejected": ("Действие отклонено.", "Action rejected.", "הפעולה נדחתה.", "Acción rechazada.", "Ação rejeitada."),
    "unknown": ("Результат неизвестен; требуется проверка. Автоматического повтора не будет.",
        "Outcome unknown; reconciliation is required. It will not be retried automatically.",
        "התוצאה אינה ידועה; נדרשת בדיקה. לא יתבצע ניסיון חוזר אוטומטי.",
        "Resultado desconocido; se requiere verificación. No se reintentará automáticamente.",
        "Resultado desconhecido; é necessária verificação. Não haverá repetição automática."),
}
LANGUAGES = ("ru", "en", "he", "es", "pt")


def words(message, code):
    return MESSAGES[code][LANGUAGES.index(message.language)]


def identity(admission):
    return RunIdentity(scope=admission.scope, request_key=admission.message.request_key, actor_id=admission.message.actor_id)


class TelegramTransport:
    def __init__(self, *, store, memory, intake, lifecycle, api, policy, clock=lambda: datetime.now(timezone.utc)):
        self.store, self.memory, self.intake, self.lifecycle = store, memory, intake, lifecycle
        self.api, self.policy, self.clock = api, policy, clock
        self.timings = None

    def ingest(self, update):
        message = normalize(update, self.policy)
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
        admission = self.store.get(key)
        if self.timings is None or admission is None or not authorized(admission.message,self.policy):
            return await self._process(key)
        with self.timings.measure(admission.message.thread_id,key) as timing:
            result = await self._process(key)
            timing['status'] = result.status
            return result

    async def _process(self, key):
        old = await self.recover_committed(key)
        if old is None or old.status != "pending":
            return old
        admission = self.store.claim(key)
        if admission is None:
            return self.store.get(key)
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
            if current.status == "running":
                self.store.save(current, current.model_copy(update={"status": "unknown"}))
            raise
        except Exception:
            current = await self.recover_committed(key)
            if current.status == "done":
                return current
            if current.request is None and current.message.command is None:
                return self._finish(current, notice=words(current.message, "error"))
            return self.store.save(current, current.model_copy(update={"status": "unknown", "notice": words(current.message, "error")}),
                                   notice=words(current.message, "error"))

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
                f"Plan: {state.plan.fingerprint()}\n/action_approve {challenge}\n/action_reject {challenge}")

    async def _command(self, admission):
        message, command = admission.message, admission.message.command
        barriers = self.store.barriers(message.thread_id)
        if command in getattr(self.intake, "fast_commands", ()) and hasattr(self.intake, "fast_command"):
            notice = await self.intake.fast_command(command, message.command_argument, message.language)
        elif command == 'system_profile' and hasattr(self.intake,'profile_command'):
            notice = self.intake.profile_command(message.command_argument,message.thread_id)
        elif command in {"system_health", "system_tools", "system_profile"} and hasattr(self.intake, "system_notice"):
            notice = self.intake.system_notice(command)
        elif command == "start":
            notice = words(message, "help") + ": /chat_new /chat_end /chat_status /chat_list /action_status /action_approve /action_reject"
        elif command in {"chat_new", "chat_end"}:
            snapshot = await self.memory.load(admission.scope)
            await self.memory.close(admission.scope, expected=snapshot.fingerprint(), operation_key=message.request_key)
            self.store.end_session(admission, replace=command == "chat_new")
            notice = words(message, "new" if command == "chat_new" else "closed")
        elif command == "chat_list":
            notice = "\n".join(scope.session_id + (" *" if active else "") for scope, active in self.store.sessions(message.thread_id))
        elif command == "chat_status":
            snapshot = await self.memory.load(admission.scope)
            notice = admission.scope.session_id + f"\nL1: {len(snapshot.turns)}"
            jobs = await self.memory.jobs(admission.scope, "delivery")
            notice += "\nDelivery: " + ", ".join(f"{j.status}" for j in jobs)
            if barriers:
                notice += "\n" + "\n".join(b.status + ": " + b.message.request_key for b in barriers)
                if any(b.status == "unknown" for b in barriers):
                    notice += "\n" + words(message, "unknown")
        elif command == "action_status":
            waiting = tuple(b for b in barriers if b.status == "waiting_approval")
            notice = "\n\n".join(self._approval_text(b) for b in waiting) if waiting else words(message, "none")
        elif command in {"action_approve", "action_reject"}:
            return await self._decision(admission, barriers)
        else:
            notice = words(message, "unsupported")
        return self._finish(admission, notice=notice)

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
