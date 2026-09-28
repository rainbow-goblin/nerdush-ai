"""Legacy Redis cleanup must leave sessions and current indexes intact."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace


# Regression case: legacy cleanup dry run then deletes only legacy state.
def test_legacy_cleanup_dry_run_then_deletes_only_legacy_state(monkeypatch):
    script = Path(__file__).resolve().parents[1] / "scripts" / "cleanup_legacy_collection_redis.py"
    spec = importlib.util.spec_from_file_location("cleanup_legacy_collection_redis", script)
    assert spec is not None and spec.loader is not None
    cleanup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cleanup)

    class RedisStub:
        # Initialize RedisStub from the supplied settings and collaborators.
        def __init__(self, keys, indexes=()):
            self.keys = dict(keys)
            self.indexes = set(indexes)

        # Set up the test scenario for ping.
        async def ping(self):
            return True

        # Set up the test scenario for aclose.
        async def aclose(self):
            pass

        # Scan iter.
        async def scan_iter(self, *, match, count):
            assert count == 500
            prefix = match.removesuffix("*").encode()
            for key in list(self.keys):
                if key.startswith(prefix):
                    yield key

        # Set up the test scenario for pipeline.
        def pipeline(self, *, transaction):
            assert transaction is False
            keys = []
            parent = self

            class Pipeline:
                # Set up the test scenario for pttl.
                def pttl(self, key):
                    keys.append(key)

                # Execute the requested value.
                async def execute(self):
                    return [parent.keys[key] for key in keys]

            return Pipeline()

        # Handle the Telegram /execute command.
        async def execute_command(self, command, *args):
            if command == "FT._LIST":
                return [index.encode() for index in sorted(self.indexes)]
            assert command == "FT.DROPINDEX" and len(args) == 1
            self.indexes.remove(args[0])

        # Set up the test scenario for unlink.
        async def unlink(self, *keys):
            for key in keys:
                self.keys.pop(key)
            return len(keys)

    vector = RedisStub({
        b"nerdush:tool-experience:model:one": -1,
        b"nerdush:session:42": -1,
    }, {
        "idx:nerdush:tool-experience:model",
        "idx:nerdush:incidents",
    })
    runtime = RedisStub({
        b"nerdush:topology:v1:netconf-tools:v1:cache:old": 60,
        b"nerdush:topology:v1:netconf-tools:v2:cache:new": -1,
    })
    settings = SimpleNamespace(
        topology=SimpleNamespace(redis_prefix="nerdush:topology:v1"),
        redis=SimpleNamespace(url="redis://unused", vector_db=0, runtime_db=1),
    )
    monkeypatch.setattr(cleanup, "load_settings", lambda _path: settings)
    monkeypatch.setattr(cleanup.redis, "from_url", lambda _url, *, db, decode_responses: {0: vector, 1: runtime}[db])

    dry = asyncio.run(cleanup._cleanup("ignored"))
    assert dry["experience_keys_without_ttl"] == 1
    assert dry["netconf_v1_keys"] == 1
    assert len(vector.keys) == 2 and len(runtime.keys) == 2

    applied = asyncio.run(cleanup._cleanup("ignored", apply=True))
    assert applied["removed_experience_keys"] == 1
    assert applied["removed_netconf_v1_keys"] == 1
    assert set(vector.keys) == {b"nerdush:session:42"}
    assert set(runtime.keys) == {b"nerdush:topology:v1:netconf-tools:v2:cache:new"}
    assert vector.indexes == {"idx:nerdush:incidents"}
