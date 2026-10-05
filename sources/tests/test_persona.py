"""Role selection, runtime identity, menu scope and restart-safe preference contracts."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_agent_service import (
    runtime as runtime,  # noqa: PLC0414 - pytest fixture export
)

from nerdush.agent.intent import RequestUnderstanding
from nerdush.agent.understanding_cache import (
    rebind_understanding,
    understanding_is_cacheable,
)
from nerdush.config import load_settings
from nerdush.memory.sessions import SessionRepository
from nerdush.persona import PersonaSettings, load_persona_settings
from nerdush.telegram.persona import _menu_scope, persona_callback, persona_command
from nerdush.telegram.runtime import TelegramRuntime

ROOT = Path(__file__).parents[1]


@pytest.fixture
def persona():
    """Use the actual configured catalogue rather than duplicating it in tests."""
    return PersonaSettings.model_validate(load_persona_settings({"enabled": True,
        "catalog_file": "prompts/roles/catalog.yml", "styles_file": "prompts/styles.yml",
        "answer_file": "prompts/answer.yml"}, relative_to=ROOT))


def test_roles_and_styles_are_independent_and_manual_selection_wins(persona):
    inferred = {"role": "diagnostic", "style": "neutral", "conversation_level": "E2"}
    selected = persona.resolve(inferred, {"role": "devops", "style": "friendly"})
    assert (selected["role"], selected["style"]) == ("devops", "friendly")
    assert selected["role_source"] == "manual"
    explicit = persona.resolve({**inferred, "role_explicit": True}, {"role": "devops", "style": "friendly"})
    assert explicit["role"] == "diagnostic" and explicit["style"] == "friendly"
    automatic = persona.resolve(inferred, {"role": "auto", "style": "auto"})
    assert automatic["role"] == "diagnostic" and automatic["role_source"] == "classifier"
    unknown = persona.resolve({"role": "invented"}, {"role": "removed"})
    assert unknown["role"] == "conversation"


def test_only_selected_examples_are_in_execution_prompt_and_new_role_requires_no_code(persona):
    from nerdush.persona import PersonaProfile
    persona.roles["reviewer"] = PersonaProfile(labels={"en": "Reviewer"}, description="Review", prompt="Custom review rules")
    selected = persona.resolve({"role": "reviewer"}, {})
    text = persona.execution_prompt("Base\nLevel", selected)
    assert text.index("Level") < text.index("Custom review rules") < text.index("Nerdush style") < text.index("Nerdush answer contract")
    assert text.count("# Nerdush answer contract") == 1
    assert "Nerdush role — Programmer" not in text
    catalogue = persona.classifier_catalog()
    assert "reviewer" in catalogue and "why_bad" not in catalogue
    for language in ("en", "ru", "he", "es", "pt"):
        assert all(language in profile.labels for profile in persona.styles.values())


def test_explicit_role_or_style_cannot_leak_from_semantic_cache():
    understanding = RequestUnderstanding(request_type="conversation", confidence=.99,
        role="mentor", role_explicit=True)
    assert not understanding_is_cacheable(understanding, min_confidence=.8)
    assert rebind_understanding(understanding, "explain again", current_entities=[], similarity=.99) is None
    understanding.role_explicit = False
    understanding.style = "friendly"
    rebound = rebind_understanding(understanding, "explain again", current_entities=[], similarity=.99)
    assert rebound.role == "mentor" and rebound.style == "auto"


async def test_selected_role_and_saved_style_reach_actual_executor(runtime, persona):
    agent, model, sessions, _ = runtime
    agent.settings.persona = persona
    sessions.metadata.return_value = {"conversation_id": "telegram:1:0:2"}
    sessions.persona_preferences = AsyncMock(return_value={"role": "mentor", "style": "friendly"})
    await agent.respond("telegram:1:0:2:session", "Объясни снимки")
    execution = [call[0].text for call in model._seen if "ROUTING ONLY" not in call[0].text]
    assert len(execution) == 1
    assert "Nerdush role — Mentor" in execution[0] and "Nerdush style — Friendly" in execution[0]
    assert "Nerdush role — Programmer" not in execution[0]
    assert '"current_model": "scripted-model"' in execution[0]


def test_actual_failover_model_has_its_own_runtime_identity(runtime):
    from nerdush.models import ResolvedChatCandidate
    agent, _, _, _ = runtime
    agent.models.model = lambda key: SimpleNamespace(model=key + "-api")
    primary = agent._static_system_message(ResolvedChatCandidate("primary", "openai")).text
    reserve = agent._static_system_message(ResolvedChatCandidate("reserve", "openai")).text
    assert '"current_model": "primary-api"' in primary
    assert '"current_model": "reserve-api"' in reserve and "primary-api" not in reserve


async def test_conversational_classifier_avoids_infrastructure_schema_but_keeps_model_answer(runtime, persona, monkeypatch):
    from nerdush.agent.service import AgentService
    old, model, sessions, service = runtime
    old.settings.persona = persona
    model.classifier_role = "conversation"
    agent = AgentService(settings=old.settings, models=old.models, sessions=sessions,
        tools=old.tools, topology2=old.topology2, query_service=service)
    assert "Available roles and styles" in agent.routing_system_prompt
    assert "why_bad" not in agent.routing_system_prompt
    invocations, original = [], agent._agent

    def observed(*args, **kwargs):
        invocations.append(kwargs.get("tools"))
        return original(*args, **kwargs)

    monkeypatch.setattr(agent, "_agent", observed)
    answer = await agent.respond("telegram:1:0:2:session", "Hi, who are you?")
    assert answer == "Привет."  # Scripted provider still generates the answer.
    assert len(model._seen) == 2 and invocations == [[], []]
    assert not agent._response_tools({"request_understanding": {"request_type": "conversation",
        "role": "conversation", "confidence": .99}})
    assert agent._response_tools({"request_understanding": {"request_type": "conversation",
        "role": "conversation", "confidence": .99, "seed_entities": ["alpha"]}}) == agent.tools


def test_disabling_personas_keeps_shared_answer_contract(runtime):
    agent, _, _, _ = runtime
    agent.settings.persona = PersonaSettings.model_validate(load_persona_settings({
        "enabled": False, "answer_file": "prompts/answer.yml"}, relative_to=ROOT))
    _, _, prompt = agent._execution_policy({})
    assert "Nerdush answer contract" in prompt


def menu_environment(persona):
    """Use in-memory Redis-like preferences while exercising real callback handlers."""
    stored = {}

    async def get(key):
        return dict(stored.get(key, {}))

    async def put(key, **choices):
        stored.setdefault(key, {}).update(choices)

    sessions = SimpleNamespace(persona_preferences=AsyncMock(side_effect=get),
        set_persona_preferences=AsyncMock(side_effect=put))
    container = SimpleNamespace(settings=SimpleNamespace(agent=SimpleNamespace(persona=persona),
        telegram=SimpleNamespace(allowed_user_ids={42}, allowed_chat_ids={-10})), sessions=sessions)
    message = SimpleNamespace(is_topic_message=True, message_thread_id=7, text="menu", reply_markup=None,
        reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=42, language_code="ru"),
        effective_chat=SimpleNamespace(id=-10, type="supergroup"), effective_message=message)
    update.callback_query = SimpleNamespace(data=f"nerdush:persona:{_menu_scope(update)}:role:mentor",
        answer=AsyncMock(), edit_message_text=AsyncMock(), message=message)
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"container": container,
        "telegram_runtime": TelegramRuntime()}))
    return update, context, sessions, stored


async def test_menu_manual_axes_and_return_to_auto(persona):
    update, context, _sessions, stored = menu_environment(persona)
    await persona_command(update, context)
    assert "Роль: Авто" in update.effective_message.reply_text.await_args.args[0]
    await persona_callback(update, context)
    update.callback_query.data = f"nerdush:persona:{_menu_scope(update)}:style:friendly"
    await persona_callback(update, context)
    assert stored["telegram:-10:7:42"] == {"role": "mentor", "style": "friendly"}
    update.callback_query.data = f"nerdush:persona:{_menu_scope(update)}:role:auto"
    await persona_callback(update, context)
    assert stored["telegram:-10:7:42"]["style"] == "friendly"
    update.callback_query.data = f"nerdush:persona:{_menu_scope(update)}:reset"
    await persona_callback(update, context)
    assert stored["telegram:-10:7:42"] == {"role": "auto", "style": "auto"}
    update.callback_query.data = f"nerdush:persona:{_menu_scope(update)}:roles"
    await persona_callback(update, context)
    keyboard = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    options = [button for row in keyboard.inline_keyboard for button in row]
    assert len(options) == len(persona.roles) + 2
    assert all(len(button.callback_data.encode()) <= 64 for button in options)


@pytest.mark.parametrize("data", ["nerdush:persona:wrong:reset", "nerdush:persona:other-topic:reset",
    "nerdush:persona:{scope}:role:invented", "nerdush:persona:{scope}:reset:extra"])
async def test_cross_user_topic_and_invalid_menu_choices_do_not_write(persona, data):
    update, context, sessions, _ = menu_environment(persona)
    update.callback_query.data = data.format(scope=_menu_scope(update))
    await persona_callback(update, context)
    sessions.set_persona_preferences.assert_not_awaited()
    assert update.callback_query.answer.await_args.kwargs["show_alert"]


@pytest.mark.parametrize("changed", ["user", "chat", "topic"])
async def test_forwarded_menu_cannot_change_another_authorized_conversation(persona, changed):
    update, context, sessions, _ = menu_environment(persona)
    settings = context.application.bot_data["container"].settings.telegram
    if changed == "user":
        update.effective_user.id = 99
        settings.allowed_user_ids.add(99)
    elif changed == "chat":
        update.effective_chat.id = -11
        settings.allowed_chat_ids.add(-11)
    else:
        update.effective_message.message_thread_id = 8
    await persona_callback(update, context)
    sessions.set_persona_preferences.assert_not_awaited()
    assert update.callback_query.answer.await_args.kwargs["show_alert"]


async def test_preferences_survive_repository_recreation_and_ignore_session_ids():
    values = {}

    async def hset(key, *, mapping):
        values.setdefault(key, {}).update(mapping)

    async def hgetall(key):
        return values.get(key, {})

    redis = SimpleNamespace(hset=hset, hgetall=hgetall)
    first = SessionRepository(redis, ttl_seconds=60, lifecycle=SimpleNamespace())
    await first.set_persona_preferences("telegram:1:0:42", role="devops", style="business")
    restarted = SessionRepository(redis, ttl_seconds=60, lifecycle=SimpleNamespace())
    assert await restarted.persona_preferences("telegram:1:0:42") == {"role": "devops", "style": "business"}
    assert await restarted.persona_preferences("telegram:2:0:42") == {}


def test_loaded_config_enables_classifier_and_invalidates_old_role_cache(monkeypatch):
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test")
    settings = load_settings(ROOT / "config.yml")
    assert settings.agent.context_broker.classifier_enabled
    assert settings.agent.context_broker.semantic_cache.enabled
    assert len(settings.agent.persona.roles) == 9
    assert len(settings.agent.context_broker.semantic_cache.prompt_version) == 64
