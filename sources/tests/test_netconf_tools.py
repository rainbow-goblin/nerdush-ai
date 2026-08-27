import asyncio
import json
import threading
import time
import xml.etree.ElementTree as ET
from unittest.mock import patch

import pytest

from nerdush.config import TopologySettings
from nerdush.discovery.netconf_openssh import NetconfTarget
from nerdush.discovery.netconf_tools import (
    JuniperNetconfService,
    build_diagnostic_request,
)


class FakeRedis:
    def __init__(self):
        self.values = {}

    def _get(self, key):
        item = self.values.get(key)
        if item is None:
            return None
        value, expires = item
        if expires is not None and expires <= time.monotonic():
            self.values.pop(key, None)
            return None
        return value

    async def get(self, key):
        return self._get(key)

    async def set(self, key, value, *, nx=False, ex=None, px=None):
        if nx and self._get(key) is not None:
            return False
        ttl = float(ex) if ex is not None else (float(px) / 1000 if px else None)
        expires = time.monotonic() + ttl if ttl is not None else None
        self.values[key] = (value, expires)
        return True

    async def pttl(self, key):
        item = self.values.get(key)
        if item is None or self._get(key) is None:
            return -2
        expires = item[1]
        if expires is None:
            return -1
        return max(0, int((expires - time.monotonic()) * 1000))

    async def eval(self, _script, _count, key, token):
        if self._get(key) == token:
            self.values.pop(key, None)
            return 1
        return 0


def test_diagnostic_requests_are_read_only_and_bounded():
    route = build_diagnostic_request("route", selector="192.0.2.1/32", table="inet.0")
    assert "<get-route-information>" in route.body
    assert "192.0.2.1/32" in route.body
    config = build_diagnostic_request("config", selector="interfaces")
    assert 'database="committed"' in config.body
    assert "<interfaces/>" in config.body
    assert (
        build_diagnostic_request("environment").body == "<get-environment-information/>"
    )
    assert (
        build_diagnostic_request("routing_engine").body
        == "<get-route-engine-information/>"
    )
    assert (
        build_diagnostic_request("ospf_neighbors").body
        == "<get-ospf-neighbor-information/>"
    )
    with pytest.raises(ValueError):
        build_diagnostic_request("config", selector="security")
    with pytest.raises(ValueError):
        build_diagnostic_request("route")
    with pytest.raises(ValueError):
        build_diagnostic_request("commit")


def test_redis_cache_and_cooldown_prevent_repeated_device_queries():
    async def run():
        settings = TopologySettings(
            runtime_inventory_path="/tmp/ansible-hosts",
            juniper_netconf_tool_min_interval_seconds=10,
        )
        redis = FakeRedis()
        service = JuniperNetconfService(redis, settings)
        target = NetconfTarget(
            "qfx01", "192.0.2.10", "nerdush-netconf", 830, "/keys/id_rsa"
        )
        reply = ET.fromstring(
            '<rpc-reply message-id="nerdush-tool-system">'
            "<system-information><host-name>qfx01</host-name>"
            "</system-information></rpc-reply>"
        )
        with (
            patch(
                "nerdush.discovery.netconf_tools.target_from_inventory",
                return_value=target,
            ),
            patch(
                "nerdush.discovery.netconf_tools.execute_netconf_requests",
                return_value={"nerdush-tool-system": reply},
            ) as execute,
        ):
            first = await service.query("qfx01", "system")
            second = await service.query("qfx01", "system")
            forced = await service.query("qfx01", "system", force_refresh=True)
        assert first["cache_hit"] is False
        assert second["cache_hit"] is True
        assert forced["error"] == "netconf_rate_limited"
        assert execute.call_count == 1
        assert json.dumps(second["data"])

    asyncio.run(run())


def test_singleflight_coalesces_concurrent_identical_queries():
    async def run():
        settings = TopologySettings(
            runtime_inventory_path="/tmp/ansible-hosts",
            juniper_netconf_tool_singleflight_wait_seconds=2,
        )
        service = JuniperNetconfService(FakeRedis(), settings)
        target = NetconfTarget(
            "qfx01", "192.0.2.10", "nerdush-netconf", 830, "/keys/id_rsa"
        )
        reply = ET.fromstring(
            '<rpc-reply message-id="nerdush-tool-system">'
            "<system-information><host-name>qfx01</host-name>"
            "</system-information></rpc-reply>"
        )
        started = threading.Event()
        release = threading.Event()

        def execute(*_args, **_kwargs):
            started.set()
            assert release.wait(1)
            return {"nerdush-tool-system": reply}

        with (
            patch(
                "nerdush.discovery.netconf_tools.target_from_inventory",
                return_value=target,
            ),
            patch(
                "nerdush.discovery.netconf_tools.execute_netconf_requests",
                side_effect=execute,
            ) as execute_mock,
        ):
            first_task = asyncio.create_task(service.query("qfx01", "system"))
            assert await asyncio.to_thread(started.wait, 1)
            second_task = asyncio.create_task(service.query("qfx01", "system"))
            await asyncio.sleep(0.05)
            release.set()
            first, second = await asyncio.gather(first_task, second_task)

        assert first["cache_hit"] is False
        assert second["cache_hit"] is True
        assert execute_mock.call_count == 1

    asyncio.run(run())
