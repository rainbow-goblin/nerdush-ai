import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TimedOut

from nerdush import __version__
from nerdush.config import TelegramActivitySettings
from nerdush.hitl import ActionProposal
from nerdush.telegram.handlers import (
    _claim_telegram_update,
    _conversation_id,
    _format_nmap_networks,
    _large_result_caption,
    _telegram_table_pages,
    _reply_chunks,
    _reply_text_chunks,
    action_approve_command,
    action_status_command,
    end_command,
    handle_message,
    hello_command,
    live_discovery_command,
    live_summary_command,
    new_command,
    set_commands,
    status_command,
    tools_command,
)
from nerdush.telegram.runtime import TelegramRuntime


# Set up the test scenario for context.
def _context(container):
    return SimpleNamespace(
        application=SimpleNamespace(
            bot_data={
                "container": container,
                "telegram_runtime": TelegramRuntime(),
            }
        ),
        args=[],
    )


# Update the requested value.
def _update(message=None):
    message = message or SimpleNamespace(
        text="hello",
        caption=None,
        reply_to_message=None,
        forward_origin=None,
        message_thread_id=None,
        reply_text=AsyncMock(),
    )
    chat = SimpleNamespace(id=123, send_action=AsyncMock())
    return SimpleNamespace(
        effective_message=message,
        effective_chat=chat,
        effective_user=SimpleNamespace(id=456),
    )


# Regression case: hello command reports product version and health.
def test_hello_command_reports_product_version_and_health() -> None:
    redis = SimpleNamespace(runtime=SimpleNamespace(ping=AsyncMock()))
    message = SimpleNamespace(message_thread_id=None, reply_text=AsyncMock())
    update = _update(message)
    context = _context(SimpleNamespace(redis=redis))

    asyncio.run(hello_command(update, context))

    response = message.reply_text.await_args.args[0]
    assert "Nerdush AI" in response
    assert f"Version: {__version__}" in response
    assert "Redis connected" in response
    assert "/profiling" in response


# Regression case: status command reports active session without routing fields.
def test_status_command_reports_active_session_without_routing_fields() -> None:
    now = time.time()
    sessions = SimpleNamespace(
        current_thread=AsyncMock(return_value="telegram:123:0:456:session-123"),
        metadata=AsyncMock(
            return_value={
                "session_id": "session-123",
                "state": "active",
                "turn_count": "4",
                "created_at": str(now - 3600),
                "updated_at": str(now - 30),
                "llm_calls": "3",
                "llm_prompt_tokens": "1000",
                "llm_cached_prompt_tokens": "800",
                "llm_completion_tokens": "200",
                "llm_total_tokens": "1200",
                "llm_last_prompt_tokens": "400",
                "llm_last_cached_prompt_tokens": "350",
                "llm_last_completion_tokens": "50",
                "llm_last_total_tokens": "450",
                "llm_last_model": "gpt-5.6-luna",
                "llm_prompt_size_measured_calls": "2",
                "llm_stable_prompt_bytes": "3072",
                "llm_dynamic_prompt_bytes": "6144",
                "llm_last_stable_prompt_bytes": "1024",
                "llm_last_dynamic_prompt_bytes": "4096",
            }
        ),
    )
    message = SimpleNamespace(message_thread_id=None, reply_text=AsyncMock())
    update = _update(message)
    timings = SimpleNamespace(thread_summary=lambda _: {"observed": 4, "failed": 1})
    context = _context(SimpleNamespace(sessions=sessions, request_timings=timings))

    asyncio.run(status_command(update, context))

    response = message.reply_text.await_args.args[0]
    assert "Nerdush AI · chat status" in response
    assert "Session: session-123" in response
    assert "Started:" in response
    assert "Last activity:" in response
    assert "Turns: 4" in response
    assert "Requests on this worker: 4 observed; 1 failed before turn persistence" in response
    assert "Tokens: 1,200 total" in response
    assert "Prompt cache: 800/1,000 (80.0%, good)" in response
    assert "Prompt text UTF-8 (2/3 measured calls): stable 3.0 KiB; dynamic 6.0 KiB" in response
    assert "Last call text: stable 1.0 KiB; dynamic 4.0 KiB" in response
    assert "Last model: gpt-5.6-luna" in response
    assert "Active requests: none" in response
    assert "Route" not in response
    assert "Style" not in response


