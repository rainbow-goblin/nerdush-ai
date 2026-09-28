"""Focused source-policy checks for request-local collector admission."""

import asyncio
import json

from pydantic import ValidationError

from nerdush.agent.tool_execution import execute_tool
from nerdush.agent.tools import INTERNAL_RUNTIME_TOOL_NAMES
from nerdush.config import CollectorSourcesSettings, ToolLoggingSettings
from nerdush.tool_runtime import (
    collector_source,
    collector_source_enabled,
    tool_request_scope,
)
from nerdush.topology.repository import TopologyRepository


def test_every_runtime_collector_has_a_source_class() -> None:
    assert all(collector_source(name) for name in INTERNAL_RUNTIME_TOOL_NAMES)


def test_source_settings_reject_unknown_classes() -> None:
    try:
        CollectorSourcesSettings.model_validate({"invented_source": False})
    except ValidationError:
        pass
    else:
        raise AssertionError("unknown collector source was accepted")


def test_cache_only_blocks_collectors_before_operations_run() -> None:
    called = []

    def collect():
        called.append(True)
        return {"hosts": ["node1"]}

    async def run():
        with tool_request_scope(
            "cache-only",
            enabled_collector_sources=frozenset({"cache"}),
        ):
            assert collector_source("resolve_host_identity") == "cache"
            result = await execute_tool(
                "get_network_inventory", {}, collect,
                ToolLoggingSettings(enabled=False), "compact",
            )
            assert json.loads(result)["error"] == "collector_source_disabled"
            assert not collector_source_enabled("redis")

    asyncio.run(run())
    assert not called


def test_redis_only_allows_redis_and_blocks_ssh() -> None:
    called = []

    async def run():
        with tool_request_scope(
            "redis-only",
            enabled_collector_sources=frozenset({"redis"}),
        ):
            assert collector_source("resolve_host_identity") == "redis"
            redis_result = await execute_tool(
                "get_network_inventory", {}, lambda: called.append("redis") or {"ok": True},
                ToolLoggingSettings(enabled=False), "compact",
            )
            ssh_result = await execute_tool(
                "get_linux_system", {}, lambda: called.append("ssh") or {"ok": True},
                ToolLoggingSettings(enabled=False), "compact",
            )
            assert json.loads(redis_result)["ok"] is True
            assert json.loads(ssh_result)["error"] == "collector_source_disabled"

    asyncio.run(run())
    assert called == ["redis"]


def test_cache_only_still_reads_redis_generation_for_resident_refresh() -> None:
    class Redis:
        calls = 0

        async def get(self, key):
            self.calls += 1
            return "generation-2"

    repository = TopologyRepository.__new__(TopologyRepository)
    repository.redis = Redis()
    repository.prefix = "topology"

    async def run():
        with tool_request_scope(
            "cache-only",
            enabled_collector_sources=frozenset({"cache"}),
        ):
            assert await repository.current_generation() == "generation-2"

    asyncio.run(run())
    assert repository.redis.calls == 1
