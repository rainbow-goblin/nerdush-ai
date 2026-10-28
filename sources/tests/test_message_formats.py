"""Verify external policy reaches Telegram without changing evidence or paging scopes."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from nerdush.agent.presentation import (
    AnswerContent,
    AnswerDraft,
    Presentation,
    render_answer,
)
from nerdush.config import PresentationSettings, TelegramSettings, load_settings
from nerdush.message_formats import default_message_formats, load_message_formats
from nerdush.telegram.formatting import markdown_to_telegram_html
from nerdush.telegram.handlers import hello_command
from nerdush.telegram.paging import PendingReply


class Results:
    def __init__(self, rows):
        self.payload = {"rows": rows, "query_complete": True}

    def result(self, ref, *, scope):
        assert ref == "test" and scope == "turn"
        return self.payload


def rendered(rows, formats):
    """Exercise the real answer projection rather than constructing table markers by hand."""
    service = Results(rows)
    before = deepcopy(service.payload)
    text = render_answer(
        AnswerDraft(
            content=AnswerContent(), presentation=Presentation(result_refs=["test"])
        ),
        service,
        scope="turn",
        settings=PresentationSettings(message_formats=formats),
    )
    assert service.payload == before
    return text


def test_relative_catalog_is_shared_by_answer_and_transport(tmp_path, monkeypatch):
    root = Path(__file__).parents[1]
    config = yaml.safe_load((root / "config.yml").read_text())
    for directory in (
        p for p in root.iterdir() if p.is_dir() and p.name != "YAML"
    ):
        (tmp_path / directory.name).symlink_to(directory, target_is_directory=True)
    (tmp_path / "YAML/presentation").mkdir(parents=True)
    for item in (root / "YAML").iterdir():
        if item.name != "presentation":
            (tmp_path / "YAML" / item.name).symlink_to(item, target_is_directory=item.is_dir())
    for name in ("answers.yml", "progress.yml", "profiles.yml"):
        (tmp_path / "YAML/presentation" / name).symlink_to(root / "YAML/presentation" / name)
    policy = default_message_formats().model_dump()
    policy["monitoring"]["columns"] = ["host", "details", "age", "state"]
    policy["monitoring"]["icons"]["crit"] = "🔴!"
    policy["templates"]["monitoring.title"] = "> **{host}** / {age} / {state}"
    policy["templates"]["monitoring.service_details"] = "{service} — {output}"
    (tmp_path / "YAML/presentation" / "custom.yml").write_text(
        yaml.safe_dump(policy, allow_unicode=True)
    )
    config["telegram"]["formats_catalog_file"] = "YAML/presentation/custom.yml"
    (tmp_path / "config.yml").write_text(yaml.safe_dump(config, allow_unicode=True))
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    settings = load_settings(tmp_path / "config.yml")
    assert (
        settings.telegram.message_formats
        == settings.agent.e0.presentation.message_formats
    )
    text = rendered(
        [
            {
                "host": "node2",
                "service": "Disk",
                "state": 2,
                "age": "1h",
                "output": "full details",
            }
        ],
        settings.agent.e0.presentation.message_formats,
    )
    reply = PendingReply.parse(
        text,
        chunk_size=500,
        page_rows=10,
        width_chars=80,
        formats=settings.telegram.message_formats,
    )
    page = reply.pages(None)[0].text
    assert page == "> **node2** / 1h / 🔴!\nfull details"
    assert "<blockquote>" in markdown_to_telegram_html(page)


def test_custom_layout_and_long_details_preserve_exact_next_n():
    a = default_message_formats()
    b = default_message_formats()
    a.templates["monitoring.title"] = "> {state} {host} ({age})"
    rows = [
        {
            "host": f"host-{i}",
            "state": 2,
            "age": "3m",
            "output": "details " * 200 + f"tail-{i}",
        }
        for i in range(3)
    ]
    first = PendingReply.parse(
        rendered(rows, a), chunk_size=500, page_rows=1, width_chars=80, formats=a
    )
    second = PendingReply.parse(
        rendered(rows, b), chunk_size=500, page_rows=1, width_chars=80, formats=b
    )
    pages = first.pages(1)
    assert "tail-0" in "\n".join(page.text for page in pages)
    assert "host-1" not in "\n".join(page.text for page in pages)
    assert all(len(page.text) <= 500 for page in pages)
    assert pages[-1].end == 1 and pages[0].end == 0
    assert "> 🔴 host-0 (3m)" in pages[0].text
    assert "**host-0**" in second.pages(1)[0].text
    first.position = pages[-1].end
    assert (first.total, first.shown, first.remaining) == (3, 1, 2)


def test_state_semantics_and_raw_html_are_preserved():
    formats = default_message_formats()
    text = rendered(
        [
            {
                "name": "down-host",
                "kind": "hosts",
                "state": 1,
                "output": "<script>unsafe</script>",
            },
            {
                "host_name": "warn-service",
                "description": "Disk",
                "state": 1,
                "plugin_output": "warning",
            },
        ],
        formats,
    )
    reply = PendingReply.parse(
        text, chunk_size=500, page_rows=10, width_chars=80, formats=formats
    )
    html = "\n".join(markdown_to_telegram_html(p.text) for p in reply.pages(None))
    assert "🔴" in html and "🟡" in html
    assert "<script>" not in html and "&lt;script&gt;" in html


@pytest.mark.parametrize(
    "key,value",
    [
        ("monitoring.title", "> {host.__class__} {state} {age}"),
        ("monitoring.title", "> {host[0]} {state} {age}"),
        ("monitoring.title", "> {host} {state} {unknown}"),
    ],
)
def test_invalid_templates_fail_during_catalog_loading(tmp_path, key, value):
    policy = default_message_formats().model_dump()
    policy["templates"][key] = value
    path = tmp_path / "bad.yml"
    path.write_text(yaml.safe_dump(policy, allow_unicode=True))
    with pytest.raises(ValueError, match="template"):
        load_message_formats(path)


async def test_hello_uses_configured_template():
    formats = default_message_formats()
    formats.templates["commands.hello"] = (
        "Nerdush / {version} / {redis_status} / {commands}"
    )
    container = SimpleNamespace(
        settings=SimpleNamespace(telegram=TelegramSettings(message_formats=formats)),
        redis=SimpleNamespace(runtime=SimpleNamespace(ping=AsyncMock())),
    )
    message = SimpleNamespace(reply_text=AsyncMock())
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"container": container})
    )
    await hello_command(SimpleNamespace(effective_message=message), context)
    assert message.reply_text.await_args.args[0].startswith("Nerdush / ")