# Regression case: command menu contains only the public operator commands.
def test_command_menu_contains_only_the_public_operator_commands() -> None:
    bot = SimpleNamespace(set_my_commands=AsyncMock())
    asyncio.run(set_commands(SimpleNamespace(bot=bot)))

    commands = bot.set_my_commands.await_args_list[0].args[0]
    command_names = [command.command for command in commands]
    assert command_names == [
        "hello",
        "live_crit",
        "chat_status",
        "chat_new",
        "chat_end",
        "profiling",
    ]


# Set up the test scenario for pending action.
def _pending_action() -> ActionProposal:
    now = time.time()
    return ActionProposal(
        proposal_id="a" * 32,
        action="test_change",
        title="Test change",
        description="Apply reviewed change",
        risk="medium",
        target="node2",
        parameters={"mode": "safe"},
        requested_by_user_id=456,
        chat_id=123,
        thread_id="thread-1",
        request_id="request-1",
        created_at=now,
        expires_at=now + 900,
        evidence_expires_at=now + 120,
        idempotency_key="b" * 64,
    )


# Regression case: action status is visible only to matching user and chat.
def test_action_status_is_visible_only_to_matching_user_and_chat() -> None:
    proposal = _pending_action()
    hitl = SimpleNamespace(get=AsyncMock(return_value=proposal))
    update = _update()
    context = _context(SimpleNamespace(hitl=hitl))
    context.args = [proposal.proposal_id]

    asyncio.run(action_status_command(update, context))

    response = update.effective_message.reply_text.await_args.args[0]
    assert "Action: Test change" in response
    assert "Target: node2" in response

    update.effective_user.id = 999
    asyncio.run(action_status_command(update, context))
    assert (
        update.effective_message.reply_text.await_args.args[0]
        == "Action proposal is not accessible."
    )


# Regression case: action approval passes verified telegram identity and chat.
def test_action_approval_passes_verified_telegram_identity_and_chat() -> None:
    proposal = replace(_pending_action(), status="completed", result_code="applied")
    hitl = SimpleNamespace(decide=AsyncMock(return_value=proposal))
    update = _update()
    context = _context(SimpleNamespace(hitl=hitl))
    context.args = [proposal.proposal_id]

    asyncio.run(action_approve_command(update, context))

    hitl.decide.assert_awaited_once_with(
        proposal.proposal_id,
        user_id=456,
        chat_id=123,
        approved=True,
    )
    assert "Status: completed" in update.effective_message.reply_text.await_args.args[0]


# Regression case: status does not create context when none is active.
def test_status_does_not_create_context_when_none_is_active() -> None:
    sessions = SimpleNamespace(current_thread=AsyncMock(return_value=None))
    message = SimpleNamespace(message_thread_id=None, reply_text=AsyncMock())
    update = _update(message)
    context = _context(SimpleNamespace(sessions=sessions))

    asyncio.run(status_command(update, context))

    message.reply_text.assert_awaited_once_with(
        "Nerdush AI · chat status\n"
        "No active conversation. Send a message or use /chat_new.",
        do_quote=False,
    )


# Regression case: new command starts session.
def test_new_command_starts_session() -> None:
    sessions = SimpleNamespace(
        new_thread=AsyncMock(return_value="telegram:123:0:456:session-123")
    )
    message = SimpleNamespace(message_thread_id=None, reply_text=AsyncMock())
    update = _update(message)
    context = _context(SimpleNamespace(sessions=sessions))

    asyncio.run(new_command(update, context))

    sessions.new_thread.assert_awaited_once_with("telegram:123:0:456")
    assert "session-123" in message.reply_text.await_args.args[0]


