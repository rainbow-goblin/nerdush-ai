"""Exact user-controlled presentation ranges, independent of SQL/LLM execution."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from nerdush.config import TelegramSettings
from nerdush.telegram.handlers import (
    _continue_reply,
    _deliver_reply,
    end_command,
    handle_message,
    live_crit_command,
    reply_page_callback,
)
from nerdush.telegram.paging import PendingReply, continuation_count, render_table
from nerdush.telegram.runtime import TelegramRuntime
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.livestatus import LivestatusReader, build_reader
from test_infrastructure_engine import engine, Live
from test_infrastructure_engine import settings as settings


def table(n=78):
    return "Список хостов.\n\n| Хост | Адрес |\n|---|---|\n" + "\n".join(
        f"| host-{i:03} | 192.0.2.{i} |" for i in range(n))


def environment():
    message = SimpleNamespace(text="ещё 25", caption=None, message_thread_id=None,
        reply_to_message=None, forward_origin=None,
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=1)), reply_document=AsyncMock())
    update = SimpleNamespace(effective_message=message, effective_chat=SimpleNamespace(id=123, type="private"),
                             effective_user=SimpleNamespace(id=456))
    container = SimpleNamespace(settings=SimpleNamespace(telegram=TelegramSettings(allowed_user_ids={456}),
        agent=SimpleNamespace(context_broker=SimpleNamespace(
            collector_sources=SimpleNamespace(checkmk=True)))),
        agent=SimpleNamespace(respond=AsyncMock()), turn_receipts=SimpleNamespace(bind_delivery=AsyncMock()))
    runtime = TelegramRuntime()
    context = SimpleNamespace(args=[], application=SimpleNamespace(bot_data={"container": container, "telegram_runtime": runtime}))
    return message, update, context, container, runtime


@pytest.mark.asyncio
async def test_explicit_next_count_without_delivered_result_does_not_query_the_model():
    message,update,context,container,runtime=environment()
    assert runtime.pending_reply('telegram:123:0:456') is None
    assert await _continue_reply(update,context,'next 25')
    message.reply_text.assert_awaited()
    container.agent.respond.assert_not_awaited()


def test_next_25_then_all_has_exact_ranges_and_never_calls_agent():
    async def exercise():
        message, update, context, container, runtime = environment()
        ids = []
        assert not await _deliver_reply(update, context=context, container=container, text=table(),
                                        request_id="r", delivered_message_ids=ids)
        reply = runtime.pending_reply("telegram:123:0:456")
        assert (reply.total, reply.shown, reply.remaining) == (78, 10, 68)
        assert message.reply_text.await_count == 3  # Intro, one grid, count/controls.
        notice = message.reply_text.await_args.args[0]
        assert "78" in notice and "68" in notice and "ещё 25" in notice
        assert all(not button.callback_data.endswith(":info") for row in message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard for button in row)
        first = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
        assert "host-009" in first and "host-010" not in first
        message.reply_text.reset_mock()
        await handle_message(update, context)
        assert reply.shown == 35 and reply.remaining == 43
        content = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
        assert "host-010" in content and "host-034" in content and "host-035" not in content
        assert message.reply_text.await_count == 4  # 10+10+5 rows and notice.
        message.text = "вывести всё"
        message.reply_text.reset_mock()
        await handle_message(update, context)
        content = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
        assert "host-035" in content and "host-077" in content
        assert runtime.pending_reply("telegram:123:0:456") .complete
        container.agent.respond.assert_not_awaited()
        message.reply_document.assert_not_awaited()
        assert container.turn_receipts.bind_delivery.await_args.kwargs["status"] == "complete"
    asyncio.run(exercise())


def test_large_result_shows_first_page_and_reuses_retained_selection():
    async def exercise():
        message, update, context, container, runtime = environment()
        container.settings.telegram.delivery.auto_continue_all = False
        assert not await _deliver_reply(update, context=context, container=container, text=table(1000))
        pending = runtime.pending_reply("telegram:123:0:456")
        assert (pending.total, pending.shown) == (1000, 10)
        assert message.reply_text.await_count == 3
        notice = message.reply_text.await_args.args[0]
        assert "1000" in notice and "990" in notice
        initial = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
        assert "host-009" in initial and "host-010" not in initial
        buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0]
        assert [button.text for button in buttons] == ["Следующие 10", "Всё", "Блоки"]
        message.reply_text.reset_mock()
        assert await _continue_reply(update, context, "10")
        assert pending.shown == 20 and pending.remaining == 980
        message.reply_text.reset_mock()
        assert await _continue_reply(update, context, "вывести всё")
        assert pending.shown == 100
        assert message.reply_text.await_count <= pending.delivery_policy.max_messages_per_batch + 1
        while not runtime.pending_reply("telegram:123:0:456").complete:
            assert await _continue_reply(update, context, "вывести всё")
        assert runtime.pending_reply("telegram:123:0:456") .complete
        output = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
        assert "host-999" in output
        container.agent.respond.assert_not_awaited()
    asyncio.run(exercise())


def test_large_result_threshold_is_configurable_and_can_be_disabled():
    from nerdush.presentation.delivery import DeliveryPolicy
    policy = DeliveryPolicy(large_result_rows=12)
    pending = PendingReply.parse(table(12), chunk_size=1000, page_rows=10, width_chars=80, delivery_policy=policy)
    assert pending.large_selection
    policy.large_result_rows = 0
    assert not pending.large_selection


def test_auxiliary_text_blocks_cannot_bypass_the_message_cap():
    async def exercise():
        message, update, context, container, runtime = environment()
        text = "\n\n".join(f"Auxiliary block {i}. " + "x" * 1000 for i in range(40)) + "\n\n" + table(227)
        assert not await _deliver_reply(update, context=context, container=container, text=text)
        reply = runtime.pending_reply("telegram:123:0:456")
        assert message.reply_text.await_count == 9
        assert reply.position == 8 and reply.shown == 0
        assert "Auxiliary block 24." not in "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    asyncio.run(exercise())


def test_large_unstructured_answer_requires_a_choice_before_output():
    async def exercise():
        message, update, context, container, runtime = environment()
        text = "\n\n".join(f"Long block {i}. " + "Details " * 20 for i in range(100))
        assert not await _deliver_reply(update, context=context, container=container, text=text)
        reply = runtime.pending_reply("telegram:123:0:456")
        assert reply.large_selection and reply.shown == 0
        assert message.reply_text.await_count == 1
        assert "Long block" not in message.reply_text.await_args.args[0]
    asyncio.run(exercise())


def test_bounded_long_row_continuations_preserve_every_fragment_without_repeating():
    async def exercise():
        import re
        message, update, context, container, runtime = environment()
        container.settings.telegram.reply_chunk_size = 500
        container.settings.telegram.delivery.max_messages_per_batch = 2
        details = " ".join(f"field-{i:03}" for i in range(600))
        text = f"| State | Host | Details |\n|---|---|---|\n| CRIT | node2 | {details} |"
        assert not await _deliver_reply(update, context=context, container=container, text=text)
        reply = runtime.pending_reply("telegram:123:0:456")
        assert reply.shown == 0 and reply.fragments
        for _ in range(30):
            if reply.complete:
                break
            assert await _continue_reply(update, context, "вывести всё")
        assert runtime.pending_reply("telegram:123:0:456") .complete
        delivered = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
        assert re.findall(r"field-\d{3}", delivered) == [f"field-{i:03}" for i in range(600)]
    asyncio.run(exercise())


def test_chat_end_interrupts_a_rate_limit_wait_before_acquiring_the_lock():
    async def exercise():
        from telegram.error import RetryAfter
        message, update, context, container, runtime = environment()
        container.sessions = SimpleNamespace(end_thread=AsyncMock(return_value="telegram:123:0:456:session"))
        waiting = asyncio.Event()
        attempts = []
        async def send(text, **kwargs):
            attempts.append(text)
            if len(attempts) == 1:
                waiting.set()
                raise RetryAfter(243)
            return SimpleNamespace(message_id=2)
        message.reply_text.side_effect = send
        async def worker():
            async with runtime.conversation_lock("telegram:123:0:456"):
                await _deliver_reply(update, context=context, container=container, text=table(30))
        sending = asyncio.create_task(worker())
        await waiting.wait()
        await asyncio.wait_for(end_command(update, context), timeout=1)
        await asyncio.wait_for(sending, timeout=1)
        assert runtime.pending_reply("telegram:123:0:456") is None
        assert len(attempts) == 2 and "Conversation ended" in attempts[-1]
        assert all("host-000" not in attempt for attempt in attempts)
        container.sessions.end_thread.assert_awaited_once()
    asyncio.run(exercise())


def test_session_reset_discards_requests_already_queued_for_the_old_session():
    async def exercise():
        message, update, context, container, runtime = environment()
        container.sessions = SimpleNamespace(end_thread=AsyncMock(return_value="telegram:123:0:456:old"))
        message.text = "A new infrastructure question"
        lock = runtime.conversation_lock("telegram:123:0:456")
        async with lock:
            queued = asyncio.create_task(handle_message(update, context))
            await asyncio.sleep(0)
            ending = asyncio.create_task(end_command(update, context))
            await asyncio.sleep(0)
            assert runtime.session_revision("telegram:123:0:456") == 1
        await asyncio.wait_for(asyncio.gather(queued, ending), timeout=1)
        container.agent.respond.assert_not_awaited()
        assert message.reply_text.await_count == 1
        assert "Conversation ended" in message.reply_text.await_args.args[0]
    asyncio.run(exercise())


@pytest.mark.parametrize("text, expected", [("ещё 25", 25), ("25", 25), ("следующие 3 строки", 3),
    ("вывести всё", None), ("все", None), ("all", None), ("more 17 rows", 17),
    ("ещё", 10), ("Show status of host 25", False), ("0", False), ("RAM больше 25", False)])
def test_navigation_is_explicit(text, expected):
    assert continuation_count(text, 10) is expected or continuation_count(text, 10) == expected


def test_stale_and_cross_user_buttons_do_not_read_new_result():
    async def exercise():
        message, update, context, container, runtime = environment()
        await _deliver_reply(update, context=context, container=container, text=table())
        token = runtime.pending_reply("telegram:123:0:456").token
        await _deliver_reply(update, context=context, container=container, text=table(25))
        update.callback_query = SimpleNamespace(
            data=f"nerdush:page:{token}:all",
            answer=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        message.reply_text.reset_mock()
        await reply_page_callback(update, context)
        assert message.reply_text.await_count == 0
        update.callback_query.edit_message_reply_markup.assert_awaited_once_with(
            reply_markup=None
        )
        assert runtime.pending_reply("telegram:123:0:456").shown == 10
        update.effective_user.id = 999
        await reply_page_callback(update, context)
        assert update.callback_query.answer.await_args.kwargs["show_alert"] is True
        container.agent.respond.assert_not_awaited()
    asyncio.run(exercise())


def test_invalid_paging_callback_is_answered_without_reading_result():
    async def exercise():
        message, update, context, container, runtime = environment()
        await _deliver_reply(update, context=context, container=container, text=table())
        update.callback_query = SimpleNamespace(
            data="nerdush:page:bad:all",
            answer=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        message.reply_text.reset_mock()
        await reply_page_callback(update, context)
        assert update.callback_query.answer.await_args.kwargs["show_alert"] is True
        update.callback_query.edit_message_reply_markup.assert_not_awaited()
        assert message.reply_text.await_count == 0
        assert runtime.pending_reply("telegram:123:0:456").shown == 10
        container.agent.respond.assert_not_awaited()
    asyncio.run(exercise())


def test_current_all_button_delivers_every_retained_row():
    async def exercise():
        message, update, context, container, runtime = environment()
        await _deliver_reply(
            update,
            context=context,
            container=container,
            text=table(25),
        )
        reply = runtime.pending_reply("telegram:123:0:456")
        update.callback_query = SimpleNamespace(
            data=f"nerdush:page:{reply.token}:all",
            answer=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        message.reply_text.reset_mock()
        await reply_page_callback(update, context)
        output = "\n".join(
            call.args[0] for call in message.reply_text.await_args_list
        )
        assert "host-010" in output and "host-024" in output
        assert runtime.pending_reply("telegram:123:0:456") .complete
        update.callback_query.answer.assert_awaited_once()
        container.agent.respond.assert_not_awaited()

    asyncio.run(exercise())


def test_partial_button_delivery_publishes_replacement_navigation():
    async def exercise():
        message, update, context, container, runtime = environment()
        await _deliver_reply(
            update,
            context=context,
            container=container,
            text=table(25),
        )
        reply = runtime.pending_reply("telegram:123:0:456")
        update.callback_query = SimpleNamespace(
            data=f"nerdush:page:{reply.token}:10",
            answer=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        message.reply_text.reset_mock()
        await reply_page_callback(update, context)

        assert (reply.shown, reply.remaining) == (20, 5)
        replacement = message.reply_text.await_args
        assert "reply_markup" in replacement.kwargs
        buttons = replacement.kwargs["reply_markup"].inline_keyboard[0]
        assert [button.text for button in buttons] == ["Следующие 5", "Всё", "Блоки"]
        update.callback_query.edit_message_reply_markup.assert_awaited_once_with(
            reply_markup=None
        )

    asyncio.run(exercise())


def test_failed_button_delivery_preserves_pressed_navigation():
    async def exercise():
        message, update, context, container, runtime = environment()
        await _deliver_reply(
            update,
            context=context,
            container=container,
            text=table(25),
        )
        reply = runtime.pending_reply("telegram:123:0:456")
        update.callback_query = SimpleNamespace(
            data=f"nerdush:page:{reply.token}:10",
            answer=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        message.reply_text.reset_mock()
        message.reply_text.side_effect = RuntimeError("delivery failed")

        with pytest.raises(RuntimeError, match="delivery failed"):
            await reply_page_callback(update, context)

        update.callback_query.edit_message_reply_markup.assert_not_awaited()
        assert runtime.pending_reply("telegram:123:0:456") is reply

    asyncio.run(exercise())


def test_expiry_and_result_limit_bound_delivery_memory():
    runtime = TelegramRuntime()
    def make():
        return PendingReply.parse(table(), chunk_size=4000, page_rows=10, width_chars=100)
    one, two = make(), make()
    runtime.retain_reply("one", one, ttl_seconds=900, max_results=1)
    runtime.retain_reply("two", two, ttl_seconds=900, max_results=1)
    assert runtime.pending_reply("one") is None
    two.expires = 0
    assert runtime.pending_reply("two") is None


def test_partial_send_commits_only_delivered_rows():
    async def exercise():
        message, update, context, container, runtime = environment()
        await _deliver_reply(update, context=context, container=container, text=table(), request_id="r")
        reply = runtime.pending_reply("telegram:123:0:456")
        message.reply_text.side_effect = [SimpleNamespace(message_id=2), RuntimeError("delivery broke")]
        with pytest.raises(RuntimeError):
            await _continue_reply(update, context, "ещё 25")
        assert reply.shown == 20
        assert container.turn_receipts.bind_delivery.await_args.kwargs["status"] == "partial"
    asyncio.run(exercise())


def test_large_table_cell_has_complete_details_and_commits_after_all_fragments():
    content = "x" * 12000 + "TAIL-END"
    reply = PendingReply.parse(f"| Entity | Evidence |\n|---|---|\n| last | {content} |",
                              chunk_size=500, page_rows=10, width_chars=60)
    reply.expanded_fields = True
    pages = reply.pages(1)
    assert all(len(page.text) <= 500 for page in pages)
    assert all(page.end == 0 for page in pages[:-1]) and pages[-1].end == 1
    reconstructed = "".join(page.text.partition("**last**\n")[2].removeprefix("Evidence: ") for page in pages)
    assert reconstructed == content
    assert "last" in pages[0].text and "Evidence" in pages[0].text


def test_wide_table_defaults_to_complete_full_width_records():
    headers = ["Host", *[f"Metric {index}" for index in range(1, 10)], "Description"]
    row = ["worker-long-name", *[str(index) for index in range(1, 10)], "important text " * 20]
    pages = render_table(headers, [row], start=1, total=1, width_chars=80,
                         chunk_size=4000, language="en")
    assert len(pages) == 1
    assert pages[0].startswith("**worker-long-name**")
    assert all(f"Metric {i}: {i}" in pages[0] for i in range(1, 10))
    assert row[-1] in pages[0] and "```" not in pages[0] and "Columns" not in pages[0]


def test_prose_and_multiple_tables_are_retained_in_order():
    text = table(11) + "\n\ncoverage\n| State | Count |\n|---|---|\n| unknown | 2 |\n\nLast caveat."
    reply = PendingReply.parse(text, chunk_size=4000, page_rows=10, width_chars=100)
    assert reply.total == 12
    pages = reply.pages(10)
    reply.position = pages[-1].end
    assert reply.shown == 10 and reply.remaining == 2
    remaining = "\n".join(p.text for p in reply.pages(None))
    assert "host-010" in remaining and "⚪" in remaining and "Last caveat" in remaining


def test_small_prose_reply_is_not_paginated():
    async def exercise():
        message, update, context, container, runtime = environment()
        await _deliver_reply(update, context=context, container=container, text="First paragraph.\n\nSecond paragraph.")
        assert runtime.pending_reply("telegram:123:0:456") is None
        assert message.reply_text.await_count == 1
        message.reply_document.assert_not_awaited()
    asyncio.run(exercise())


def test_live_crit_filters_two_queries_at_source_without_graph_query(settings):
    async def exercise():
        message, update, context, container, _ = environment()
        reader = build_reader("/unused", default_catalogue(), timeout_seconds=2)
        requests = []
        async def request(self, lines):
            requests.append(lines)
            if lines[0] == "GET services":
                # A logical monitoring-only host must also be included.
                return [["monitoring-only", "Filesystem /", "check_mk-df", 2, "used 95%", 0, 0]]
            return [["down-host", 1, "ping failed", 0, 0]]
        container.topology2 = SimpleNamespace(reader=reader)
        service = engine(settings, [], Live())
        service.repository.reader = reader
        service.graph.query = AsyncMock()
        container.settings.agent = settings.agent
        container.agent.infrastructure_service = service
        container.agent.query_service = service.graph
        update.update_id = 101
        with patch.object(LivestatusReader, "_request", request):
            await live_crit_command(update, context)
        assert len(requests) == 2
        for lines in requests:
            assert "Filter: state_type = 1" in lines and "Filter: acknowledged = 0" in lines
            assert "Filter: scheduled_downtime_depth = 0" in lines
            assert not any("description =" in line or line.startswith("Limit:") for line in lines)
        assert "Filter: state = 2" in requests[0] and "Filter: state != 0" in requests[1]
        output = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
        assert "monitoring-only" in output and "down-host" in output
        assert "Problem services: 1" in output and "Problem hosts: 1" in output and "<blockquote>" not in output
        assert "data_state" not in output and "availability" not in output
        service.graph.query.assert_not_awaited()
        container.agent.respond.assert_not_awaited()
    asyncio.run(exercise())


def test_live_crit_partial_source_failure_retains_successful_section(settings):
    async def exercise():
        message, update, context, container, _ = environment()
        async def run(name, **kwargs):
            if name == "actionable_hosts":
                raise RuntimeError("source failed")
            return [{"host_name": "node", "description": "Memory", "state": 2, "plugin_output": "ECC"}]
        container.topology2 = SimpleNamespace(reader=SimpleNamespace(run=run))
        service = engine(settings, [], Live())
        service.repository.reader = container.topology2.reader
        container.settings.agent = settings.agent
        container.agent.infrastructure_service = service
        container.agent.query_service = service.graph
        update.update_id = 102
        await live_crit_command(update, context)
        output = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
        assert "ECC" in output and "Problem hosts: not checked" in output
        assert "No actionable host outages" not in output
    asyncio.run(exercise())


def test_code_blocks_preserve_payload_and_balance_each_part():
    payload = "def example():\n    value = 1\n\n    return value\n" * 50
    reply = PendingReply.parse("```python\n" + payload + "```", chunk_size=500,
                              page_rows=10, width_chars=100)
    pages = reply.pages(None)
    assert all(len(page.text) <= 500 and page.text.count("```") == 2 for page in pages)
    reconstructed = "".join(page.text.split("```python\n", 1)[1].rsplit("\n```", 1)[0]
                            for page in pages)
    assert reconstructed == payload.rstrip("\n")


def test_delivery_controls_use_persisted_request_language():
    async def exercise():
        message, update, context, container, runtime = environment()
        container.turn_receipts.get_by_request_id = AsyncMock(return_value=SimpleNamespace(route={"language": "es"}))
        await _deliver_reply(update, context=context, container=container, text=table(), request_id="r")
        assert runtime.pending_reply("telegram:123:0:456").language == "es"
        assert "Restantes" in message.reply_text.await_args.args[0]
    asyncio.run(exercise())


def test_monitoring_quotes_preserve_details_and_wait_for_next_rows():
    from answer_contract import render_problem_report
    from nerdush.config import PresentationSettings
    from nerdush.telegram.formatting import markdown_to_telegram_html
    from nerdush.telegram.paging import PendingReply
    details = "HTTP 502 <upstream> " + "полный текст " * 300
    result = {"rows": [{"host": f"host-{i}", "service": "HTTPS airflow", "state": state,
                       "age": "2d 3h", "output": details if i == 0 else "current"}
                      for i, state in enumerate(["CRIT", "WARN", "OK", "UNKNOWN"])],
              "counts": {"services": 4, "hosts": 0}, "source": "livestatus", "query_complete": True}
    text = render_problem_report(result, settings=PresentationSettings(), language="ru")
    reply = PendingReply.parse(text, chunk_size=900, page_rows=2, width_chars=80, language="ru")
    first = reply.pages(2)
    output = "\n".join(page.text for page in first)
    assert "host-0" in output and "host-1" in output and "host-2" not in output
    assert "🟡" in output and "🔴" in output and "CRIT" not in output and "WARN" not in output
    assert "```" not in output and all(len(page.text) <= 900 for page in first)
    assert output.count("полный") == details.count("полный")
    assert output.count("текст") == details.count("текст")
    html = markdown_to_telegram_html(first[-1].text)
    assert "<blockquote>" not in html and "<pre>" not in html
    reply.position = first[-1].end
    assert reply.shown == 2 and reply.remaining == 2
    later = "\n".join(page.text for page in reply.pages(None))
    assert "host-2" in later and "Показано OK-проверок: 1" in later and "🟢" not in later and "⚪" in later


def test_multiline_quote_has_one_safe_telegram_entity():
    from nerdush.telegram.formatting import markdown_to_telegram_html
    text = "> 🔴 **node1** · 1h\n> Memory: <broken> & data"
    result = markdown_to_telegram_html(text)
    assert result.count("<blockquote>") == 1
    assert "<b>node1</b>" in result and "&lt;broken&gt; &amp;" in result


@pytest.mark.parametrize("layout", ["grid", "auto"])
def test_phone_width_never_splits_columns_into_panels(layout):
    from nerdush.message_formats import default_message_formats
    formats = default_message_formats().model_copy(deep=True)
    formats.table_rendering.layout = layout
    headers = ["Entity", "Field one", "Field two", "Field three", "Field four"]
    row = ["asset-1", "1" * 25, "2" * 25, "3" * 25, "4" * 25]
    pages = render_table(headers, [row], start=1, total=1, width_chars=32, chunk_size=4000, language="en", formats=formats)
    assert all(value in "\n".join(pages) for value in row)
    assert "```" not in "\n".join(pages)
    assert not any("Part" in page for page in pages)


async def test_view_button_reuses_retained_cells_and_preserves_row_cursor():
    message, update, context, container, runtime = environment()
    container.settings.telegram.delivery.compact_table_columns = 2
    text = "| Host | Requested value | Extra info |\n|---|---|---|\n" + "\n".join(
        f"| host-{i:02d} | value-{i:02d} | hidden-information-{'x' * 50}-{i:02d} |" for i in range(23))
    assert not await _deliver_reply(update, context=context, container=container, text=text)
    pending = runtime.pending_reply("telegram:123:0:456")
    assert (pending.shown, pending.remaining) == (10, 13)
    initial = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "value-09" in initial and f"{'x' * 50}-09" in initial
    button = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][-1]
    assert button.text == "Blocks"
    query = SimpleNamespace(data=button.callback_data, answer=AsyncMock(), edit_message_reply_markup=AsyncMock(), message=message)
    update.callback_query = query
    message.reply_text.reset_mock()
    await reply_page_callback(update, context)
    expanded = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert f"hidden-information-{'x' * 50}-09" in expanded
    assert f"hidden-information-{'x' * 50}-10" not in expanded
    assert (pending.shown, pending.remaining) == (10, 13)
    message.reply_text.reset_mock()
    await _continue_reply(update, context, "next")
    assert pending.shown == 20
    assert f"hidden-information-{'x' * 50}-19" in "\n".join(
        call.args[0] for call in message.reply_text.await_args_list
    )
    await _continue_reply(update, context, "all")
    assert runtime.pending_reply("telegram:123:0:456") .complete
    container.agent.respond.assert_not_awaited()


async def test_small_wide_result_keeps_view_switch_accessible_after_all_rows_are_shown():
    message, update, context, container, runtime = environment()
    container.settings.telegram.delivery.compact_table_columns = 1
    text = "| Host | Extra |\n|---|---|\n| one | " + "z" * 100 + " |"
    assert await _deliver_reply(update, context=context, container=container, text=text)
    pending = runtime.pending_reply("telegram:123:0:456")
    assert pending.remaining == 0 and pending.complete
    assert len(message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0]) == 1
    message.reply_text.reset_mock()
    await _continue_reply(update, context, "blocks", token=pending.token)
    assert "z" * 100 in "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert runtime.pending_reply("telegram:123:0:456") .complete
    container.agent.respond.assert_not_awaited()


async def test_inventory_view_switch_keeps_unknown_requested_columns_and_preserves_source():
    message, update, context, container, runtime = environment()
    rows = [("agplenus-desktop", "01"), ("agplenus-desktop", "02"),
            ("agplenus-fepmonster", "45"), ("agplenus-fepmonster", "86"),
            ("agplenus-fepmonster", "85"), ("agplenus-fepmonster", "46"), ("gpu-dm", "02")]
    text = "| Host | GPU model | Vendor | PCI address |\n|---|---|---|---|\n" + "\n".join(
        f"| {host} | — | — | 00000000:{item}:00.0 |" for host, item in rows)
    await _deliver_reply(update, context=context, container=container, text=text)
    pending = runtime.pending_reply("telegram:123:0:456")
    initial = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "<pre><code>" in initial and "<blockquote>" not in initial
    assert "GPU model" in initial and "Vendor" in initial
    assert "common prefix" not in initial and "00000000:" in initial
    grid = initial.partition("<pre><code>")[2].partition("</code></pre>")[0]
    assert "00000000:" in grid
    assert "GPU model" in grid and "Vendor" in grid
    assert initial.count("agplenus-fepmonster") == 1
    assert sum("00000000:" in line for line in initial.splitlines()) == 7
    assert pending.shown == 7 and pending.remaining == 0
    assert pending.complete
    assert message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text == "Blocks"
    assert [unit.row[-1] for unit in pending.units] == [f"00000000:{item}:00.0" for _, item in rows]
    message.reply_text.reset_mock()
    await _continue_reply(update, context, "blocks", token=pending.token)
    expanded = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert expanded.count("PCI address: 00000000:") == 7
    assert "GPU model: —" in expanded and "Vendor: —" in expanded
    assert runtime.pending_reply("telegram:123:0:456") .complete
    container.agent.respond.assert_not_awaited()


def test_empty_column_and_prefix_decisions_use_all_retained_rows_not_the_current_page():
    text = "| Entity | Model | Address |\n|---|---|---|\n" + "\n".join([
        "| first-long-entity | — | namespace:aa |",
        "| other-long-entity | model-A | different:bb |"])
    reply = PendingReply.parse(text, chunk_size=4000, page_rows=1, width_chars=32)
    assert reply.has_details  # Wide descriptive values remain available in full.
    first = reply.pages(1)
    assert "```text" in first[0].text and "namespace:aa" in reply.units[0].row
    assert reply.units[0].compact_empty_columns == ()
    reply.position = first[-1].end
    assert "model-A" in reply.pages(1)[0].text
    assert not reply.units[0].compact_prefixes


def test_namespace_compaction_is_general_lossless_and_configurable():
    from nerdush.presentation.delivery import DeliveryPolicy
    text = "| Entity | Count | Address | Missing |\n|---|---|---|---|\n" + "\n".join([
        "| abcdefghijklmn-1 | 0 | /inventory/devices/aa | — |",
        "| abcdefghijklmn-2 | 1 | /inventory/devices/bb | — |"])
    reply = PendingReply.parse(text, chunk_size=4000, page_rows=10, width_chars=32)
    output = "\n".join(page.text for page in reply.pages(None))
    assert "```text" in output and "common prefix" in output
    assert "/inventory/devices/" in output and "Count" in output
    assert reply.units[0].row == ["abcdefghijklmn-1", "0", "/inventory/devices/aa", "—"]
    disabled = PendingReply.parse(text, chunk_size=4000, page_rows=10, width_chars=32,
        delivery_policy=DeliveryPolicy(compact_table_hide_empty_columns=False,
                                       compact_table_common_prefix_min_chars=0))
    assert disabled.has_details
    full = "\n".join(page.text for page in disabled.pages(None))
    assert "/inventory/devices/aa" in full and "/inventory/devices/bb" in full
    assert "common prefix" not in full
    assert disabled.units[0].row[-2:] == ["/inventory/devices/aa", "—"]
    disabled.expand_details()
    expanded = "\n".join(page.text for page in disabled.pages(None))
    assert "/inventory/devices/aa" in expanded and "Missing: —" in expanded


def test_unknown_only_table_keeps_its_fields_and_values():
    reply = PendingReply.parse("| Field A | Field B |\n|---|---|\n| — | — |",
                               chunk_size=4000, page_rows=10, width_chars=32)
    assert not reply.has_details
    output = "\n".join(page.text for page in reply.pages(None))
    assert "Field A" in output and "Field B" in output and output.count("—") == 2


def test_compact_grid_keeps_unicode_cells_intact_and_within_display_width():
    text = "| Entity | Address |\n|---|---|\n" + "\n".join([
        "| abcdefghijklmn-1 | namespace:東京abcdefghij |",
        "| cafe\u0301abcdefghij-2 | namespace:abcdefghijklmn |"])
    reply = PendingReply.parse(text, chunk_size=4000, page_rows=10, width_chars=32)
    output = "\n".join(page.text for page in reply.pages(None))
    assert "common prefix" in output
    grid = output.partition("```text\n")[2].partition("\n```")[0]
    # Each identity takes 16 display cells; each value takes 14. Mixed-width
    # characters and a combining accent must not add padding or break a cell.
    assert "abcdefghijklmn-1  東京abcdefghij" in grid.splitlines()
    assert "cafe\u0301abcdefghij-2  abcdefghijklmn" in grid.splitlines()


def test_narrow_table_keeps_all_meaningful_columns_despite_the_wide_table_limit():
    from nerdush.presentation.delivery import DeliveryPolicy
    reply = PendingReply.parse("| A | B | C |\n|---|---|---|\n| 1 | 2 | 3 |",
        chunk_size=4000, page_rows=10, width_chars=32, delivery_policy=DeliveryPolicy(compact_table_columns=1))
    assert not reply.has_details
    output = "\n".join(page.text for page in reply.pages(None))
    assert "A" in output and "B" in output and "C" in output


async def test_switch_view_removes_previous_delivered_view_only_after_replacement():
    """Successful view replacement keeps the row cursor and retires old messages."""
    message, update, context, container, runtime = environment()
    counter = iter(range(100, 200))
    async def send(*args, **kwargs):
        return SimpleNamespace(message_id=next(counter))
    message.reply_text = AsyncMock(side_effect=send)
    bot = SimpleNamespace(delete_message=AsyncMock(), do_api_request=AsyncMock(side_effect=send))
    message.get_bot = lambda: bot
    await _deliver_reply(update, context=context, container=container, text=table(4))
    pending = runtime.pending_reply("telegram:123:0:456")
    old_ids = list(pending.view_message_ids)
    old_notice = pending.notice_message_id
    assert old_ids and old_notice
    await _continue_reply(update, context, "blocks", token=pending.token)
    assert pending.shown == 4 and pending.remaining == 0
    assert {call.kwargs["message_id"] for call in bot.delete_message.await_args_list} == {*old_ids, old_notice}
    count = message.reply_text.await_count
    await _continue_reply(update, context, "blocks", token=pending.token)
    assert message.reply_text.await_count == count


async def test_view_replacement_retries_notice_before_retiring_old_view():
    """A sent replacement must survive a failed notice without orphaning its old view."""
    from telegram.error import BadRequest
    message, update, context, container, runtime = environment()
    counter = iter(range(200, 300))

    async def send(*args, **kwargs):
        return SimpleNamespace(message_id=next(counter))

    message.reply_text = AsyncMock(side_effect=send)
    bot = SimpleNamespace(delete_message=AsyncMock(), do_api_request=AsyncMock(side_effect=send))
    message.get_bot = lambda: bot
    await _deliver_reply(update, context=context, container=container, text=table(4))
    pending = runtime.pending_reply("telegram:123:0:456")
    retired = {*pending.view_message_ids, pending.notice_message_id}
    message.reply_text = AsyncMock(side_effect=BadRequest("notice rejected"))
    with pytest.raises(BadRequest):
        await _continue_reply(update, context, "blocks", token=pending.token)
    assert pending.retiring_view_message_ids and not pending.view_fragments
    bot.delete_message.assert_not_awaited()
    message.reply_text = AsyncMock(side_effect=send)
    await _continue_reply(update, context, "blocks", token=pending.token)
    assert {call.kwargs["message_id"] for call in bot.delete_message.await_args_list} == retired
    assert not pending.retiring_view_message_ids
    assert pending.shown == 4
