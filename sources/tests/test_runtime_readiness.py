import asyncio
import json
import os
import stat
import subprocess
from datetime import UTC, datetime
from unittest.mock import PropertyMock

import pytest
from telegram.ext import Application, Updater
from telegram.request import HTTPXRequest

import bot
from nerdush.telegram import app as telegram_app


def test_checkout_revision_uses_the_runtime_checkout(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    subprocess.run(
        [
            "git", "-C", str(tmp_path), "-c", "user.name=Fixture", "-c",
            "user.email=fixture@example.com", "commit", "--allow-empty", "--quiet",
            "-m", "baseline",
        ],
        check=True,
    )
    revision = subprocess.check_output(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True
    ).strip()

    monkeypatch.setattr(bot, "__file__", str(tmp_path / "sources/bot.py"))
    assert bot._checkout_revision() == revision

    # An exported runtime below some other checkout must not report its SHA.
    monkeypatch.setattr(bot, "__file__", str(tmp_path / "export/sources/bot.py"))
    assert bot._checkout_revision() is None


@pytest.mark.parametrize("polling, failed", [(True, False), (False, False), (True, True)])
def test_runtime_readiness_requires_successful_start_and_polling(
    tmp_path, monkeypatch, polling, failed
):
    marker = tmp_path / "runtime.json"
    marker.write_text("previous process")
    proc_stat = tmp_path / "stat"
    proc_stat.write_bytes(b"4321 (process with ) in name) S " + b"0 " * 18 + b"42 0\n")
    monkeypatch.setattr(telegram_app, "_RUNTIME_READINESS_PATH", marker)
    monkeypatch.setattr(telegram_app, "_PROCESS_STAT_PATH", proc_stat)
    revision = "a" * 40
    application = (
        Application.builder()
        .token("12345:fixture")
        .request(HTTPXRequest(httpx_kwargs={"trust_env": False}))
        .get_updates_request(HTTPXRequest(httpx_kwargs={"trust_env": False}))
        .application_class(
            telegram_app._DeploymentReadinessApplication, {"runtime_revision": revision}
        )
        .build()
    )
    monkeypatch.setattr(Updater, "running", PropertyMock(return_value=polling))

    async def start(self):
        assert marker.read_text() == "previous process"
        if failed:
            raise RuntimeError("startup failed")

    monkeypatch.setattr(Application, "start", start)
    if failed:
        with pytest.raises(RuntimeError, match="startup failed"):
            asyncio.run(application.start())
    else:
        asyncio.run(application.start())

    if polling and not failed:
        record = json.loads(marker.read_text())
        assert record == {
            "revision": revision, "pid": os.getpid(), "process_start_ticks": 42,
            "ready_at": record["ready_at"],
        }
        assert datetime.fromisoformat(record["ready_at"]).tzinfo == UTC
        assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    else:
        assert marker.read_text() == "previous process"


def test_runtime_file_replace_failure_preserves_previous_state(tmp_path, monkeypatch):
    marker = tmp_path / "runtime.json"
    marker.mkdir()
    proc_stat = tmp_path / "stat"
    proc_stat.write_bytes(b"4321 (process) S " + b"0 " * 18 + b"42 0\n")
    monkeypatch.setattr(telegram_app, "_RUNTIME_READINESS_PATH", marker)
    monkeypatch.setattr(telegram_app, "_PROCESS_STAT_PATH", proc_stat)

    telegram_app._publish_runtime_readiness("a" * 40)

    assert marker.is_dir()
    assert list(tmp_path.glob(".runtime.json.*")) == []