# Regression case: end command closes context without creating another.
def test_end_command_closes_context_without_creating_another() -> None:
    sessions = SimpleNamespace(
        end_thread=AsyncMock(return_value="telegram:123:0:456:session-123")
    )
    message = SimpleNamespace(message_thread_id=None, reply_text=AsyncMock())
    update = _update(message)
    context = _context(SimpleNamespace(sessions=sessions))

    asyncio.run(end_command(update, context))

    sessions.end_thread.assert_awaited_once_with("telegram:123:0:456")
    response = message.reply_text.await_args.args[0]
    assert "Conversation ended: session-123" in response
    assert "next message will start a new context" in response


# Regression case: telegram table pages render mobile sized code blocks.
def test_telegram_table_pages_render_mobile_sized_code_blocks() -> None:
    pages = _telegram_table_pages(
        "\n".join(
            [
                "**node2 — ZFS datasets**",
                "",
                "| Dataset | Used | Mountpoint |",
                "|---|---|---|",
                "| dpool16/cpbclouds/agplenus/workarea | 48.5 TiB | /cpbclouds/agplenus/workarea |",
                "| dpool16/cpbclouds/casterra/app_data | 438 TiB | /cpbclouds/casterra/app_data |",
                "| dpool16/cpbclouds/finallyfoods/workarea | 24.3 TiB | /cpbclouds/finallyfoods/workarea |",
            ]
        ),
        rows_per_page=2,
    )

    assert len(pages) == 2
    assert "**node2 — ZFS datasets**" in pages[0]
    assert "> Rows 1–2 of 3" in pages[0]
    assert "> Rows 3–3 of 3" in pages[1]
    assert "```text" in pages[0]
    assert "dpool16/cpbclouds/agplenus/workarea" in pages[0]
    assert "dpool16/cpbclouds/finallyfoods/workarea" in pages[1]


# Regression case: telegram table pages render single column host list.
def test_telegram_table_pages_render_single_column_host_list() -> None:
    pages = _telegram_table_pages(
        "| Host |\n|---|\n| node1 |\n| node2 |\n| node3 |",
        rows_per_page=2,
    )

    assert len(pages) == 2
    assert "> Rows 1–2 of 3" in pages[0]
    assert "```text\nHost" in pages[0]
    assert "node3" in pages[1]


def test_wide_hardware_table_becomes_labeled_records_without_padding() -> None:
    model = "AMD EPYC 73F3 16-Core Processor"
    text = f"| Host | CPU | RAM | Disks |\n|---|---|---|---|\n| pve1 | {model} | 1024 GiB | 4 × Samsung SSD 870, 500 GB each |"
    pages = _telegram_table_pages(text, 10, width_chars=60)
    assert len(pages) == 1
    assert "Host: pve1" in pages[0] and f"CPU: {model}" in pages[0]
    assert "RAM: 1024 GiB" in pages[0] and "500 GB each" in pages[0]
    assert "```" not in pages[0] and "---" not in pages[0]


def test_table_values_with_literal_pipe_keep_their_column() -> None:
    pages = _telegram_table_pages("| Host | Model |\n|---|---|\n| node | vendor\\|model |", 10)
    assert len(pages) == 1 and "vendor|model" in pages[0]
    assert "> Rows 1–1 of 1" in pages[0]

# Regression case: agent reply uses telegram html.
def test_agent_reply_uses_telegram_html() -> None:
    message = SimpleNamespace(
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=901))
    )
    update = SimpleNamespace(effective_message=message)

    delivered = asyncio.run(_reply_chunks(update, "- **Important**", 4000))

    message.reply_text.assert_awaited_once_with(
        "• <b>Important</b>",
        parse_mode=ParseMode.HTML,
    )
    assert delivered == (901,)


# Regression case: agent reply falls back to plain text.
def test_agent_reply_falls_back_to_plain_text() -> None:
    message = SimpleNamespace(
        reply_text=AsyncMock(side_effect=[BadRequest("bad entities"), None])
    )
    update = SimpleNamespace(effective_message=message)

    asyncio.run(_reply_chunks(update, "- **Important**", 4000))

    assert message.reply_text.await_count == 2
    message.reply_text.assert_awaited_with("• Important")


