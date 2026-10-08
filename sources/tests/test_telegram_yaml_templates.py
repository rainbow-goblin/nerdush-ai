"""Operator changes reach real Telegram surfaces without rewriting Python."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from telegram.error import BadRequest

from nerdush.agent.progress import ProgressEvent
from nerdush.config import TelegramActivitySettings, TelegramSettings
from nerdush.message_formats import default_message_formats, load_message_formats
from nerdush.telegram.activity import TelegramActivity
from nerdush.telegram.formatting import markdown_to_telegram_html
from nerdush.telegram.handlers import (
    _format_nmap_networks,
    _send_reply_page,
    hello_command,
    start_command,
)
from nerdush.telegram.paging import PendingReply
from nerdush.telegram.persona import _menu
from nerdush.telegram.progress import ProgressTimeline


def test_custom_html_wrappers_escape_evidence_and_remain_local(tmp_path):
    policy = default_message_formats().model_dump()
    policy["templates"].update(
        {
            "html.heading": "<u>{text}</u>",
            "html.bold": "<strong>{text}</strong>",
            "html.blockquote": "<blockquote expandable>{text}</blockquote>",
            "html.code_block": "<pre>{text}</pre>",
            "html.bullet_item": "{indent}→ {text}",
            "html.task_checked": "done: {text}",
        }
    )
    path = tmp_path / "telegram.yml"
    path.write_text(yaml.safe_dump(policy, allow_unicode=True))
    formats = load_message_formats(path)
    rendered = markdown_to_telegram_html(
        "# Heading\n> **Evidence** <script>\n- [x] task\n```text\n<a> & data\n```",
        formats,
    )
    assert rendered == (
        "<u>Heading</u>\n<blockquote expandable><strong>Evidence</strong> &lt;script&gt;"
        "</blockquote>\n→ done: task\n<pre>&lt;a&gt; &amp; data</pre>"
    )
    assert markdown_to_telegram_html("**Evidence**") == "<b>Evidence</b>"


async def test_command_markdown_uses_configured_html_adapter():
    formats = default_message_formats()
    formats.templates["commands.hello"] = "**{version}** / {redis_status} / {commands}"
    formats.templates["html.bold"] = "<u>{text}</u>"
    formats.templates["commands.start.nerdush_ai_is_ready_send"] = "> **Ready**"
    container = SimpleNamespace(
        settings=SimpleNamespace(telegram=TelegramSettings(message_formats=formats)),
        redis=SimpleNamespace(runtime=SimpleNamespace(ping=AsyncMock())),
    )
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"container": container})
    )
    update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=AsyncMock()))
    await hello_command(update, context)
    assert update.effective_message.reply_text.await_args.args[0].startswith("<u>")
    await start_command(update, context)
    assert (
        update.effective_message.reply_text.await_args.args[0]
        == "<blockquote><u>Ready</u></blockquote>"
    )


def test_grid_border_and_cell_separation_are_catalogue_policy():
    formats = default_message_formats()
    formats.table_rendering.layout = "grid"
    formats.separators["grid_border"] = "="
    formats.separators["grid_cells"] = " | "
    formats.templates["paging.grid"] = "{caption}\n```text\n{header}\n{rows}\n```"
    reply = PendingReply.parse(
        "| Host | RAM |\n| --- | --- |\n| alpha | 64 |\n| beta | 128 |",
        chunk_size=500,
        page_rows=1,
        width_chars=80,
        formats=formats,
    )
    first = reply.pages(1)
    text = first[0].text
    assert "Host" in text and " | " in text and "====" in text
    assert "alpha" in text and "beta" not in text
    assert first[-1].end == 1 and reply.total == 2


def test_persona_layout_selection_marker_and_labels_come_from_catalogue():
    formats = default_message_formats()
    formats.templates["persona.menu"] = (
        "{title}: {role_label}={role}; {style_label}={style}"
    )
    formats.templates["persona.selected"] = "selected: {label}"
    formats.labels["persona.auto"]["en"] = "Automatic"
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1, language_code="en"),
        effective_chat=SimpleNamespace(id=2),
        effective_message=SimpleNamespace(is_topic_message=False),
    )
    text, keyboard = _menu(
        update, SimpleNamespace(roles={}, styles={}), {}, "role", formats=formats
    )
    assert "Role=Automatic; Style=Automatic" in text
    assert keyboard.inline_keyboard[0][0].text == "selected: Automatic"


def test_discovery_display_changes_do_not_change_source_field_lookup():
    formats = default_message_formats()
    formats.templates["commands.format_nmap_networks.refreshed"] = (
        "Changed display label"
    )
    formats.templates["commands.format_nmap_networks.refreshed_2"] = "UPDATED"
    rows = _format_nmap_networks(
        [
            {
                "network_id": "net",
                "hosts": [
                    {
                        "ip": "192.0.2.1",
                        "scan_stages": {
                            "fast": {
                                "available": True,
                                "refreshed": True,
                                "ttl_remaining_seconds": 30,
                            }
                        },
                    }
                ],
            }
        ],
        formats=formats,
    )
    assert "fast: UPDATED, TTL 30 s" in "\n".join(rows)


def progress_settings():
    catalog = yaml.safe_load(
        (Path(__file__).parents[1] / "YAML/presentation/progress.yml").read_text()
    )
    catalog["templates"]["row"] = "**{label}** [{status}/{icon}] {details}"
    catalog["templates"]["counter"] = "{current} of {total}"
    catalog["details_separator"] = " / "
    return TelegramActivitySettings(progress_catalog=catalog)


def test_progress_layout_counter_and_duration_are_yaml_templates():
    timeline = ProgressTimeline(progress_settings())
    timeline.publish(
        ProgressEvent.create(
            request_id="test",
            phase="topology_query",
            status="completed",
            current=2,
            total=5,
            elapsed_seconds=1.25,
        )
    )
    text = timeline.render()
    assert text.startswith("**Reading resident topology**")
    assert "2 of 5 / 1.2 s" in text


async def test_progress_html_wrapper_reaches_native_draft():
    settings = progress_settings()
    chat = SimpleNamespace(type="private", send_message_draft=AsyncMock())
    message = SimpleNamespace(
        message_thread_id=None, from_user=SimpleNamespace(language_code="en")
    )
    activity = TelegramActivity(message, chat, settings)
    await activity.start()
    try:
        call = chat.send_message_draft.await_args.kwargs
        assert "<b>Waiting for execution</b>" in call["text"]
        assert call["parse_mode"] == "HTML"
    finally:
        await activity.stop(flush_final=False)


async def test_invalid_telegram_html_falls_back_to_plain_text():
    formats = default_message_formats()
    formats.templates["html.bold"] = "<unsupported>{text}</unsupported>"
    message = SimpleNamespace(
        reply_text=AsyncMock(
            side_effect=[BadRequest("unsupported tag"), SimpleNamespace(message_id=1)]
        )
    )
    await _send_reply_page(
        SimpleNamespace(effective_message=message), "**Evidence** <script>", 30, formats
    )
    first, fallback = message.reply_text.await_args_list
    assert first.args[0] == "<unsupported>Evidence</unsupported> &lt;script&gt;"
    assert fallback.args[0] == "Evidence <script>"
    assert "parse_mode" not in fallback.kwargs


@pytest.mark.parametrize("template", ["{text.__class__}", "{text[0]}", "{text!r}"])
def test_unsafe_html_placeholders_fail_at_catalogue_load(tmp_path, template):
    policy = default_message_formats().model_dump()
    policy["templates"]["html.bold"] = template
    path = tmp_path / "invalid.yml"
    path.write_text(yaml.safe_dump(policy))
    with pytest.raises(ValueError, match="template"):
        load_message_formats(path)

