import asyncio
import json
import time
from unittest.mock import patch

import pytest
from nerdush.config import (
    NetworkDiscoveryNetworkSettings,
    NetworkDiscoverySettings,
    TopologySettings,
)
from nerdush.discovery.linux_openssh import LinuxTarget, SSHCommandResult
from nerdush.discovery.network_probe_tools import (
    NetworkProbeService,
    build_network_probe_command,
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
        if expires and expires <= time.monotonic():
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
        self.values[key] = (value, time.monotonic() + ttl if ttl else None)
        return True

    # Set up the test scenario for pttl.
    async def pttl(self, key):
        item = self.values.get(key)
        if item is None or self._get(key) is None:
            return -2
        return max(0, int((item[1] - time.monotonic()) * 1000)) if item[1] else -1

    # Set up the test scenario for eval.
    async def eval(self, _script, _count, key, token):
        if self._get(key) == token:
            self.values.pop(key, None)
            return 1
        return 0


# Set up the test scenario for discovery settings.
def discovery_settings():
    return NetworkDiscoverySettings(
        networks=[NetworkDiscoveryNetworkSettings(id="lab", cidr="192.0.2.0/24")]
    )


# Regression case: probe builders are fixed and quote targets.
def test_probe_builders_are_fixed_and_quote_targets() -> None:
    command = build_network_probe_command(
        "mtr", "192.0.2.10", port=0, path="/", scheme="https", count=4, max_hops=20
    )
    assert command == "mtr --report --no-dns --report-cycles 4 --max-ttl 20 192.0.2.10"


# Regression case: probe rejects external targets and ports.
def test_probe_rejects_external_targets_and_ports() -> None:
    service = NetworkProbeService(FakeRedis(), TopologySettings(), discovery_settings())
    with pytest.raises(ValueError, match="outside discovered networks"):
        asyncio.run(service.query("203.0.113.10", "ping"))
    with pytest.raises(ValueError, match="allowed_ports"):
        asyncio.run(service.query("192.0.2.10", "tcp", port=4444))


# Regression case: probe result is cached and rate limited.
def test_probe_result_is_cached_and_rate_limited() -> None:
    # Run the requested value.
    async def run():
        service = NetworkProbeService(
            FakeRedis(),
            TopologySettings(network_probe_min_interval_seconds=10),
            discovery_settings(),
        )
        with patch(
            "nerdush.discovery.network_probe_tools.execute_local_command",
            return_value=SSHCommandResult(0, "pong", ""),
        ) as execute:
            first = await service.query("192.0.2.10", "ping")
            second = await service.query("192.0.2.10", "ping")
            forced = await service.query("192.0.2.10", "ping", force_refresh=True)
        assert first["success"] is True
        assert second["cache_hit"] is True
        assert forced["error"] == "network_probe_rate_limited"
        assert execute.call_count == 1
        json.dumps(first)

    asyncio.run(run())



# Regression case: probe normalises inventory alias to declared internal address.
def test_probe_normalises_inventory_alias_to_declared_internal_address() -> None:
    # Run the requested value.
    async def run():
        service = NetworkProbeService(FakeRedis(), TopologySettings(), discovery_settings())
        target = LinuxTarget(name="ex4550-01", host="192.0.2.44")
        with (
            patch(
                "nerdush.discovery.network_probe_tools.resolve_inventory_targets",
                return_value=[target],
            ),
            patch(
                "nerdush.discovery.network_probe_tools.execute_local_command",
                return_value=SSHCommandResult(0, "pong", ""),
            ) as execute,
        ):
            result = await service.query("ex4550-01", "ping")
        assert result["target"] == "192.0.2.44"
        assert "192.0.2.44" in execute.call_args.args[0]

    asyncio.run(run())