# Regression case: agent reply retries after telegram flood control.
def test_agent_reply_retries_after_telegram_flood_control() -> None:
    message = SimpleNamespace(reply_text=AsyncMock(side_effect=[RetryAfter(2), None]))
    update = SimpleNamespace(effective_message=message)

    with patch(
        "nerdush.telegram.handlers.asyncio.sleep",
        new=AsyncMock(),
    ) as sleep_mock:
        asyncio.run(_reply_chunks(update, "answer", 4000))

    assert message.reply_text.await_count == 2
    sleep_mock.assert_awaited_once_with(2.25)


# Regression case: deterministic reply uses extended timeouts and retries timed out send.
def test_deterministic_reply_uses_extended_timeouts_and_retries_timed_out_send() -> (
    None
):
    message = SimpleNamespace(reply_text=AsyncMock(side_effect=[TimedOut(), None]))
    update = SimpleNamespace(effective_message=message)
    container = SimpleNamespace(
        settings=SimpleNamespace(
            telegram=SimpleNamespace(
                reply_chunk_size=4000,
                reply_timeout_seconds=30.0,
            )
        )
    )

    with patch(
        "nerdush.telegram.handlers.asyncio.sleep",
        new=AsyncMock(),
    ) as sleep_mock:
        asyncio.run(_reply_text_chunks(update, "cached discovery", container))

    assert message.reply_text.await_count == 2
    assert message.reply_text.await_args.kwargs == {
        "read_timeout": 30.0,
        "write_timeout": 30.0,
        "connect_timeout": 10.0,
        "pool_timeout": 10.0,
    }
    sleep_mock.assert_awaited_once_with(0.5)


# Regression case: live summary is deterministic and does not call llm.
def test_live_summary_is_deterministic_and_does_not_call_llm() -> None:
    topology = SimpleNamespace(
        monitoring_summary=AsyncMock(
            return_value={
                "hosts": {"up": 5, "down": 1, "unreachable": 0, "pending": 0},
                "services": {"ok": 40, "warn": 2, "crit": 1, "unknown": 0},
            }
        )
    )
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={"container": SimpleNamespace(topology=topology)}
        ),
        args=[],
    )

    asyncio.run(live_summary_command(update, context))

    response = message.reply_text.await_args.args[0]
    assert "Hosts: UP 5 | DOWN 1" in response
    assert "Services: OK 40 | WARN 2 | CRIT 1" in response


# Regression case: live discovery force refreshes without calling llm.
def test_live_discovery_force_refreshes_without_calling_llm() -> None:
    discovery = SimpleNamespace(
        discover=AsyncMock(
            return_value={
                "network_count": 1,
                "host_count": 2,
                "fping_timeout_ms": 2000,
                "cache_ttl_seconds": 86400,
                "networks": [
                    {
                        "network_id": "servers",
                        "name": "Servers",
                        "cidr": "192.0.2.0/29",
                        "host_count": 2,
                        "hosts": ["192.0.2.2", "192.0.2.3"],
                    }
                ],
            }
        )
    )
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    container = SimpleNamespace(
        network_discovery=discovery,
        settings=SimpleNamespace(telegram=SimpleNamespace(reply_chunk_size=4000)),
    )
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"container": container}),
        args=["servers"],
    )

    asyncio.run(live_discovery_command(update, context))

    discovery.discover.assert_awaited_once_with(
        network_id="servers", force_refresh=True
    )
    response = message.reply_text.await_args.args[0]
    assert "Network discovery refreshed" in response
    assert "192.0.2.2" in response


