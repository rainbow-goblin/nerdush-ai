"""Exercise image evidence through real serialization, sessions and the E0 loop."""
from __future__ import annotations

import base64
import asyncio
import io
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage
from PIL import Image

from nerdush.agent.model_pipeline import AnswerStructureError, ModelCallPipelineMiddleware
from nerdush.config import SessionLifecycleSettings
from nerdush.context_budget import messages_tokens
from nerdush.images import ImageSettings, hydrate_images, image_metadata, validate_image
from nerdush.memory.sessions import SessionRepository
from nerdush.observability.llm_logging import redact_log_content, redact_log_value
from nerdush.telegram.images import collect_images
from nerdush.telegram.runtime import TelegramRuntime
from nerdush.telegram.handlers import handle_message
from nerdush.config import TelegramActivitySettings, TelegramSettings
from test_agent_service import profile_runtime  # noqa: F401 - pytest fixture
from test_model_call_pipeline import _candidate, _settings
from test_telegram_handlers import _context, _update


def picture(fmt='PNG', size=(12, 8)):
    """Generate deterministic local fixtures; no external images or API calls."""
    output = io.BytesIO()
    Image.new('RGB', size, 'green').save(output, format=fmt)
    return output.getvalue()


def repository():
    """Use actual session transactions with isolated in-memory Redis."""
    return SessionRepository(fakeredis.aioredis.FakeRedis(decode_responses=True),
                             ttl_seconds=3600, lifecycle=SessionLifecycleSettings())


@pytest.mark.parametrize('fmt,mime', [('PNG', 'image/png'), ('JPEG', 'image/jpeg'), ('WEBP', 'image/webp')])
def test_validate_real_image_content(fmt, mime):
    ref = validate_image(picture(fmt), ImageSettings())
    assert (ref.width, ref.height, ref.mime_type) == (12, 8, mime)


@pytest.mark.parametrize('data,policy', [
    (b'not an image', ImageSettings()),
    (picture(), ImageSettings(enabled=False)),
    (picture(size=(30, 30)), ImageSettings(max_pixels=100)),
    (picture('BMP'), ImageSettings()),
    (picture(), ImageSettings(allowed_formats=['JPEG'])),
    (picture('PNG')[:30], ImageSettings()),
])
def test_reject_invalid_disabled_or_excessive_images(data, policy):
    with pytest.raises(ValueError):
        validate_image(data, policy)


async def test_image_history_survives_reload_and_keeps_payload_out_of_transcript():
    sessions = repository()
    data = picture()
    ref = validate_image(data, ImageSettings(), message_id=42)
    await sessions.save_image('thread-a', ref, data)
    await sessions.persist_turn('thread-a', '[Image attached]', 'Visible evidence.',
                                context_state={}, request_id='request', images=[ref])
    restored = await sessions.load('thread-a')
    assert restored[0].additional_kwargs['nerdush_images'][0]['message_id'] == 42
    assert base64.b64encode(data).decode() not in json.dumps([m.model_dump() for m in restored])
    hydrated = await hydrate_images(restored, sessions, 'thread-a', ImageSettings())
    block = next(b for b in hydrated[0].content if b['type'] == 'image')
    assert base64.b64decode(block['base64']) == data
    assert restored[0].content == '[Image attached]'
    from nerdush.memory.segment_manager import ConversationSegmentManager
    working = await ConversationSegmentManager.working_messages(SimpleNamespace(sessions=sessions), 'thread-a')
    assert working[0].additional_kwargs == restored[0].additional_kwargs
    assert await sessions.redis.ttl(sessions._images_key('thread-a')) > 0
    assert await sessions.completed_turn('thread-a', 'request', '[Image attached]', images=[ref]) == 'Visible evidence.'
    other = validate_image(picture(size=(13, 8)), ImageSettings())
    with pytest.raises(ValueError, match='request_id_reused'):
        await sessions.completed_turn('thread-a', 'request', '[Image attached]', images=[other])
    await sessions.clear('thread-a')
    assert not await sessions.redis.exists(sessions._images_key('thread-a'))


async def test_image_bytes_are_isolated_by_session_and_expiry_is_explicit():
    sessions = repository()
    data = picture()
    ref = validate_image(data, ImageSettings())
    await sessions.save_image('owner', ref, data)
    message = HumanMessage(content='See image', additional_kwargs=image_metadata([ref]))
    for thread in ['another-session', 'owner']:
        if thread == 'owner':
            await sessions.redis.delete(sessions._images_key(thread))
        hydrated = await hydrate_images([message], sessions, thread, ImageSettings())
        assert all(b['type'] != 'image' for b in hydrated[0].content)
        assert any('no longer available' in b.get('text', '') for b in hydrated[0].content)


