"""On-demand retained metadata: native details and authorised short hints."""
import json
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import EndPointNotFound, TimedOut

from nerdush.presentation.delivery import RenderedAnswer, TablePolicy
from nerdush.telegram.handlers import _continue_reply, _deliver_reply, reply_page_callback
from nerdush.telegram.rich_tables import disclosure_pages, pack_disclosures
from test_telegram_paging import environment
from test_telegram_views import native_environment


def answer():
    text = '| Host | Value | Supplementary |\n|---|---|---|\n' + '\n'.join(
        f'| node-{i:02} | value-{i:02} | ' + 'extra-' + str(i) + '-' + 'x' * 100 + ' |' for i in range(12))
    return RenderedAnswer(text, tables=[TablePolicy(headers=('Host', 'Value', 'Supplementary'),
        rows=12, compact_columns=(0, 1), column_tooltips=(None, 'Reported value; source unit preserved.', None))])


def payloads(bot):
    return [call.kwargs['api_kwargs']['rich_message'] for call in bot.do_api_request.await_args_list]


def callback(update, data):
    update.callback_query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_reply_markup=AsyncMock())
    return update.callback_query


async def test_native_hidden_fields_are_collapsed_and_do_not_expand_primary_columns():
    message, update, context, container, runtime, bot = native_environment()
    assert not await _deliver_reply(update, context=context, container=container, text=answer())
    reply = runtime.pending_reply('telegram:123:0:456')
    assert reply.shown == 10 and reply.rich_available
    sent = payloads(bot)
    primary = sent[0]['blocks'][0]
    assert len(primary['cells'][0]) == 2
    hint = primary['cells'][0][1]['text'][2]['button']
    assert hint['text'] == 'ⓘ' and hint['style'] == 'link'
    assert hint['callback_data'] == reply.hint_callback(1, 1)
    sections = [block for packet in sent[1:] for block in packet['blocks']]
    assert len(sections) == 10 and all(block['type'] == 'details' for block in sections)
    assert all('is_open' not in block for block in sections)
    assert 'extra-9-' in json.dumps(sections) and 'extra-10-' not in json.dumps(sections)
    assert len(sent) <= 3  # Small sections are packed, rather than one message per row.
    assert 'extra-9-' not in '\n'.join(call.args[0] for call in message.reply_text.await_args_list)
    container.agent.respond.assert_not_awaited()


async def test_header_tooltip_is_plain_short_scoped_and_keeps_navigation():
    message, update, context, container, runtime, bot = native_environment()
    await _deliver_reply(update, context=context, container=container, text=answer())
    reply = runtime.pending_reply('telegram:123:0:456')
    before = (reply.position, len(reply.message_ids), bot.do_api_request.await_count, message.reply_text.await_count)
    query = callback(update, reply.hint_callback(1, 1))
    await reply_page_callback(update, context)
    assert query.answer.await_args.args == ('Value\nReported value; source unit preserved.',)
    assert query.answer.await_args.kwargs == {'show_alert': False, 'cache_time': 0}
    assert before == (reply.position, len(reply.message_ids), bot.do_api_request.await_count, message.reply_text.await_count)
    query.edit_message_reply_markup.assert_not_awaited()
    # A valid user's other conversation cannot read this retained selection.
    update.effective_chat.id = 321
    query.answer.reset_mock()
    await reply_page_callback(update, context)
    assert 'Reported value' not in query.answer.await_args.args[0]
    update.effective_chat.id = 123
    update.effective_user.id = 999
    query.answer.reset_mock()
    await reply_page_callback(update, context)
    assert query.answer.await_args.kwargs['show_alert'] is True
    container.agent.respond.assert_not_awaited()


async def test_hint_length_uses_utf16_and_expired_or_invalid_hints_do_not_read_rows():
    message, update, context, container, runtime, bot = native_environment()
    await _deliver_reply(update, context=context, container=container, text=answer())
    reply = runtime.pending_reply('telegram:123:0:456')
    for unit in reply.units:
        unit.column_tooltips = (None, '🧪' * 250, None)
    query = callback(update, reply.hint_callback(1, 1))
    await reply_page_callback(update, context)
    value = query.answer.await_args.args[0]
    assert len(value.encode('utf-16-le')) <= 400 and value.endswith('…')
    query.data = reply.hint_callback(999, 999)
    await reply_page_callback(update, context)
    assert '🧪' not in query.answer.await_args.args[0]
    reply.expires = 0
    query.data = reply.hint_callback(1, 1)
    await reply_page_callback(update, context)
    assert '🧪' not in query.answer.await_args.args[0]