# Regression case: live discovery nmap refreshes only expired host stages.
def test_live_discovery_nmap_refreshes_only_expired_host_stages() -> None:
    result = {
        "network_count": 1,
        "host_count": 1,
        "profile": "two-stage-v3",
        "fast_cache_ttl_seconds": 21600,
        "deep_cache_ttl_seconds": 259200,
        "target_hosts_by_network": {"servers": ["192.0.2.2"]},
        "networks": [
            {
                "network_id": "servers",
                "name": "Servers",
                "cidr": "192.0.2.0/29",
                "host_count": 1,
                "fast_scanned_host_count": 1,
                "deep_scanned_host_count": 0,
                "hosts": [
                    {
                        "ip": "192.0.2.2",
                        "hostname": "node.example",
                        "ports": [],
                        "scan_stages": {
                            "fast": {
                                "available": True,
                                "refreshed": True,
                                "ttl_remaining_seconds": 21600,
                            },
                            "deep": {
                                "available": True,
                                "refreshed": False,
                                "ttl_remaining_seconds": 80000,
                            },
                        },
                    }
                ],
            }
        ],
    }
    discovery = SimpleNamespace(discover_nmap=AsyncMock(side_effect=[result, result]))
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    container = SimpleNamespace(
        network_discovery=discovery,
        settings=SimpleNamespace(telegram=SimpleNamespace(reply_chunk_size=4000)),
    )
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"container": container}),
        args=["nmap", "servers"],
    )

    asyncio.run(live_discovery_command(update, context))

    assert discovery.discover_nmap.await_args_list[0].kwargs == {
        "network_id": "servers",
        "stage": "fast",
        "force_refresh": False,
    }
    assert discovery.discover_nmap.await_args_list[1].kwargs == {
        "network_id": "servers",
        "stage": "deep",
        "force_refresh": False,
        "target_hosts_by_network": {"servers": ["192.0.2.2"]},
    }
    first_response = message.reply_text.await_args_list[0].args[0]
    second_response = message.reply_text.await_args_list[1].args[0]
    assert "Fast nmap stage complete" in first_response
    assert "deep scan has not started yet" in first_response
    assert "fast: refreshed" in first_response
    assert "Deep nmap stage complete" in second_response
    assert "deep: cached" in second_response


# Regression case: live discovery does not start deep when fast reply cannot be
# delivered.
def test_live_discovery_does_not_start_deep_when_fast_reply_cannot_be_delivered() -> (
    None
):
    result = {
        "network_count": 1,
        "host_count": 0,
        "fast_cache_ttl_seconds": 21600,
        "deep_cache_ttl_seconds": 259200,
        "networks": [],
    }
    discovery = SimpleNamespace(discover_nmap=AsyncMock(return_value=result))
    message = SimpleNamespace(
        reply_text=AsyncMock(
            side_effect=[TimedOut(), TimedOut(), TimedOut(), TimedOut()]
        )
    )
    update = SimpleNamespace(effective_message=message)
    container = SimpleNamespace(
        network_discovery=discovery,
        settings=SimpleNamespace(
            telegram=SimpleNamespace(
                reply_chunk_size=4000,
                reply_timeout_seconds=30.0,
            )
        ),
    )
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"container": container}),
        args=["nmap", "servers"],
    )

    with patch(
        "nerdush.telegram.handlers.asyncio.sleep",
        new=AsyncMock(),
    ):
        asyncio.run(live_discovery_command(update, context))

    discovery.discover_nmap.assert_awaited_once_with(
        network_id="servers",
        stage="fast",
        force_refresh=False,
    )
    assert message.reply_text.await_count == 4


# Regression case: nmap partial failures are rendered with skipped hosts and reason.
def test_nmap_partial_failures_are_rendered_with_skipped_hosts_and_reason() -> None:
    lines = _format_nmap_networks(
        [
            {
                "network_id": "servers",
                "cidr": "192.0.2.0/29",
                "host_count": 1,
                "hosts": [],
                "deep_skipped_no_fast_hosts": ["192.0.2.3"],
                "scan_errors": [
                    {
                        "stage": "fast",
                        "protocol": "fast",
                        "hosts": ["192.0.2.3"],
                        "error_type": "RuntimeError",
                        "message": "nmap timeout",
                    }
                ],
            }
        ]
    )

    rendered = "\n".join(lines)
    assert "deep skipped (fast unavailable): 192.0.2.3" in rendered
    assert "fast/fast failed for 192.0.2.3: RuntimeError: nmap timeout" in rendered


