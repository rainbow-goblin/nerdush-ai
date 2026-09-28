"""Focused checks for exporting snapshots from the current bot process."""

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

from nerdush.telegram.handlers import resident_dump_command
from nerdush.topology.repository import (
    TopologyRepository,
    _GraphSnapshot,
    _HostCardSnapshot,
    _HostIdentitySnapshot,
)
from nerdush.topology.resident_dump import write_resident_dump


def _snapshots():
    """Build small snapshots with one benign value and two secret fields."""

    node = {"id": "host:node1", "name": "node1", "attributes": {"token": "hidden-token"}}
    return {
        "graph": _GraphSnapshot(
            "gen1", {"nodes": [node], "edges": []}, {"host:node1": node},
            {"host:node1": {"names": {"node1"}}},
        ),
        "identity": _HostIdentitySnapshot(
            "gen1", {"node1": ("host:node1",)}, {"node1": "name"},
            {"host:node1": "node1"}, 1,
        ),
        "host_cards": _HostCardSnapshot(
            "gen1", "rev1",
            {"node1": {"facts": {"memtotal_mb": {"value": 8192}}}},
            {"host:node1": {"facts": {
                "ansible_memtotal_mb": 8192,
                "ansible_env": {"SECRET": "hidden-env"},
                "ansible_password": "hidden-password",
            }}},
            {"node1": {"services": [{"state": 0}]}},
            [{"id": "host:node1"}],
            {"node1": {"name": "node1"}},
            frozenset({"host:node1"}),
        ),
    }


def test_archive_contains_every_snapshot_and_masks_credentials():
    """Retain the full structure and ordinary facts while masking known secrets."""

    output = io.BytesIO()
    manifest = write_resident_dump(_snapshots(), output)

    with ZipFile(output) as archive:
        assert set(archive.namelist()) == {
            "manifest.json", "graph.json", "identity.json", "host_cards.json",
        }
        graph = json.loads(archive.read("graph.json"))
        identity = json.loads(archive.read("identity.json"))
        cards = json.loads(archive.read("host_cards.json"))
        assert graph["nodes_by_id"]["host:node1"]["name"] == "node1"
        assert graph["identities"]["host:node1"]["names"] == ["node1"]
        assert identity["references"]["node1"] == ["host:node1"]
        assert cards["documents"]["host:node1"]["facts"]["ansible_memtotal_mb"] == 8192
        assert cards["node_ids"] == ["host:node1"]
        assert b"hidden-" not in b"".join(archive.read(name) for name in archive.namelist())
        assert json.loads(archive.read("manifest.json")) == manifest
    assert manifest["source"] == "process_memory"
    assert manifest["snapshots"]["host_cards"]["revision"] == "rev1"


def test_capture_returns_current_memory_without_redis_reads():
    """A dump observes references already in memory, including absent lazy indexes."""

    repository = TopologyRepository.__new__(TopologyRepository)
    repository.redis = Mock()
    repository._graph_snapshot = _snapshots()["graph"]
    repository._host_identity_snapshot = None
    repository._host_card_snapshot = _snapshots()["host_cards"]

    snapshots = repository.capture_resident_snapshots()

    assert snapshots["graph"] is repository._graph_snapshot
    assert snapshots["identity"] is None
    assert snapshots["host_cards"] is repository._host_card_snapshot
    repository.redis.assert_not_called()


def test_private_authorized_command_sends_zip():
    """The Telegram command sends a readable archive to the permitted user."""

    payload = {}

    def capture_document(**kwargs):
        # Telegram inspects the file object name even when filename is supplied.
        assert Path(kwargs["document"].name).is_file()
        payload.update(kwargs)
        payload["archive"] = kwargs["document"].read()

    message = SimpleNamespace(
        reply_text=AsyncMock(), reply_document=AsyncMock(side_effect=capture_document),
    )
    container = SimpleNamespace(
        settings=SimpleNamespace(telegram=SimpleNamespace(allowed_user_ids={456})),
        topology_repository=SimpleNamespace(
            capture_resident_snapshots=Mock(return_value=_snapshots())
        ),
    )
    update = SimpleNamespace(
        effective_message=message,
        effective_chat=SimpleNamespace(type="private"),
        effective_user=SimpleNamespace(id=456),
    )
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"container": container}))

    asyncio.run(resident_dump_command(update, context))

    assert payload["filename"].endswith(".zip")
    with ZipFile(io.BytesIO(payload["archive"])) as archive:
        assert "host_cards.json" in archive.namelist()
    message.reply_text.assert_not_awaited()
    container.topology_repository.capture_resident_snapshots.assert_called_once_with()


def test_group_command_does_not_expose_archive():
    """Even a permitted user cannot export inventory into a group chat."""

    message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
    container = SimpleNamespace(
        settings=SimpleNamespace(telegram=SimpleNamespace(allowed_user_ids={456})),
        topology_repository=SimpleNamespace(capture_resident_snapshots=Mock()),
    )
    update = SimpleNamespace(
        effective_message=message,
        effective_chat=SimpleNamespace(type="supergroup"),
        effective_user=SimpleNamespace(id=456),
    )
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"container": container}))

    asyncio.run(resident_dump_command(update, context))

    message.reply_document.assert_not_awaited()
    container.topology_repository.capture_resident_snapshots.assert_not_called()
    assert "личном чате" in message.reply_text.await_args.args[0]
