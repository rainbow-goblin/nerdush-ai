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
    # Initialize FakeRedis from the supplied settings and collaborators.
    def __init__(self):
        self.values = {}

    # Retrieve the requested value.
    def _get(self, key):
        item = self.values.get(key)
        if item is None:
            return None
        value, expires = item
        if expires is not None and expires <= time.monotonic():
            self.values.pop(key, None)
            return None
        return value

    # Retrieve the requested value.
    async def get(self, key):
        return self._get(key)

    # Set the requested value.
    async def set(self, key, value, *, nx=False, ex=None, px=None):
        if nx and self._get(key) is not None:
            return False
        ttl = float(ex) if ex is not None else (float(px) / 1000 if px else None)
        expires = time.monotonic() + ttl if ttl is not None else None
        self.values[key] = (value, expires)
        return True

    # Set up the test scenario for pttl.
    async def pttl(self, key):
        item = self.values.get(key)
        if item is None or self._get(key) is None:
            return -2
        expires = item[1]
        if expires is None:
            return -1
        return max(0, int((expires - time.monotonic()) * 1000))

    # Set up the test scenario for eval.
    async def eval(self, _script, _count, key, token):
        if self._get(key) == token:
            self.values.pop(key, None)
            return 1
        return 0


# Regression case: diagnostic requests are read only and bounded.
def test_diagnostic_requests_are_read_only_and_bounded():
    route = build_diagnostic_request("route", selector="192.0.2.1/32", table="inet.0")
    assert route.body == (
        "<get-route-information><destination>192.0.2.1/32</destination>"
        "</get-route-information>"
    )
    non_default_route = build_diagnostic_request(
        "route", selector="2001:db8::1/128", table="inet6.0"
    )
    assert "<table>inet6.0</table>" in non_default_route.body
    assert "<detail/>" not in non_default_route.body
    assert (
        build_diagnostic_request("storage").body
        == "<get-system-storage/>"
    )
    assert build_diagnostic_request(
        "interface_optics", selector="xe-0/0/1"
    ).body == (
        "<get-interface-optics-diagnostics-information>"
        "<interface-name>xe-0/0/1</interface-name>"
        "</get-interface-optics-diagnostics-information>"
    )
    assert "<brief/>" not in build_diagnostic_request(
        "mac_table", selector="00:11:22:33:44:55"
    ).body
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


# Regression case: extended junos operations and guarded rpc.
def test_extended_junos_operations_and_guarded_rpc() -> None:
    assert build_diagnostic_request("fpc").body == "<get-fpc-information/>"
    assert build_diagnostic_request("uptime").body == "<get-system-uptime-information/>"
    assert build_diagnostic_request("operational_rpc", selector="get-chassis-pic-information").body == (
        "<get-chassis-pic-information/>"
    )
    for selector in (
        "commit", "get-route-information", "get-configuration-information",
        "get-system-file-information", "get-system-uptime-information/><commit/>",
    ):
        with pytest.raises(ValueError):
            build_diagnostic_request("operational_rpc", selector=selector)


# Regression case: large netconf response preserves every component and long text.
def test_large_netconf_response_preserves_every_component_and_long_text() -> None:
    from nerdush.discovery.netconf_openssh import xml_reply_data

    reply = ET.Element('rpc-reply')
    payload = ET.SubElement(reply, 'interface-information')
    for index in range(2050):
        ET.SubElement(payload, 'physical-interface').text = str(index)
    ET.SubElement(payload, 'description').text = 'x' * 5000
    data = xml_reply_data(reply)
    assert len(data['interface-information']['physical-interface']) == 2050
    assert data['interface-information']['physical-interface'][-1] == '2049'
    assert len(data['interface-information']['description']) == 5000


# Regression case: redis cache and cooldown prevent repeated device queries.
def test_redis_cache_and_cooldown_prevent_repeated_device_queries():
    # Run the requested value.
    async def run():
        settings = TopologySettings(
            runtime_inventory_path="/opt/nerdush/ansible-hosts",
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


# Regression case: rpc error is returned as structured uncached evidence.
def test_rpc_error_is_returned_as_structured_uncached_evidence():
    # Run the requested value.
    async def run():
        settings = TopologySettings(
            runtime_inventory_path="/opt/nerdush/ansible-hosts",
            juniper_netconf_tool_min_interval_seconds=0.5,
        )
        redis = FakeRedis()
        service = JuniperNetconfService(redis, settings)
        target = NetconfTarget(
            "qfx01", "192.0.2.10", "nerdush-netconf", 830, "/keys/id_rsa"
        )
        reply = ET.fromstring(
            '<rpc-reply message-id="nerdush-tool-storage">'
            "<rpc-error><error-type>protocol</error-type>"
            "<error-tag>unknown-element</error-tag>"
            "<error-severity>error</error-severity>"
            "<error-message>syntax error</error-message>"
            "<error-info><bad-element>bad-rpc</bad-element></error-info>"
            "</rpc-error></rpc-reply>"
        )
        with (
            patch(
                "nerdush.discovery.netconf_tools.target_from_inventory",
                return_value=target,
            ),
            patch(
                "nerdush.discovery.netconf_tools.execute_netconf_requests",
                return_value={"nerdush-tool-storage": reply},
            ),
        ):
            result = await service.query("qfx01", "storage")

        assert result["error"] == "netconf_rpc_error"
        assert result["operation"] == "storage"
        assert result["rpc_error"] == {
            "type": "protocol",
            "tag": "unknown-element",
            "severity": "error",
            "message": "syntax error",
            "info": {"bad-element": "bad-rpc"},
        }
        assert result["retryable"] is False
        assert not any(":cache:" in key for key in redis.values)

    asyncio.run(run())


# Regression case: invalid selector is a structured error.
def test_invalid_selector_is_a_structured_error():
    settings = TopologySettings(runtime_inventory_path="/opt/nerdush/ansible-hosts")
    service = JuniperNetconfService(FakeRedis(), settings)
    result = asyncio.run(service.query("qfx01", "route", selector=""))

    assert result["error"] == "invalid_netconf_query"
    assert result["operation"] == "route"
    assert result["retryable"] is False


# Regression case: singleflight coalesces concurrent identical queries.
def test_singleflight_coalesces_concurrent_identical_queries():
    # Run the requested value.
    async def run():
        settings = TopologySettings(
            runtime_inventory_path="/opt/nerdush/ansible-hosts",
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

        # Execute the requested value.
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
