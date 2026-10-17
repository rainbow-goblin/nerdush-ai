"""Native transport, retained view switching and lossless row delivery."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from telegram import Message
from telegram.error import BadRequest, EndPointNotFound, RetryAfter, TimedOut

from nerdush.telegram.handlers import _continue_reply, _deliver_reply, _send_rendered_page, reply_page_callback
from nerdush.telegram.paging import Page
from nerdush.telegram.rich_tables import table_pages
from test_telegram_paging import environment, table


def native_environment():
    message, update, context, container, runtime = environment()
    bot = SimpleNamespace(do_api_request=AsyncMock(return_value=SimpleNamespace(message_id=42)))
    message.get_bot = lambda: bot
    return message, update, context, container, runtime, bot


def cells(call):
    return call.kwargs['api_kwargs']['rich_message']['blocks'][0]['cells']


async def test_native_table_uses_public_api_and_preserves_topic_and_literal_values():
    message, update, context, container, runtime, bot = native_environment()
    message.message_thread_id = 77
    message.business_connection_id = 'business'
    value = '<script>& `device_name` /remote/path/' + 'x' * 300
    assert await _deliver_reply(update, context=context, container=container,
        text=f'| Host | Path |\n|---|---|\n| node | {value} |')
    call = bot.do_api_request.await_args
    assert call.args == ('sendRichMessage',)
    assert call.kwargs['return_type'] is Message
    assert call.kwargs['api_kwargs']['message_thread_id'] == 77
    assert call.kwargs['api_kwargs']['business_connection_id'] == 'business'
    assert cells(call)[0][0]['is_header'] is True
    assert cells(call)[1][0]['text'] == value
    assert any(block.get('text') == 'node' for sent in bot.do_api_request.await_args_list
               for block in sent.kwargs['api_kwargs']['rich_message']['blocks'])
    assert call.kwargs['api_kwargs']['rich_message']['blocks'][0]['is_compact'] is True
    assert runtime.pending_reply('telegram:123:0:456').complete
    assert message.reply_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0].text == 'Blocks'


async def test_table_blocks_table_and_next_reuse_same_rows_and_columns():
    message, update, context, container, runtime, bot = native_environment()
    await _deliver_reply(update, context=context, container=container, text=table(23))
    reply = runtime.pending_reply('telegram:123:0:456')
    assert reply.shown == 10
    token = reply.token
    message.reply_text.reset_mock()
    bot.do_api_request.reset_mock()
    await _continue_reply(update, context, 'blocks', token=token)
    blocks = '\n'.join(json.dumps(call.kwargs["api_kwargs"]["rich_message"], ensure_ascii=False) for call in bot.do_api_request.await_args_list)
    assert 'host-009' in blocks and 'host-010' not in blocks
    assert '"type": "blockquote"' in blocks and '"type": "paragraph"' in blocks
    assert reply.shown == 10 and reply.view_mode == 'blocks'
    assert bot.do_api_request.await_args.kwargs["api_kwargs"]["rich_message"]["blocks"]
    message.reply_text.reset_mock()
    bot.do_api_request.reset_mock()
    await _continue_reply(update, context, 'next')
    blocks = '\n'.join(json.dumps(call.kwargs["api_kwargs"]["rich_message"], ensure_ascii=False) for call in bot.do_api_request.await_args_list)
    assert 'host-010' in blocks and 'host-019' in blocks and 'host-020' not in blocks
    assert reply.shown == 20
    await _continue_reply(update, context, 'table', token=token)
    assert cells(bot.do_api_request.await_args)[1][0]['text'] == 'host-010'
    assert cells(bot.do_api_request.await_args)[-1][0]['text'] == 'host-019'
    assert reply.shown == 20
    await _continue_reply(update, context, 'next')
    assert cells(bot.do_api_request.await_args)[1][0]['text'] == 'host-020'
    assert reply.complete and reply.shown == 23
    container.agent.respond.assert_not_awaited()


async def test_failed_view_replay_keeps_cursor_keyboard_and_retry_fragments():
    message, update, context, container, runtime, bot = native_environment()
    await _deliver_reply(update, context=context, container=container, text=table(23))
    reply = runtime.pending_reply('telegram:123:0:456')
    query = SimpleNamespace(data=f'nerdush:page:{reply.token}:blocks', answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock())
    update.callback_query = query
    bot.do_api_request.side_effect = TimedOut()
    with patch('nerdush.telegram.handlers.asyncio.sleep', new=AsyncMock()):
        with pytest.raises(TimedOut):
            await reply_page_callback(update, context)
    assert reply.shown == 10 and reply.view_fragments
    query.edit_message_reply_markup.assert_not_awaited()
    bot.do_api_request.side_effect = None
    await reply_page_callback(update, context)
    assert reply.shown == 10 and not reply.view_fragments
    # The successful replacement creates its own notice and retires the old view.
    query.edit_message_reply_markup.assert_not_awaited()


async def test_native_failure_commits_only_after_last_long_cell_fragment():
    message, update, context, container, runtime, bot = native_environment()
    container.settings.telegram.reply_chunk_size = 500
    container.settings.telegram.delivery.max_messages_per_batch = 2
    value = 'длинный-путь/' * 200 + 'TAIL'
    await _deliver_reply(update, context=context, container=container,
        text=f'| Host | Path |\n|---|---|\n| node | {value} |')
    reply = runtime.pending_reply('telegram:123:0:456')
    assert reply.shown == 0 and reply.fragments
    bot.do_api_request.side_effect = BadRequest('invalid rich message')
    with pytest.raises(BadRequest):
        await _continue_reply(update, context, 'next')
    assert reply.shown == 0 and reply.fragments
    bot.do_api_request.side_effect = None
    await _continue_reply(update, context, 'all')
    assert reply.shown == 1 and reply.complete
    successful = [call for call in bot.do_api_request.await_args_list]
    # One rejected request was retried at the retained cursor.
    successful.pop(2)
    recovered = ''.join(row[0]['text'] for call in successful
                        if call.kwargs['api_kwargs']['rich_message']['blocks'][0]['type'] == 'table'
                        for row in cells(call)[1:])
    assert recovered == value


async def test_native_rate_limit_retries_and_unsupported_api_keeps_literal_table():
    message, update, context, container, runtime, bot = native_environment()
    text, rich = table_pages(['Host', 'Value'], [['node', 'complete-value']], chunk_size=1000)[0]
    page = Page(text, 1, rich)
    bot.do_api_request.side_effect = [RetryAfter(0), SimpleNamespace(message_id=3)]
    with patch('nerdush.telegram.handlers.asyncio.sleep', new=AsyncMock()):
        await _send_rendered_page(update, page, 30, None)
    assert bot.do_api_request.await_count == 2
    bot.do_api_request.side_effect = EndPointNotFound('sendRichMessage not found')
    await _send_rendered_page(update, page, 30, None)
    assert '<pre><code>' in message.reply_text.await_args.args[0]
    assert 'complete-value' in message.reply_text.await_args.args[0]
    bot.do_api_request.side_effect = BadRequest('chat not found')
    message.reply_text.reset_mock()
    with pytest.raises(BadRequest):
        await _send_rendered_page(update, page, 30, None)
    message.reply_text.assert_not_awaited()


def test_native_fragments_preserve_unicode_suffixes_multiline_and_twenty_column_limit():
    headers = [f'Field {i}' for i in range(25)]
    values = [('🧪' * 2000 + '\nTAIL' if i == 1 else f'value-{i}') for i in range(25)]
    pages = table_pages(headers, [values], chunk_size=1000)
    recovered = {header: '' for header in headers}
    for text, rich in pages:
        assert len(text) <= 1000
        block = rich['blocks'][0]
        assert len(block['cells'][0]) <= 20
        assert sum(len(cell['text'].encode()) for row in block['cells'] for cell in row) < 32768
        captions = [cell['text'] for cell in block['cells'][0]]
        for row in block['cells'][1:]:
            for header, cell in zip(captions, row, strict=True):
                recovered[header] += cell['text']
    assert [recovered[header] for header in headers] == values


async def test_completed_long_last_row_switch_replays_only_that_range():
    message, update, context, container, runtime, bot = native_environment()
    container.settings.telegram.reply_chunk_size = 500
    container.settings.telegram.delivery.max_messages_per_batch = 2
    source = table(10) + '\n| host-last | ' + 'long-path/' * 200 + 'TAIL |'
    await _deliver_reply(update, context=context, container=container, text=source)
    reply = runtime.pending_reply('telegram:123:0:456')
    await _continue_reply(update, context, 'next')
    assert reply.shown == 10 and reply.fragments
    await _continue_reply(update, context, 'all')
    assert reply.shown == 11 and reply.complete
    message.reply_text.reset_mock()
    bot.do_api_request.reset_mock()
    await _continue_reply(update, context, 'blocks', token=reply.token)
    output = '\n'.join(json.dumps(call.kwargs['api_kwargs']['rich_message'], ensure_ascii=False) for call in bot.do_api_request.await_args_list)
    assert 'host-last' in output and 'TAIL' in output
    assert 'host-009' not in output and 'host-000' not in output
    assert reply.shown == 11 and reply.complete


async def test_real_ptb_extension_serializes_native_payload_and_returns_message():
    from telegram import Bot
    import json
    request = SimpleNamespace(post=AsyncMock(return_value={
        'message_id': 17, 'date': 0, 'chat': {'id': 123, 'type': 'private'}}))
    bot = Bot('123:local-test-token', request=request, get_updates_request=request)
    message, update, _, _, _ = environment()
    message.get_bot = lambda: bot
    text, rich = table_pages(['Field'], [['literal <x>']], chunk_size=1000)[0]
    sent = await _send_rendered_page(update, Page(text, 1, rich), 30, None)
    assert isinstance(sent, Message) and sent.message_id == 17
    call = request.post.await_args.kwargs
    assert call['url'].endswith('/sendRichMessage')
    assert json.loads(call['request_data'].json_parameters['rich_message']) == rich


async def test_native_views_keep_unknown_primary_fields_and_only_hide_declared_supplementary_fields():
    from nerdush.presentation.delivery import RenderedAnswer, TablePolicy
    message, update, context, container, runtime, bot = native_environment()
    text = RenderedAnswer('| Host | Model | vCPU | Supplementary |\n|---|---|---|---|\n'
        '| node | — | 32 | ' + 'x' * 100 + ' |', tables=[TablePolicy(
            headers=('Host', 'Model', 'vCPU', 'Supplementary'), rows=1, compact_columns=(0, 1, 2))])
    await _deliver_reply(update, context=context, container=container, text=text)
    primary = next(call for call in bot.do_api_request.await_args_list if call.kwargs['api_kwargs']['rich_message']['blocks'][0]['type'] == 'table')
    assert [cell['text'] for cell in cells(primary)[0]] == ['Model', 'vCPU']
    assert cells(primary)[1][0]['text'] == '—'
    reply = runtime.pending_reply('telegram:123:0:456')
    message.reply_text.reset_mock()
    bot.do_api_request.reset_mock()
    await _continue_reply(update, context, 'blocks', token=reply.token)
    output = '\n'.join(json.dumps(call.kwargs['api_kwargs']['rich_message'], ensure_ascii=False) for call in bot.do_api_request.await_args_list)
    assert 'Model: —' in output and 'vCPU: 32' in output and 'Supplementary:' in output
    assert '"type": "details"' not in output
    assert reply.units[0].row[-1] == 'x' * 100