async def test_corrupt_storage_fails_integrity_check():
    sessions = repository()
    ref = validate_image(picture(), ImageSettings())
    await sessions.redis.hset(sessions._images_key('thread'), ref.digest,
                             json.dumps({'base64': base64.b64encode(b'other').decode()}))
    with pytest.raises(ValueError, match='integrity'):
        await hydrate_images([HumanMessage(content='x', additional_kwargs=image_metadata([ref]))],
                             sessions, 'thread', ImageSettings())


async def test_provider_serializers_receive_actual_image_blocks():
    from langchain_openai import ChatOpenAI
    from langchain_google_genai.chat_models import _parse_chat_history
    sessions = repository()
    data = picture()
    ref = validate_image(data, ImageSettings())
    await sessions.save_image('thread', ref, data)
    messages = await hydrate_images([HumanMessage(content='Read this', additional_kwargs=image_metadata([ref]))],
                                    sessions, 'thread', ImageSettings())
    model = ChatOpenAI(model='gpt-6-luna', api_key='test', use_responses_api=True,
                         client=SimpleNamespace(), async_client=SimpleNamespace())
    payload = model._get_request_payload(messages)
    blocks = payload['input'][0]['content']
    image = next(b for b in blocks if b['type'] == 'input_image')
    assert image['image_url'] == 'data:image/png;base64,' + base64.b64encode(data).decode()
    _, google_messages = _parse_chat_history(messages)
    assert any(p.inline_data and p.inline_data.data == data for p in google_messages[0].parts)


async def test_image_fallback_skips_text_only_model_without_losing_content():
    sessions = repository()
    data = picture()
    ref = validate_image(data, ImageSettings(reserved_tokens_per_image=256))
    await sessions.save_image('thread', ref, data)
    text = _candidate('text@fireworks', context_length=65536)
    vision = replace(_candidate('vision@openai', context_length=65536), supports_images=True)
    middleware = ModelCallPipelineMiddleware([text, vision], budget_settings=_settings(context_length=65536),
                                              tools=[], sessions=sessions, image_settings=ImageSettings())
    message = HumanMessage(content='Explain', additional_kwargs=image_metadata([ref]))
    request = ModelRequest(model=text.model, messages=[message],
                           runtime=SimpleNamespace(context=SimpleNamespace(thread_id='thread')))
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content='Observed')]))
    await middleware.awrap_model_call(request, handler)
    assert handler.await_count == 1
    sent = handler.await_args.args[0]
    assert sent.model is vision.model
    assert any(b['type'] == 'image' for b in sent.messages[-1].content)
    assert message.content == 'Explain'
    middleware.candidates = [text]
    with pytest.raises(RuntimeError, match='no_image_capable'):
        await middleware.awrap_model_call(request, handler)


async def test_answer_repair_retains_references_without_copying_provider_image_payload():
    sessions = repository()
    data = picture()
    ref = validate_image(data, ImageSettings(reserved_tokens_per_image=256))
    await sessions.save_image('thread', ref, data)
    candidate = replace(_candidate('vision@openai', context_length=65536), supports_images=True)
    middleware = ModelCallPipelineMiddleware([candidate], budget_settings=_settings(context_length=65536),
                                              tools=[], sessions=sessions)
    message = HumanMessage(content='Explain', additional_kwargs=image_metadata([ref]))
    request = ModelRequest(model=candidate.model, messages=[message], response_format=object(),
                           runtime=SimpleNamespace(context=SimpleNamespace(thread_id='thread')))
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content='unstructured')]))
    with pytest.raises(AnswerStructureError) as failure:
        await middleware.awrap_model_call(request, handler)
    assert base64.b64encode(data).decode() not in str(failure.value.messages)
    assert any(m.additional_kwargs.get('nerdush_images') for m in failure.value.messages)


def test_image_budget_and_logs_do_not_count_or_expose_base64_as_text():
    ref = validate_image(picture(), ImageSettings(reserved_tokens_per_image=1024))
    plain = HumanMessage(content='x')
    with_image = HumanMessage(content='x', additional_kwargs=image_metadata([ref]))
    kwargs = dict(chars_per_token=3, per_message_overhead_tokens=4)
    assert messages_tokens([with_image], **kwargs) == messages_tokens([plain], **kwargs) + 1024
    secret = base64.b64encode(picture()).decode()
    assert secret not in redact_log_content('data:image/png;base64,' + secret, None)
    assert secret not in redact_log_content(repr({'base64': secret}), None)
    assert secret not in str(redact_log_value({'content': [{'base64': secret}]}, None))


