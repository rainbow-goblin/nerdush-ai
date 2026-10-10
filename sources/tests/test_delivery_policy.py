"""Operator delivery configuration is shared with answer finalization and Telegram."""

from pathlib import Path

import yaml
import pytest

from nerdush.config import load_settings
from nerdush.presentation.intent import authorize_delivery
from nerdush.presentation.delivery import DeliveryPolicy
from nerdush.message_formats import default_message_formats
from nerdush.telegram.handlers import _continue_reply, _deliver_reply
from test_telegram_paging import environment, table


def test_main_config_controls_delivery_without_presentation_catalog_changes(tmp_path, monkeypatch):
    sources = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    settings = load_settings(sources / "config.yml")
    assert settings.telegram.delivery.default_table_delivery == "page"
    assert settings.agent.e0.presentation.delivery_policy is settings.telegram.delivery
    formats = settings.telegram.message_formats
    assert authorize_delivery("Show the inventory", formats, settings.telegram.delivery) == "page"
    assert authorize_delivery("Show the entire table", formats, settings.telegram.delivery) == "all"

    data = yaml.safe_load((sources / "config.yml").read_text())
    data["telegram"]["delivery"].update(default_table_delivery="all", auto_continue_all=False,
                                        max_messages_per_batch=2, large_result_rows=12)
    (tmp_path / "YAML").symlink_to(sources / "YAML", target_is_directory=True)
    path = tmp_path / "config.yml"
    path.write_text(yaml.safe_dump(data))
    changed = load_settings(path)
    policy = changed.telegram.delivery
    assert changed.agent.e0.presentation.delivery_policy is policy
    assert authorize_delivery("Show the inventory", changed.telegram.message_formats, policy) == "all"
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
def test_complete_entity_scope_does_not_authorize_full_delivery(selection, full_output):
    formats, policy = default_message_formats(), DeliveryPolicy()
    assert authorize_delivery(selection, formats, policy) == "page"
    assert authorize_delivery(full_output, formats, policy) == "all"
