"""Redis inbox, ordered admission and fenced control notices.

Running or unknown work is not reclaimed automatically after a worker restart.
"""

from nerdush.contracts.base import canonical_json, digest
from nerdush.contracts.identity import Scope
from nerdush.contracts.transport import TransportAdmission
from nerdush.storage.redis import atomic, require_backend

from .intake import CONTROL, READ_ONLY_CONTROL


class AdmissionConflict(ValueError):
    pass


class TelegramStore:
    def __init__(self, backend, policy):
        self.backend, self.policy = require_backend(backend), policy
        self._bind()

    @atomic
    def _bind(self):
        with self.backend.transaction() as db:
            binding = canonical_json([self.policy.tenant_id, self.policy.bot_id])
            db.put('meta', 'binding', binding, absent=True)
            if db.get('meta', 'binding') != binding:
                raise AdmissionConflict('telegram_store_identity_changed')

    def _read(self, db, key):
        row = db.get('inbox', key)
        return None if row is None else TransportAdmission.model_validate_json(row)

    def _thread(self, db, thread):
        return tuple(TransportAdmission.model_validate_json(v) for v in db.values(('thread', thread)))

    @atomic
    def get(self, key):
        with self.backend.transaction() as db:
            return self._read(db, key)

    @atomic
    def receive(self, message):
        with self.backend.transaction() as db:
            fingerprint = message.fingerprint()
            old_update = db.get('updates', message.update_id)
            if old_update and old_update != fingerprint:
                raise AdmissionConflict('telegram_update_payload_conflict')
            old = self._read(db, message.request_key)
            if old is not None:
                if message.model_copy(update={'update_id': old.message.update_id}) != old.message:
                    raise AdmissionConflict('telegram_message_payload_conflict')
            else:
                old = TransportAdmission(message=message)
                db.insert('inbox', message.request_key, old.canonical_json())
                db.insert(('thread', message.thread_id), message.request_key, old.canonical_json())
            db.put('updates', message.update_id, fingerprint, absent=True)
            return old

    def _save(self, db, before, after):
        if after.message != before.message or (before.scope is not None and after.scope != before.scope):
            raise AdmissionConflict('admission_identity_changed')
        if self._read(db, before.message.request_key) != before:
            raise AdmissionConflict('admission_changed')
        db.put('inbox', before.message.request_key, after.canonical_json())
        db.put(('thread', before.message.thread_id), before.message.request_key, after.canonical_json())
        return after

    @atomic
    def save(self, before, after, *, notice=None):
        with self.backend.transaction() as db:
            value = self._save(db, before, after)
            if notice:
                self._notice(db, before.message.request_key + ':' + digest(notice), before.message.destination, notice)
            return value

    def _scope(self, message):
        return Scope(tenant_id=self.policy.tenant_id, thread_id=message.thread_id,
                     session_id='telegram-session:' + digest([message.thread_id, message.request_key]))

    def _claim(self, db, value):
        if value is None or value.status != 'pending':
            return None
        lane = self._thread(db, value.message.thread_id)
        others = tuple(o for o in lane
                       if o.status in {'running','waiting_approval','unknown'})
        read_only = value.message.command in READ_ONLY_CONTROL
        if any(o.status == 'running' for o in others) and not read_only:
            return None
        if any(o.status == 'unknown' for o in others) and not read_only:
            return None
        if others and value.message.command not in CONTROL:
            return None
        if value.message.command not in CONTROL:
            first = next(o for o in lane if o.status == 'pending')
            if first.message.request_key != value.message.request_key:
                return None
        sessions = [(scope, active) for scope, active in db.items('sessions')
                    if Scope.model_validate_json(scope).thread_id == value.message.thread_id]
        current = next((scope for scope, active in sessions if active), None)
        if current is None and read_only and sessions:
            current = sessions[-1][0]
        scope = Scope.model_validate_json(current) if current else self._scope(value.message)
        if current is None:
            db.insert('sessions', scope.canonical_json(), True)
        return self._save(db, value, value.model_copy(
            update={'scope': scope, 'status': 'running'}))

    @atomic
    def claim(self, key):
        with self.backend.transaction() as db:
            return self._claim(db, self._read(db, key))

    @atomic
    def claim_next(self):
        """Atomically claim the oldest runnable admission from any thread."""
        with self.backend.transaction() as db:
            pending = sorted(
                (TransportAdmission.model_validate_json(value)
                 for _, value in db.items('inbox')
                 if TransportAdmission.model_validate_json(value).status == 'pending'),
                key=lambda value: (
                    value.message.received_at,
                    value.message.update_id,
                    value.message.request_key,
                ),
            )
            for value in pending:
                claimed = self._claim(db, value)
                if claimed is not None:
                    return claimed
            return None

    @atomic
    def finish_unresolved(self, key, notice):
        """Make uncertain work terminal without replaying its side effects."""
        with self.backend.transaction() as db:
            value = self._read(db, key)
            if value is None or value.status not in {'running', 'unknown'}:
                return value
            return self._save(db, value, value.model_copy(
                update={'status': 'done', 'notice': value.notice or notice}))

    @atomic
    def pending(self):
        with self.backend.transaction() as db:
            return tuple(key for key, value in db.items('inbox')
                         if TransportAdmission.model_validate_json(value).status == 'pending')

    @atomic
    def recoverable(self):
        with self.backend.transaction() as db:
            return tuple(key for key, value in db.items('inbox')
                if TransportAdmission.model_validate_json(value).status in {'running','unknown','waiting_approval'})

    @atomic
    def barriers(self, thread):
        with self.backend.transaction() as db:
            return tuple(value for value in self._thread(db, thread) if value.status in {'waiting_approval','unknown'})

    @atomic
    def status_counts(self, thread, *, exclude=None):
        with self.backend.transaction() as db:
            counts = {}
            for value in self._thread(db, thread):
                if value.message.request_key == exclude:
                    continue
                counts[value.status] = counts.get(value.status, 0) + 1
            return counts

    @atomic
    def sessions(self, thread=None):
        with self.backend.transaction() as db:
            return tuple((Scope.model_validate_json(scope), active) for scope, active in db.items('sessions')
                         if thread is None or Scope.model_validate_json(scope).thread_id == thread)

    @atomic
    def end_session(self, admission, *, replace):
        with self.backend.transaction() as db:
            if self._read(db, admission.message.request_key) != admission or admission.status != 'running':
                raise AdmissionConflict('session_command_claim_lost')
            for scope, active in db.items('sessions'):
                if Scope.model_validate_json(scope).thread_id == admission.message.thread_id:
                    db.put('sessions', scope, False)
            if replace:
                scope = self._scope(admission.message)
                scope = scope.model_copy(update={'session_id': scope.session_id + ':new'})
                db.insert('sessions', scope.canonical_json(), True)

    @atomic
    def offset(self):
        with self.backend.transaction() as db:
            return db.get('meta', 'offset', 0)

    @atomic
    def advance_offset(self, old, new, poll_token=None):
        with self.backend.transaction() as db:
            if poll_token is not None:
                db.check_lease('poll', poll_token)
            if db.get('meta', 'offset', 0) != old or new < old:
                raise AdmissionConflict('telegram_poll_cursor_conflict')
            db.put('meta', 'offset', new)

    @atomic
    def check_poller(self, token):
        with self.backend.transaction() as db:
            db.check_lease('poll', token)

    def _notice(self, db, key, destination, text):
        from .wire import split_text
        for index, part in enumerate(split_text(text)):
            db.put('notices', key + ':' + str(index),
                [destination, part, 'pending', None, key, index], absent=True)

    @atomic
    def claim_notice(self):
        with self.backend.transaction() as db:
            rows = db.items('notices')
            for key, value in rows:
                if value[2] != 'pending' or any(p[4] == value[4] and p[5] < value[5] and p[2] != 'sent' for _, p in rows):
                    continue
                value[2] = 'unknown'
                db.put('notices', key, value)
                return (key, value[0], value[1])
            return None

    @atomic
    def finish_notice(self, key, *, acknowledgement=None, rejected=False):
        with self.backend.transaction() as db:
            value = db.get('notices', key)
            if value and value[2] == 'unknown':
                value[2] = 'sent' if acknowledgement else 'failed' if rejected else 'unknown'
                value[3] = acknowledgement
                db.put('notices', key, value)

    @atomic
    def notices(self):
        with self.backend.transaction() as db:
            return tuple((key, value[2], value[3]) for key, value in db.items('notices'))
