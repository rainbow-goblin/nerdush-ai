"""Operator delivery configuration is shared with answer finalization and Telegram."""

from pathlib import Path

import yaml
import pytest

from nerdush.config import load_settings
from nerdush.telegram.handlers import _continue_reply, _deliver_reply
from test_telegram_paging import environment, table
from test_agent_service import runtime as runtime  # noqa: PLC0414


def test_main_config_controls_delivery_without_presentation_catalog_changes(tmp_path, monkeypatch):
    sources = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    settings = load_settings(sources / "config.yml")
    assert settings.telegram.delivery.default_table_delivery == "page"
    assert settings.agent.e0.presentation.delivery_policy is settings.telegram.delivery
    formats = settings.telegram.message_formats
    standard = settings.agent.interface_standard
    assert standard.normalize_answer({}).presentation.delivery == "page"
    assert standard.normalize_answer({"presentation": {"delivery": "all"}}).presentation.delivery == "all"

    data = yaml.safe_load((sources / "config.yml").read_text())
    data["telegram"]["delivery"].update(default_table_delivery="all", auto_continue_all=False,
                                        max_messages_per_batch=2, large_result_rows=12)
    (tmp_path / "YAML").symlink_to(sources / "YAML", target_is_directory=True)
    path = tmp_path / "config.yml"
    path.write_text(yaml.safe_dump(data))
    changed = load_settings(path)
    policy = changed.telegram.delivery
    assert changed.agent.e0.presentation.delivery_policy is policy
    changed_standard = changed.agent.interface_standard
    assert changed_standard.normalize_answer({}).presentation.delivery == "all"
    assert changed_standard.normalize_answer({"presentation": {"delivery": "page"}}).presentation.delivery == "page"
    assert (policy.auto_continue_all, policy.max_messages_per_batch, policy.large_result_rows) == (False, 2, 12)
    assert changed.telegram.message_formats == formats


async def test_page_limit_includes_rows_in_every_retained_table():
    message, update, context, container, runtime = environment()
    assert not await _deliver_reply(update, context=context, container=container,
                                    text=table(78) + "\n\n" + table(60))
    pending = runtime.pending_reply("telegram:123:0:456")
    assert (pending.total, pending.shown, pending.remaining) == (138, 10, 128)
    for _ in range(6):
        assert await _continue_reply(update, context, "ещё 10")
    assert pending.shown == 70
    assert await _continue_reply(update, context, "ещё 10")
    assert (pending.shown, pending.remaining) == (80, 58)
    assert not pending.complete
    assert message.reply_text.await_args.kwargs["reply_markup"]
    container.agent.respond.assert_not_awaited()


@pytest.mark.parametrize("selection,full_output", [
    ("List all hosts in a table", "Show all rows"),
    ("Покажи всех хостов в таблице", "Выведи всю таблицу"),
    ("Muestra todos los servidores en una tabla", "Muestra todas las filas"),
    ("Mostre todos os servidores em uma tabela", "Mostre todas as linhas"),
    ("הצג את כל המארחים בטבלה", "הצג את כל השורות"),
])
async def test_delivery_follows_model_declaration_across_languages(runtime, selection, full_output):
    agent, model, _, _ = runtime
    model.query = True
    for index, (question, delivery) in enumerate(((selection, "page"), (full_output, "all"))):
        model.answer_presentation = {"delivery": delivery}
        answer = await agent.respond(f"delivery:{index}", question, request_id=f"delivery:{index}")
        assert answer.delivery == delivery
        assert sum(table.rows for table in answer.tables) == 3