async def test_info_popup_uses_saved_scope_and_does_not_consume_rows():
    message, update, context, container, runtime = environment()
    await _deliver_reply(update, context=context, container=container, text=answer())
    reply = runtime.pending_reply('telegram:123:0:456')
    query = callback(update, f'nerdush:page:{reply.token}:info')
    await reply_page_callback(update, context)
    assert '10' in query.answer.await_args.args[0] and '12' in query.answer.await_args.args[0]
    assert reply.shown == 10
    query.edit_message_reply_markup.assert_not_awaited()
    container.agent.respond.assert_not_awaited()


async def test_unsupported_api_extras_require_explicit_request_and_keep_the_selected_view():
    message, update, context, container, runtime, bot = native_environment()
    bot.do_api_request.side_effect = EndPointNotFound('sendRichMessage missing')
    await _deliver_reply(update, context=context, container=container, text=answer())
    reply = runtime.pending_reply('telegram:123:0:456')
    assert reply.shown == 10 and not reply.rich_available
    assert bot.do_api_request.await_count == 1
    initial = '\n'.join(call.args[0] for call in message.reply_text.await_args_list)
    assert 'extra-9-' not in initial
    buttons = message.reply_text.await_args.kwargs['reply_markup'].inline_keyboard[0]
    extra = next(button for button in buttons if button.callback_data.endswith(':extras'))
    callback(update, extra.callback_data)
    message.reply_text.reset_mock()
    await reply_page_callback(update, context)
    output = '\n'.join(call.args[0] for call in message.reply_text.await_args_list)
    assert 'extra-9-' in output and 'extra-10-' not in output
    assert reply.shown == 10 and reply.view_mode == 'table'
    message.reply_text.reset_mock()
    await _continue_reply(update, context, 'next')
    output = '\n'.join(call.args[0] for call in message.reply_text.await_args_list)
    assert 'value-11' in output and 'extra-11-' not in output
    assert reply.complete
    container.agent.respond.assert_not_awaited()


async def test_native_disclosure_failure_retries_unsent_data_without_repeating_primary_rows():
    message, update, context, container, runtime, bot = native_environment()
    bot.do_api_request.side_effect = [SimpleNamespace(message_id=1), TimedOut()]
    with pytest.raises(TimedOut):
        await _deliver_reply(update, context=context, container=container, text=answer())
    reply = runtime.pending_reply('telegram:123:0:456')
    assert reply.shown == 0 and reply.fragments
    bot.do_api_request.side_effect = None
    await _continue_reply(update, context, 'next')
    assert reply.shown == 10
    assert sum(packet.get('blocks', [{}])[0].get('type') == 'table' for packet in payloads(bot)) == 1


async def test_block_view_inlines_supplementary_data_and_next_keeps_mode():
    message, update, context, container, runtime, bot = native_environment()
    await _deliver_reply(update, context=context, container=container, text=answer())
    reply = runtime.pending_reply('telegram:123:0:456')
    bot.do_api_request.reset_mock()
    await _continue_reply(update, context, 'blocks', token=reply.token)
    sent = payloads(bot)
    assert 'node-09' in json.dumps(sent, ensure_ascii=False)
    assert 'extra-9-' in json.dumps(sent) and 'extra-10-' not in json.dumps(sent)
    assert reply.shown == 10
    assert all(block['type'] != 'details' for packet in sent for block in packet['blocks'])
    bot.do_api_request.reset_mock()
    await _continue_reply(update, context, 'next')
    assert reply.complete and reply.view_mode == 'blocks'
    assert 'node-11' in json.dumps(payloads(bot), ensure_ascii=False)
    assert 'extra-11-' in json.dumps(payloads(bot))


def test_disclosure_fragments_preserve_full_unicode_data_and_api_limits():
    values = [('🧪/long_path/' * 1000 + '\nTAIL')]
    pages = list(disclosure_pages('Additional data', ['Path'], [values], chunk_size=500))
    recovered = ''.join(block['cells'][1][0]['text'] for _, rich in pages
                        for block in rich['blocks'][0]['blocks'])
    assert recovered == values[0]
    for _, rich in pack_disclosures(pages):
        assert len(json.dumps(rich, ensure_ascii=False).encode('utf-8')) < 32768
        assert len(rich['blocks']) <= 400


async def test_hint_does_not_wait_behind_an_inflight_all_delivery():
    message, update, context, container, runtime, bot = native_environment()
    await _deliver_reply(update, context=context, container=container, text=answer())
    reply = runtime.pending_reply('telegram:123:0:456')
    query = callback(update, reply.hint_callback(1, 1))
    async with runtime.conversation_lock('telegram:123:0:456'):
        await asyncio.wait_for(reply_page_callback(update, context), timeout=0.5)
    assert 'Reported value' in query.answer.await_args.args[0]
    assert reply.shown == 10
