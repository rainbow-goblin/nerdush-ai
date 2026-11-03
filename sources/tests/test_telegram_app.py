"""build_telegram_application wires the container into python-telegram-bot's
Application: token, handlers, and the scheduled jobs that read settings to
decide whether to register themselves. None of it was previously exercised —
a handler silently missing, or a job registered under the wrong condition,
would only be noticed by using the bot.

Application.builder().build() does not touch the network (that happens on
.initialize()/.run_polling(), which post_init defers to), so this is safe to
build with a placeholder token.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from bot import POLLING_ALLOWED_UPDATES
from nerdush.bootstrap import build_container
from nerdush.config import load_settings
from nerdush.telegram.app import build_telegram_application
from telegram.ext import Application

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.yml"


# Set up the test scenario for application.
@pytest.fixture(scope="module")
def application() -> Application:
    token_env = "NERDUSH_TELEGRAM_BOT_TOKEN"
    previous_token = os.environ.get(token_env)
    proxies = {name: os.environ.pop(name) for name in ("ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "all_proxy", "https_proxy", "http_proxy") if name in os.environ}
    os.environ[token_env] = "123456:test-token"
    try:
        settings = load_settings(str(CONFIG_PATH))
        container = build_container(settings)
        yield build_telegram_application(container)
    finally:
        os.environ.update(proxies)
        if previous_token is None:
            os.environ.pop(token_env, None)
        else:
            os.environ[token_env] = previous_token


# Regression case: build telegram application returns a real application.
def test_build_telegram_application_returns_a_real_application(
    application: Application,
) -> None:
    assert isinstance(application, Application)


# Regression case: bot data carries the container and a fresh runtime.
def test_bot_data_carries_the_container_and_a_fresh_runtime(
    application: Application,
) -> None:
    assert application.bot_data["container"] is not None
    assert application.bot_data["telegram_runtime"] is not None


# Regression case: core commands are registered.
def test_core_commands_are_registered(application: Application) -> None:
    from telegram.ext import CommandHandler

    registered_commands: set[str] = set()
    for handlers in application.handlers.values():
        for handler in handlers:
            if isinstance(handler, CommandHandler):
                registered_commands.update(handler.commands)

    assert registered_commands == {
        "hello",
        "persona",
        "organization",
        "live_crit",
        "live_discovery",
        "chat_status",
        "chat_new",
        "chat_end",
        "profiling",
        "graph2_dump",
    }


# Regression case: application uses the configured bot token.
def test_application_uses_the_configured_bot_token(application: Application) -> None:
    assert application.bot.token == "123456:test-token"


def test_polling_explicitly_requests_callback_queries() -> None:
    """Do not inherit an older Telegram getUpdates filter that omitted buttons."""
    from telegram import Update

    assert Update.CALLBACK_QUERY in POLLING_ALLOWED_UPDATES