async def test_telegram_photo_document_and_reply_are_downloaded_with_provenance():
    sessions = repository()
    data = picture()
    remote = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(data)))
    photo = SimpleNamespace(width=12, height=8, file_size=len(data), get_file=AsyncMock(return_value=remote))
    document = SimpleNamespace(mime_type='image/png', file_size=len(data), get_file=AsyncMock(return_value=remote))
    reply = SimpleNamespace(message_id=10, document=document)
    message = SimpleNamespace(message_id=11, photo=[photo], reply_to_message=reply)
    refs = await collect_images(message, sessions, 'thread', ImageSettings())
    assert [(ref['relation'], ref['message_id']) for ref in refs] == [('current', 11), ('reply', 10)]
    document.file_size = 11_000_000
    with pytest.raises(ValueError, match='byte limit'):
        await collect_images(SimpleNamespace(document=document), sessions, 'thread', ImageSettings())
    assert document.get_file.await_count == 1


def test_album_order_single_drain_and_session_reset():
    runtime = TelegramRuntime()
    runtime.buffer_album('conversation', 'group', 12, 'B', ['b'])
    runtime.buffer_album('conversation', 'group', 11, 'A', ['a'])
    assert runtime.take_album('conversation', 'group', 12) is None
    assert [row[0] for row in runtime.take_album('conversation', 'group', 11)] == [11, 12]
    assert runtime.take_album('conversation', 'group', 11) is None
    runtime.buffer_album('conversation', 'group', 13, 'C', [])
    runtime.reset_conversation('conversation')
    assert runtime.take_album('conversation', 'group', 13) is None


@pytest.mark.parametrize('caption', [None, 'Что показывает этот скриншот?'])
async def test_telegram_image_intake_invokes_e0_with_caption_and_reference(caption):
    data = picture()
    remote = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=data))
    photo = SimpleNamespace(width=12, height=8, file_size=len(data), get_file=AsyncMock(return_value=remote))
    settings = TelegramSettings(activity=TelegramActivitySettings(enabled=False))
    sessions = repository()
    sessions.active_thread = AsyncMock(return_value='thread')
    container = SimpleNamespace(sessions=sessions, agent=SimpleNamespace(respond=AsyncMock(return_value='answer')),
                                settings=SimpleNamespace(telegram=settings))
    message = SimpleNamespace(text=None, caption=caption, photo=[photo], message_id=7, message_thread_id=None,
                              reply_to_message=None, forward_origin=None, reply_text=AsyncMock())
    await handle_message(_update(message), _context(container))
    call = container.agent.respond.await_args
    assert call.args[1] == (caption or settings.images.default_prompt)
    assert call.kwargs['routing_text'] == (caption or '')
    assert call.kwargs['images'][0]['message_id'] == 7


@pytest.mark.parametrize('captions', [('Compare images', None), (None, 'Read the second'),
                                    ('First caption', 'Second caption'), (None, None)])
async def test_telegram_album_is_one_request_even_when_a_later_download_is_slow(captions):
    data = picture()
    async def slow_download():
        await asyncio.sleep(0.2)
        return data
    photos = [SimpleNamespace(width=12, height=8, file_size=len(data), get_file=AsyncMock(return_value=
               SimpleNamespace(download_as_bytearray=AsyncMock(side_effect=slow_download if i else None,
                                                                return_value=data)))) for i in range(2)]
    sessions = repository()
    sessions.active_thread = AsyncMock(return_value='thread')
    settings = TelegramSettings(activity=TelegramActivitySettings(enabled=False))
    settings.images.album_wait_seconds = 0.1
    container = SimpleNamespace(sessions=sessions, agent=SimpleNamespace(respond=AsyncMock(return_value='answer')),
                                settings=SimpleNamespace(telegram=settings))
    context = _context(container)
    messages = [SimpleNamespace(text=None, caption=captions[i], photo=[photos[i]],
                                 message_id=7+i, media_group_id='album', message_thread_id=None,
                                 reply_to_message=None, forward_origin=None, reply_text=AsyncMock()) for i in range(2)]
    await asyncio.gather(*(handle_message(_update(message), context) for message in messages))
    container.agent.respond.assert_awaited_once()
    call = container.agent.respond.await_args
    for index, caption in enumerate(captions):
        if caption:
            assert f'[Telegram message {7+index}]\n{caption}' in call.args[1]
    if not any(captions):
        assert call.args[1] == settings.images.default_prompt
    assert [ref['message_id'] for ref in call.kwargs['images']] == [7, 8]