# Regression case: tools command lists runtime tools.
def test_tools_command_lists_runtime_tools() -> None:
    message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    container = SimpleNamespace(
        agent=SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name="get_monitoring_summary",
                    description="Get current state counts. Full internal instructions.",
                ),
                SimpleNamespace(
                    name="search_conversation_segments",
                    description="Search archived conversations. Full internal instructions.",
                ),
            ]
        ),
        settings=SimpleNamespace(
            telegram=SimpleNamespace(
                reply_chunk_size=4000,
                activity=TelegramActivitySettings(enabled=False),
            )
        ),
    )
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"container": container}),
        args=[],
    )

    asyncio.run(tools_command(update, context))
    response = message.reply_text.await_args.args[0]
    assert response == (
        "Agent tools · 2\n\n"
        "Monitoring\n"
        "• get_monitoring_summary — Current Check_MK state totals\n\n"
        "Memory\n"
        "• search_conversation_segments — Search archived conversations"
    )
    message.reply_document.assert_not_awaited()


# Regression case: handle message goes directly to agent without classifier.
def test_handle_message_goes_directly_to_agent_without_classifier() -> None:
    sessions = SimpleNamespace(
        active_thread=AsyncMock(return_value="telegram:123:0:456:session-123")
    )
    agent = SimpleNamespace(respond=AsyncMock(return_value="answer"))
    turn_receipts = SimpleNamespace(bind_delivery=AsyncMock())
    container = SimpleNamespace(
        sessions=sessions,
        agent=agent,
        turn_receipts=turn_receipts,
        settings=SimpleNamespace(
            telegram=SimpleNamespace(
                reply_chunk_size=4000,
                activity=TelegramActivitySettings(enabled=False),
            )
        ),
    )
    message = SimpleNamespace(
        text="Why is node3 down?",
        caption=None,
        reply_to_message=None,
        forward_origin=None,
        message_thread_id=None,
        message_id=789,
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=901)),
    )
    update = _update(message)
    context = _context(container)

    asyncio.run(handle_message(update, context))

    agent.respond.assert_awaited_once()
    assert agent.respond.await_args.args[1] == "Why is node3 down?"
    assert agent.respond.await_args.kwargs["request_origin"] == {
        "channel": "telegram",
        "chat_id": 123,
        "user_id": 456,
        "message_id": 789,
    }
    message.reply_text.assert_awaited_once_with("answer", parse_mode=ParseMode.HTML)
    turn_receipts.bind_delivery.assert_awaited_once()
    assert turn_receipts.bind_delivery.await_args.kwargs == {
        "chat_id": 123,
        "output_message_ids": [901],
        "status": "complete",
    }


# Regression case: handle reply preserves replied message as context.
def test_handle_reply_preserves_replied_message_as_context() -> None:
    sessions = SimpleNamespace(
        active_thread=AsyncMock(return_value="telegram:123:0:456:session-123")
    )
    agent = SimpleNamespace(respond=AsyncMock(return_value="ok"))
    container = SimpleNamespace(
        sessions=sessions,
        agent=agent,
        settings=SimpleNamespace(
            telegram=SimpleNamespace(
                reply_chunk_size=4000,
                activity=TelegramActivitySettings(enabled=False),
            )
        ),
    )
    replied = SimpleNamespace(text="Host node3 is DOWN", caption=None)
    message = SimpleNamespace(
        text="Analyze this",
        caption=None,
        reply_to_message=replied,
        forward_origin=None,
        message_thread_id=None,
        reply_text=AsyncMock(),
    )
    update = _update(message)
    context = _context(container)

    asyncio.run(handle_message(update, context))

    user_text = agent.respond.await_args.args[1]
    assert "[Message being replied to]\nHost node3 is DOWN" in user_text
    assert "[Current user message]\nAnalyze this" in user_text
    assert agent.respond.await_args.kwargs["routing_text"] == "Analyze this"


