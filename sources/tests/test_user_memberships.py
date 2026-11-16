"""Membership authorization, explicit scope selection and request-local profiles."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fakeredis.aioredis import FakeRedis
from telegram.error import BadRequest

from nerdush.config import Settings, TelegramSettings, TelegramUserSettings
from nerdush.memory.sessions import SessionRepository
from nerdush.organization import organization_id, organization_scope, scoped_job
from nerdush.telegram.access import authorized_update, scoped_handler
from nerdush.telegram.handlers import _conversation_id
from nerdush.telegram.organizations import _token, organization_callback, organization_command
from nerdush.telegram.persona import _menu_scope, persona_callback

from test_agent_service import runtime as runtime
from test_infrastructure_engine import settings as settings
from test_organizations import multi_settings


def environment(settings, *, chat=7, user=7, chat_type='private'):
    configured = multi_settings(settings)
    redis = FakeRedis(decode_responses=True)
    sessions = SessionRepository(redis, ttl_seconds=settings.redis.session_ttl_seconds,
        lifecycle=settings.session_lifecycle)
    container = SimpleNamespace(settings=configured, sessions=sessions)
    context = SimpleNamespace(application=SimpleNamespace(bot_data={'container': container}))
    update = SimpleNamespace(effective_user=SimpleNamespace(id=user, language_code='ru'),
        effective_chat=SimpleNamespace(id=chat, type=chat_type),
        effective_message=SimpleNamespace(message_thread_id=0, reply_text=AsyncMock()), callback_query=None)
    return configured, redis, sessions, context, update


def callback(update, owner='evogene', user=7):
    update.callback_query = SimpleNamespace(data=f'nerdush:organization:{user}:{_token(owner)}',
        answer=AsyncMock(), edit_message_text=AsyncMock())
    return update.callback_query


def test_membership_validation_and_legacy_migration(settings):
    data = {name: getattr(settings, name) for name in Settings.model_fields}
    data['telegram'] = settings.telegram.model_dump()
    data['telegram'].update(users={}, allowed_user_ids=[7, 8])
    migrated = Settings.model_validate(data)
    assert migrated.telegram.enabled_user_ids == {7, 8}
    assert migrated.telegram.allowed_user_ids == set()
    assert migrated.organizations_for_user(7) == ['evogene']
    assert migrated.organization_for_thread('telegram:7:0:7:old-session') == 'evogene'
    data['telegram'] = TelegramSettings(allowed_user_ids={7, 8})
    assert Settings.model_validate(data).telegram.enabled_user_ids == {7, 8}
    configured = multi_settings(settings)
    data = {name: getattr(configured, name) for name in Settings.model_fields}
    data['telegram'] = configured.telegram.model_dump()
    data['telegram'].update(users={}, allowed_user_ids=[7])
    with pytest.raises(ValueError, match='explicit telegram.users'):
        Settings.model_validate(data)
    data['telegram'].update(users={7: {'memberships': {'missing': {}}}}, allowed_user_ids=[])
    with pytest.raises(ValueError, match='configured organizations'):
        Settings.model_validate(data)
    data['organizations'] = {}
    data['telegram']['users'] = {7: {}}
    with pytest.raises(ValueError, match='requires configured organizations'):
        Settings.model_validate(data)
    data['telegram'].update(users={}, allowed_user_ids=[7])
    # This branch exercises legacy authorization without organization-owned sources.
    data['topology'] = configured.topology.model_copy(update={
        'collectors': configured.topology.collectors.model_copy(update={'kubernetes': False}),
    })
    assert Settings.model_validate(data).telegram.enabled_user_ids == {7}
    with pytest.raises(ValueError, match='cannot both'):
        TelegramSettings(users={7: {}}, allowed_user_ids={7})
    with pytest.raises(ValueError, match='positive integers'):
        TelegramSettings(users={-7: {}})
    with pytest.raises(ValueError, match='timezone'):
        TelegramUserSettings(profile={'timezone': 'No/SuchZone'})
    with pytest.raises(ValueError):
        TelegramUserSettings(profile={'administrator': True})


def test_membership_is_required_for_group_and_private_access(settings):
    configured = multi_settings(settings)
    user = SimpleNamespace(id=7)
    own_chat, group = SimpleNamespace(id=7, type='private'), SimpleNamespace(id=22, type='supergroup')
    assert authorized_update(configured, user, own_chat)
    assert authorized_update(configured, user, group)
    configured.telegram.users[7].memberships['second'].enabled = False
    assert not authorized_update(configured, user, group)
    assert authorized_update(configured, user, own_chat)
    configured.telegram.users[7].enabled = False
    assert not authorized_update(configured, user, own_chat)
    configured.telegram.users[7].enabled = True
    configured.telegram.users[7].memberships.clear()
    assert not authorized_update(configured, user, own_chat)


@pytest.mark.asyncio
async def test_private_selection_and_sessions_survive_restart_without_mixing_history(settings):
    configured, redis, sessions, context, update = environment(settings)
    seen = []
    async def request(update, context):
        conversation = _conversation_id(update)
        thread = await context.application.bot_data['container'].sessions.active_thread(conversation)
        seen.append((organization_id(), conversation, thread))
    wrapped = scoped_handler(configured, request)
    await wrapped(update, context)
    assert not seen
    assert len(update.effective_message.reply_text.await_args.kwargs['reply_markup'].inline_keyboard) == 2
    for owner in ('evogene', 'second', 'evogene'):
        callback(update, owner)
        await scoped_handler(configured, organization_callback)(update, context)
        update.callback_query = None
        await wrapped(update, context)
    assert [row[:2] for row in seen] == [('evogene', 'telegram:7:0:7'),
        ('second', 'second:7:0:7'), ('evogene', 'telegram:7:0:7')]
    assert seen[0][2] == seen[2][2] != seen[1][2]
    restarted = SessionRepository(redis, ttl_seconds=settings.redis.session_ttl_seconds,
        lifecycle=settings.session_lifecycle)
    assert await restarted.organization_preference(7, 7) == 'evogene'
    configured.telegram.users[7].memberships['evogene'].enabled = False
    await wrapped(update, context)  # One remaining membership is automatic, no stale choice.
    assert seen[-1][0] == 'second'
    configured.telegram.users[7].memberships['second'].enabled = False
    before = len(seen)
    await wrapped(update, context)
    assert len(seen) == before
    await redis.aclose()


@pytest.mark.asyncio
async def test_switch_does_not_change_inflight_request_scope(settings):
    configured, redis, sessions, context, update = environment(settings)
    await sessions.set_organization_preference(7, 7, 'evogene')
    started, resume = asyncio.Event(), asyncio.Event()
    seen = []
    async def request(update, context):
        seen.append(organization_id())
        started.set()
        await resume.wait()
        seen.append(organization_id())
    task = asyncio.create_task(scoped_handler(configured, request)(update, context))
    await started.wait()
    callback(update, 'second')
    await scoped_handler(configured, organization_callback)(update, context)
    resume.set()
    await task
    assert seen == ['evogene', 'evogene']
    assert await sessions.organization_preference(7, 7) == 'second'
    await redis.aclose()


@pytest.mark.asyncio
async def test_unknown_stored_choice_requests_selection_and_fixed_group_ignores_it(settings):
    configured, redis, sessions, context, update = environment(settings)
    await sessions.set_organization_preference(7, 7, 'removed')
    handler = AsyncMock()
    await scoped_handler(configured, handler)(update, context)
    handler.assert_not_awaited()
    update.effective_chat = SimpleNamespace(id=11, type='supergroup')
    seen = []
    async def request(update, context):
        seen.append(organization_id())
    await scoped_handler(configured, request)(update, context)
    assert seen == ['evogene']
    await organization_command(update, context)
    assert 'Evogene' in update.effective_message.reply_text.await_args.args[0]
    assert 'reply_markup' not in update.effective_message.reply_text.await_args.kwargs
    await redis.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', ['user', 'organization', 'revoked', 'group', 'private_chat'])
async def test_selection_callbacks_cannot_grant_membership(settings, invalid):
    configured, redis, sessions, context, update = environment(settings)
    query = callback(update, user=8 if invalid == 'user' else 7,
        owner='missing' if invalid == 'organization' else 'evogene')
    if invalid == 'revoked':
        configured.telegram.users[7].memberships['evogene'].enabled = False
    elif invalid == 'group':
        update.effective_chat = SimpleNamespace(id=11, type='supergroup')
    elif invalid == 'private_chat':
        update.effective_chat = SimpleNamespace(id=8, type='private')
    await scoped_handler(configured, organization_callback)(update, context)
    assert query.answer.await_args.kwargs['show_alert']
    query.edit_message_text.assert_not_awaited()
    assert await sessions.organization_preference(7, 7) is None
    await redis.aclose()


@pytest.mark.asyncio
async def test_selection_is_idempotent_and_old_persona_menu_keeps_original_scope(settings):
    configured, redis, sessions, context, update = environment(settings)
    query = callback(update)
    query.edit_message_text.side_effect = BadRequest('Message is not modified')
    await organization_callback(update, context)
    assert await sessions.organization_preference(7, 7) == 'evogene'
    with organization_scope('evogene', 'telegram'):
        old_scope = _menu_scope(update)
    await sessions.set_organization_preference(7, 7, 'second')
    query.data = f'nerdush:persona:{old_scope}:role:devops'
    query.edit_message_text.reset_mock()
    await scoped_handler(configured, persona_callback)(update, context)
    assert query.answer.await_args.kwargs['show_alert']
    assert await sessions.persona_preferences('second:7:0:7') == {}
    await redis.aclose()


@pytest.mark.asyncio
async def test_direct_agent_denies_invalid_membership_before_any_history_or_model(runtime, settings):
    agent, model, sessions, _ = runtime
    agent.organization_settings = multi_settings(settings)
    agent.organization_settings.telegram.users[7].memberships['second'].enabled = False
    for thread in ('second:7:0:7:s', 'telegram:22:0:7:s', 'telegram:7:0:8:s', 'telegram:bad'):
        with pytest.raises(PermissionError):
            await agent.respond(thread, 'Read infrastructure')
    agent.organization_settings.telegram.users.clear()
    with pytest.raises(PermissionError):
        await agent.respond('telegram:7:0:7:s', 'Read infrastructure')
    sessions.load.assert_not_awaited()
    assert not model._seen
    # Accepted archive jobs retain their trusted namespace after membership revocation.
    async def archive(payload):
        return organization_id()
    assert await scoped_job(agent.organization_settings, archive)({
        'schema_version': 'v3', 'thread_id': 'telegram:7:0:7:s'}) == 'evogene'


@pytest.mark.asyncio
async def test_profile_uses_selected_membership_without_persisting_background(runtime, settings):
    agent, model, sessions, _ = runtime
    configured = multi_settings(settings)
    configured.telegram.users[7] = TelegramUserSettings.model_validate({
        'profile': {'name': 'Test operator', 'timezone': 'Asia/Jerusalem', 'background': ['Linux_PROFILE_ONLY']},
        'memberships': {'evogene': {'position': 'Ops', 'context': 'EVOGENE_PROFILE_ONLY'},
            'second': {'context': 'SECOND_PROFILE_ONLY'}}})
    configured.telegram.users[8] = TelegramUserSettings.model_validate({
        'profile': {'name': 'OTHER_USER_ONLY'}, 'memberships': {'evogene': {}}})
    agent.organization_settings = configured
    sessions.metadata.return_value = {'conversation_id': 'telegram:7:0:7'}
    sessions.persona_preferences = AsyncMock(return_value={'role': 'mentor', 'style': 'friendly'})
    model.plain_reply = 'Acknowledged.'
    await agent.respond('telegram:7:0:7:s', 'Hello')
    prompt = '\n'.join(message.text for message in model._seen[0])
    assert 'EVOGENE_PROFILE_ONLY' in prompt and 'Linux_PROFILE_ONLY' in prompt
    assert 'SECOND_PROFILE_ONLY' not in prompt and 'OTHER_USER_ONLY' not in prompt
    assert 'Asia/Jerusalem' in prompt and 'Nerdush role — Mentor' in prompt
    persisted = str(sessions.append_turn.await_args) + str(sessions.save_context.await_args)
    assert 'PROFILE_ONLY' not in persisted and 'OTHER_USER_ONLY' not in persisted
    # Read the current configured profile, not a cached snapshot from the preceding turn.
    configured.telegram.users[7].profile.name = 'Updated operator'
    await agent.respond('second:7:0:7:s', 'Hello')
    second = '\n'.join(message.text for message in model._seen[-1])
    assert 'SECOND_PROFILE_ONLY' in second and 'Updated operator' in second
    assert 'EVOGENE_PROFILE_ONLY' not in second
    data = configured.user_context_for_thread('telegram:7:0:7:s')
    assert set(data) == {'organization', 'user', 'membership'}
    assert 'allowed_chat_ids' not in json.dumps(data) and 'memberships' not in data['user']


@pytest.mark.asyncio
async def test_profile_is_absent_from_checkpoint():
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import StateGraph, START, END
    from nerdush.agent.state import AgentState
    saver = InMemorySaver()
    graph = StateGraph(AgentState)
    graph.add_node('request', lambda state: {'answer': state['user_context']['name']})
    graph.add_edge(START, 'request')
    graph.add_edge('request', END)
    compiled = graph.compile(checkpointer=saver)
    config = {'configurable': {'thread_id': 'test'}}
    await compiled.ainvoke({'user_context': {'name': 'PRIVATE_PROFILE'}, 'messages': []}, config)
    checkpoint = await saver.aget_tuple(config)
    assert 'user_context' not in checkpoint.checkpoint['channel_values']
    assert 'PRIVATE_PROFILE' not in json.dumps(checkpoint.checkpoint)