async def test_image_only_request_inherits_history_language():
    from nerdush.agent.service import AgentService
    from nerdush.config import ResponseLanguageSettings
    service = AgentService.__new__(AgentService)
    service.settings = SimpleNamespace(response_language=ResponseLanguageSettings())
    service.nlp_router = SimpleNamespace(detect_language=lambda text: ('ru', 0.99) if 'Покажи' in text else ('xx', 0.0))
    state = {'request_id': 'image', 'user_text': '[Image attached]', 'routing_text': '',
             'request_fingerprint': '', 'images': [validate_image(picture(), ImageSettings()).model_dump()],
             'messages': [HumanMessage(content='Покажи информацию об этом сервере') ]}
    result = await service._detect_language_node(state)
    assert result['detected_language'] == 'ru'


async def test_forwarded_image_uses_existing_pending_forward_workflow():
    data = picture()
    remote = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=data))
    photo = SimpleNamespace(width=12, height=8, file_size=len(data), get_file=AsyncMock(return_value=remote))
    sessions = repository()
    sessions.active_thread = AsyncMock(return_value='thread')
    container = SimpleNamespace(sessions=sessions, agent=SimpleNamespace(respond=AsyncMock(return_value='answer')),
                                settings=SimpleNamespace(telegram=TelegramSettings(activity=TelegramActivitySettings(enabled=False))))
    context = _context(container)
    message = SimpleNamespace(text=None, caption=None, photo=[photo], message_id=7, message_thread_id=None,
                              reply_to_message=None, forward_origin=SimpleNamespace(), reply_text=AsyncMock())
    await handle_message(_update(message), context)
    container.agent.respond.assert_not_awaited()
    follow_up = SimpleNamespace(text='Explain the forwarded screenshot in detail', caption=None, message_id=8,
                                message_thread_id=None, reply_to_message=None, forward_origin=None, reply_text=AsyncMock())
    await handle_message(_update(follow_up), context)
    call = container.agent.respond.await_args
    assert call.kwargs['images'][0]['relation'] == 'forward'
    assert call.kwargs['images'][0]['message_id'] == 7
    assert 'Explain the forwarded screenshot' in call.args[1]
    assert '[Telegram message 7]' in call.args[1]


def test_missing_decoder_is_a_controlled_image_error(monkeypatch):
    import builtins
    original = builtins.__import__
    def without_decoder(name, *args, **kwargs):
        if name == 'PIL':
            raise ImportError('missing decoder')
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', without_decoder)
    # Settings and ordinary text paths do not import the optional decoder.
    assert ImageSettings().enabled
    with pytest.raises(ValueError, match='decoding is unavailable'):
        validate_image(b'ignored', ImageSettings())


async def test_real_e0_loop_hydrates_history_and_checkpoints_only_references(profile_runtime):  # noqa: F811 - imported pytest fixture
    agent, model, _, _ = profile_runtime
    from langgraph.checkpoint.memory import InMemorySaver
    agent.graph.checkpointer = InMemorySaver()
    sessions = repository()
    agent.sessions = sessions
    original_profile = agent.models.model
    def vision_profile(name):
        profile = original_profile(name)
        profile.supports_images = True
        return profile
    agent.models.model = vision_profile
    data = picture()
    ref = validate_image(data, ImageSettings(), message_id=7)
    await sessions.save_image('telegram:1:2:session', ref, data)
    await agent.respond('telegram:1:2:session', 'Explain this screenshot', request_id='image-turn', images=[ref.model_dump()])
    sent = [m for m in model._seen[0] if isinstance(m, HumanMessage)]
    assert any(isinstance(m.content, list) and any(b.get('type') == 'image' for b in m.content) for m in sent)
    model._seen.clear()
    await agent.respond('telegram:1:2:session', 'What about the same screenshot?', request_id='follow-up')
    assert any(isinstance(m.content, list) and any(b.get('type') == 'image' for b in m.content)
               for m in model._seen[0] if isinstance(m, HumanMessage))
    state = await agent.graph.aget_state({'configurable': {'thread_id': 'telegram:1:2:session'}})
    assert base64.b64encode(data).decode() not in str(state.values)
    records = await sessions.load_records('telegram:1:2:session')
    assert records[0].images[0].digest == ref.digest