# Regression case: oversized agent reply is delivered as document.
def test_oversized_agent_reply_is_delivered_as_document() -> None:
    message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    text = "# Full result\n" + ("x" * 200)

    asyncio.run(
        _reply_chunks(
            update,
            text,
            4000,
            file_threshold_chars=100,
            reply_timeout_seconds=30.0,
        )
    )

    message.reply_text.assert_not_awaited()
    message.reply_document.assert_awaited_once()
    kwargs = message.reply_document.await_args.kwargs
    assert kwargs["filename"].startswith("nerdush-answer-")
    assert kwargs["filename"].endswith(".md")
    assert kwargs["parse_mode"] == ParseMode.HTML
    assert "Full result attached" in kwargs["caption"]
    assert len(kwargs["caption"]) < 800


def test_oversized_nested_table_cell_is_delivered_intact_as_document() -> None:
    """A code block containing an enormous cell must never be cut across messages."""
    message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
    text = "| Host | Disks |\n|---|---|\n| node2 | " + ("nested-disk-data " * 500) + " |"
    asyncio.run(_reply_chunks(SimpleNamespace(effective_message=message), text, 4000,
                              file_threshold_chars=4096))
    message.reply_text.assert_not_awaited()
    message.reply_document.assert_awaited_once()
    document = message.reply_document.await_args.kwargs["document"]
    assert document.getvalue().decode("utf-8") == text


def test_long_table_with_bounded_pages_stays_in_chat() -> None:
    """Tables within the total response budget retain their configured chat pages."""
    message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
    text = "| Host | Address |\n|---|---|\n" + "\n".join(
        f"| host-{index} | 192.0.2.{index} |" for index in range(78))
    asyncio.run(_reply_chunks(SimpleNamespace(effective_message=message), text, 4000,
                              file_threshold_chars=4096, table_page_rows=10))
    message.reply_document.assert_not_awaited()
    assert message.reply_text.await_count == 8


def test_large_table_uses_the_same_total_file_budget_as_other_answers() -> None:
    message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
    text = "| Entity | Address |\n|---|---|\n" + "\n".join(
        f"| entity-{index} | 192.0.2.{index} |" for index in range(180))
    asyncio.run(_reply_chunks(SimpleNamespace(effective_message=message), text, 4000,
                              file_threshold_chars=4096, table_page_rows=10))
    message.reply_text.assert_not_awaited()
    message.reply_document.assert_awaited_once()
    assert message.reply_document.await_args.kwargs["document"].getvalue().decode() == text


def test_oversized_formatted_page_is_not_split_when_total_budget_is_larger() -> None:
    message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
    text = "| Entity | Evidence |\n|---|---|\n| last-entity | " + "x" * 3985 + " |"
    asyncio.run(_reply_chunks(SimpleNamespace(effective_message=message), text, 4000,
                              file_threshold_chars=100000))
    message.reply_text.assert_not_awaited()
    message.reply_document.assert_awaited_once()
    assert message.reply_document.await_args.kwargs["document"].getvalue().decode() == text


def test_large_full_detail_records_are_delivered_intact_as_document() -> None:
    message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
    text = "Полная инвентаризация.\n\n" + "\n\n".join(
        f"{i + 1}.\n- Host: node-{i}\n- Serial: serial-{i}" for i in range(120))
    asyncio.run(_reply_chunks(SimpleNamespace(effective_message=message), text, 4000,
                              file_threshold_chars=4096))
    message.reply_text.assert_not_awaited()
    message.reply_document.assert_awaited_once()
    assert message.reply_document.await_args.kwargs["document"].getvalue().decode() == text


