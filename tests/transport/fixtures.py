"""Real graph, memory, planning and engines; controlled Telegram/provider IO."""
from pathlib import Path

from nerdush.app.telegram import prepare_telegram
from nerdush.contracts.intent import FollowUp
from nerdush.contracts.transport import TelegramPolicy, TransportAdmission
from nerdush.contracts.understanding import UnderstandingResult
from nerdush.transport.telegram.intake import normalize

from tests.contracts.fixtures import NOW
from tests.engines.test_lifecycle import graph, lifecycle
from tests.memory.test_integration import real_services
from tests.redis_support import redis_backend


def policy(**changes):
    value = TelegramPolicy(revision='fixture', tenant_id='test-tenant', bot_id=99,
        bot_username='nerdush_test_bot', allowed_user_ids=(7, 8),
        allowed_chat_ids=(-100,), allow_any_group=False, default_language='en',
        request_timeout_seconds=30, poll_timeout_seconds=20,
        poll_lease_seconds=60, progress_interval_seconds=4,
        approval_ttl_seconds=300)
    return value.model_copy(update=changes)


def update(n=1, text='Exact user question', *, user=7, chat=7, topic=None, language='en', **extra):
    message = {'message_id': n, 'date': int(NOW.timestamp()), 'chat': {'id': chat, 'type': 'private' if chat > 0 else 'supergroup'},
        'from': {'id': user, 'is_bot': False, 'language_code': language}, 'text': text, **extra}
    if topic is not None:
        message['message_thread_id'] = topic
    return {'update_id': n, 'message': message}


class API:
    def __init__(self):
        self.sends, self.typings, self.polls = [], [], []
        self.progress_starts, self.progress_updates, self.progress_ends = [], [], []
        self.send_hook, self.typing_hook, self.progress_hook = None, None, None
        self.batch = []

    async def send(self, target, part):
        self.sends.append((target, part))
        if self.send_hook:
            value = self.send_hook(target, part)
            if hasattr(value, '__await__'):
                return await value
            return value
        return 'remote:' + str(len(self.sends))

    async def typing(self, target):
        self.typings.append(target)
        if self.typing_hook:
            self.typing_hook()

    async def begin_progress(self, message, text):
        self.progress_starts.append((message, text))
        if self.progress_hook:
            self.progress_hook()
        return "progress:1"

    async def update_progress(self, message, handle, text):
        self.progress_updates.append((message, handle, text))
        return True

    async def end_progress(self, message, handle):
        self.progress_ends.append((message, handle))

    async def updates(self, offset):
        self.polls.append(offset)
        return self.batch


class Authority:
    def __init__(self, template):
        self.template, self.hook = template, None

    async def current(self, scope, actor_id):
        grant = self.template.model_copy(update={'scope': scope, 'actor_id': actor_id})
        return self.hook(grant) if self.hook else grant


class Budgets:
    def __init__(self):
        self.calls, self.hook = [], None

    async def measure(self, message, snapshot):
        self.calls.append((message, snapshot))
        return self.hook(message, snapshot) if self.hook else ()


class Understanding:
    def __init__(self, intent):
        self.intent, self.calls = intent, []

    async def understand(self, turn, memory, **kwargs):
        self.calls.append((turn, memory, kwargs))
        intent = self.intent.model_copy(update={'scope': turn.scope, 'turn_id': turn.turn_id, 'input_digest': turn.fingerprint(),
            'follow_up': FollowUp(mode='standalone')})
        return UnderstandingResult(intent=intent, analysis=None, adaptive_used=False)


async def harness(directory, engine='action', *, mutation=False,
                  language_detector=None):
    h = await real_services(directory, engine=engine)
    if mutation:
        from nerdush.app.composition import prepare_answers
        from nerdush.contracts.catalog_resources import PermissionSpec
        from nerdush.contracts.intent import ActionRequest

        from tests.acquisition.fixtures import wire
        from tests.engines.fixtures import rebuild, replan
        resources = h.f.registration.resources
        permission = PermissionSpec(permission_id='monitoring.change', effect='mutate', description='Synthetic mutation')
        tool = h.catalog.lookup('tools', 'monitoring.collect').model_copy(update={
            'tool_id': 'monitoring.mutate', 'effect': 'mutate', 'permission_ids': (permission.permission_id,)})
        original = h.catalog.lookup('actions', 'monitoring.host_status')
        action = original.model_copy(update={'action_id': 'monitoring.change_host', 'data_paths': (), 'nlp_enabled': False,
            'steps': (original.steps[0].model_copy(update={'kind': 'tool', 'binding_id': tool.tool_id}), *original.steps[1:])})
        resources = resources.model_copy(update={'permissions': (*resources.permissions, permission),
            'tools': (*resources.tools, tool), 'actions': (*resources.actions, action)})
        rebuild(h, resources=resources)
        authority = h.authority.model_copy(update={'allow_mutations': True, 'permission_ids': (*h.authority.permission_ids, permission.permission_id)})
        intent = h.intent.model_copy(update={'actions': (ActionRequest(action_id=action.action_id, arguments=h.intent.actions[0].arguments),), 'obligations': ()})
        replan(h, intent=intent, authority=authority, policy=h.f.policy.model_copy(update={'allow_mutations': True}))
        wire(h, directory)
        h.answers = prepare_answers(h.catalog, artifacts=h.memory_services.artifacts, storage=redis_backend(Path(directory)),
            providers={'fixture': h.provider}, policy=h.answer_policy, clock=lambda: h.now[0])
    h.authority_port = Authority(h.authority)
    h.services.tools.guard.authority = h.authority_port
    # The broker and tools share this guard in acquisition composition.
    life = lifecycle(h)
    life.memory, life.understanding = h.memory_services.memory, Understanding(h.intent)
    life.composer, life.validator = h.answers.composer, h.answers.validator
    h.life, h.graph, h.api, h.budgets = life, graph(life, clock=lambda: h.now[0]), API(), Budgets()
    h.prepared = prepare_telegram(storage=redis_backend(Path(directory)), policy=policy(), memory=life.memory,
        artifacts=h.memory_services.artifacts, lifecycle=h.graph, catalog_digest=h.catalog.fingerprint,
        authority=h.authority_port, budgets=h.budgets, api=h.api, clock=lambda: h.now[0],
        language_detector=language_detector)
    h.transport, h.delivery, h.runner = h.prepared.transport, h.prepared.delivery, h.prepared.runner
    h.transport.model_cache = h.answers.models.journal.cache
    return h


def transport_roots():
    config = policy()
    message = normalize(update(), config)
    return config, message, TransportAdmission(message=message)