# Regression case: document delivery falls back to plain caption on bad html.
def test_document_delivery_falls_back_to_plain_caption_on_bad_html() -> None:
    message = SimpleNamespace(
        reply_document=AsyncMock(
            side_effect=[BadRequest("Can't parse entities: unmatched end tag"), None]
        )
    )
    update = SimpleNamespace(effective_message=message)

    asyncio.run(
        _reply_chunks(
            update,
            "# Full result\n" + ("x" * 200),
            4000,
            file_threshold_chars=100,
            reply_timeout_seconds=30.0,
        )
    )

    assert message.reply_document.await_count == 2
    first = message.reply_document.await_args_list[0].kwargs
    second = message.reply_document.await_args_list[1].kwargs
    assert first["parse_mode"] == ParseMode.HTML
    assert "parse_mode" not in second
    assert second["caption"].startswith("Full result attached")


# Regression case: large result caption preserves readable structure.
def test_large_result_caption_preserves_readable_structure() -> None:
    caption = _large_result_caption(
        "# Incident summary\n\n"
        "- Host: node3\n"
        "- State: DOWN\n\n"
        "Next steps:\n"
        "1. Check power\n"
        "2. Check the switch port"
    )

    assert caption.startswith("<b>Preview</b>\n\n<b>Incident summary</b>\n\n")
    assert "• Host: node3\n• State: DOWN" in caption
    assert "Next steps:\n1. Check power\n2. Check the switch port" in caption
    assert "Incident summary • Host" not in caption
    assert caption.endswith("Full result attached · 100 characters")


# Regression case: large result caption converts markdown table to formatted list.
def test_large_result_caption_converts_markdown_table_to_formatted_list() -> None:
    caption = _large_result_caption(
        "# Live status\n\n"
        "| Category | Detail |\n"
        "|---|---|\n"
        "| **Host state** | **DOWN**<br>100% packet loss |\n"
        "| Downtime | None |"
    )

    assert "|" not in caption
    assert "• <b>Host state:</b> <b>DOWN</b>; 100% packet loss" in caption
    assert "• <b>Downtime:</b> None" in caption


# Regression case: oversized deterministic reply is delivered as document.
def test_oversized_deterministic_reply_is_delivered_as_document() -> None:
    message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    container = SimpleNamespace(
        settings=SimpleNamespace(
            telegram=SimpleNamespace(
                reply_chunk_size=4000,
                reply_timeout_seconds=30.0,
                reply_file_threshold_chars=100,
            )
        )
    )
    text = "Discovery result\n" + ("x" * 200)

    asyncio.run(_reply_text_chunks(update, text, container))

    message.reply_text.assert_not_awaited()
    message.reply_document.assert_awaited_once()
    kwargs = message.reply_document.await_args.kwargs
    assert kwargs["filename"].startswith("nerdush-result-")
    assert kwargs["filename"].endswith(".txt")


# Regression case: conversation id ignores thread id outside forum topics.
def test_conversation_id_ignores_thread_id_outside_forum_topics() -> None:
    message = SimpleNamespace(message_thread_id=1457, is_topic_message=False)
    update = _update(message)

    assert _conversation_id(update) == "telegram:123:0:456"


# Regression case: conversation id preserves real forum topic.
def test_conversation_id_preserves_real_forum_topic() -> None:
    message = SimpleNamespace(message_thread_id=1457, is_topic_message=True)
    update = _update(message)

    assert _conversation_id(update) == "telegram:123:1457:456"


# Regression case: telegram update claim deduplicates by chat and message id.
def test_telegram_update_claim_deduplicates_by_chat_and_message_id() -> None:
    redis = SimpleNamespace(set=AsyncMock(side_effect=[True, False]))
    container = SimpleNamespace(
        redis=SimpleNamespace(runtime=redis),
        settings=SimpleNamespace(telegram=SimpleNamespace(update_dedup_ttl_seconds=3600)),
    )
    message = SimpleNamespace(message_id=1819)
    update = _update(message)
    update.update_id = 123456

    assert asyncio.run(_claim_telegram_update(update, container)) is True
    assert asyncio.run(_claim_telegram_update(update, container)) is False

    key = "nerdush:telegram:update:v1:123:1819"
    assert redis.set.await_args_list[0].args == (key, "1")
    assert redis.set.await_args_list[0].kwargs == {"ex": 3600, "nx": True}
