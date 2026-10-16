import asyncio
import datetime as dt
import json

import pytest
from unittest.mock import AsyncMock, patch

from nerdush.config import NetworkDiscoveryNetworkSettings, NetworkDiscoverySettings
from nerdush.network import NetworkDiscoveryService


class FakeRedis:
    # Initialize FakeRedis from the supplied settings and collaborators.
    def __init__(self) -> None:
        self.values = {}
        self.ttls = {}

    # Retrieve the requested value.
    async def get(self, key):
        return self.values.get(key)

    async def scan_iter(self, *, match, count):
        from fnmatch import fnmatchcase
        for key in list(self.values):
            if fnmatchcase(key, match):
                yield key

    # Set the requested value.
    async def set(self, key, value, ex=None):
        self.values[key] = value
        self.ttls[key] = ex
        return True

    # Set up the test scenario for ttl.
    async def ttl(self, key):
        return self.ttls.get(key, -2)

    # Delete the requested value.
    async def delete(self, key):
        self.values.pop(key, None)
        self.ttls.pop(key, None)
        return 1


# Set up the test scenario for settings.
def _settings() -> NetworkDiscoverySettings:
    return NetworkDiscoverySettings(
        timeout_ms=2000,
        cache_ttl_seconds=86400,
        networks=[
            NetworkDiscoveryNetworkSettings(
                id="servers", cidr="192.0.2.0/29", name="Servers"
            )
        ],
    )


# Regression case: discovery reuses redis until missing and force refresh bypasses cache.
def test_discovery_reuses_redis_until_missing_and_force_refresh_bypasses_cache() -> None:
    redis = FakeRedis()
    service = NetworkDiscoveryService(redis, _settings())
    service._run_fping = AsyncMock(return_value=["192.0.2.2", "192.0.2.3"])

    first = asyncio.run(service.discover("servers"))
    second = asyncio.run(service.discover("servers"))
    forced = asyncio.run(service.discover("servers", force_refresh=True))

    assert first["networks"][0]["cache_hit"] is False
    assert second["networks"][0]["cache_hit"] is True
    assert forced["networks"][0]["cache_hit"] is False
    assert forced["networks"][0]["forced"] is True
    assert service._run_fping.await_count == 2
    key = "nerdush:network-discovery:fping:v1:servers"
    assert redis.ttls[key] == 86400
    assert json.loads(redis.values[key])["hosts"] == ["192.0.2.2", "192.0.2.3"]


# Regression case: expired cache is rescanned.
def test_expired_cache_is_rescanned() -> None:
    redis = FakeRedis()
    service = NetworkDiscoveryService(redis, _settings())
    service._run_fping = AsyncMock(side_effect=[["192.0.2.2"], ["192.0.2.4"]])

    asyncio.run(service.discover("servers"))
    key = "nerdush:network-discovery:fping:v1:servers"
    redis.values.pop(key)
    redis.ttls.pop(key)
    refreshed = asyncio.run(service.discover("servers"))

    assert refreshed["hosts"] == ["192.0.2.4"]
    assert service._run_fping.await_count == 2


# Regression case: fping cache with non positive redis ttl is rescanned.
def test_fping_cache_with_non_positive_redis_ttl_is_rescanned() -> None:
    redis = FakeRedis()
    service = NetworkDiscoveryService(redis, _settings())
    service._run_fping = AsyncMock(side_effect=[["192.0.2.2"], ["192.0.2.4"]])

    asyncio.run(service.discover("servers"))
    key = service._fping_cache_key("servers")
    redis.ttls[key] = -2
    refreshed = asyncio.run(service.discover("servers"))

    assert refreshed["hosts"] == ["192.0.2.4"]
    assert refreshed["networks"][0]["cache_hit"] is False
    assert service._run_fping.await_count == 2


# Regression case: fping cache with expired payload timestamp is rescanned.
def test_fping_cache_with_expired_payload_timestamp_is_rescanned() -> None:
    redis = FakeRedis()
    service = NetworkDiscoveryService(redis, _settings())
    service._run_fping = AsyncMock(side_effect=[["192.0.2.2"], ["192.0.2.4"]])

    asyncio.run(service.discover("servers"))
    key = service._fping_cache_key("servers")
    value = json.loads(redis.values[key])
    value["expires_at"] = (
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
    ).isoformat()
    redis.values[key] = json.dumps(value)
    redis.ttls[key] = 100
    refreshed = asyncio.run(service.discover("servers"))

    assert refreshed["hosts"] == ["192.0.2.4"]
    assert service._run_fping.await_count == 2


# Regression case: fping uses two second target timeout and no retries.
def test_fping_uses_two_second_target_timeout_and_no_retries() -> None:
    service = NetworkDiscoveryService(FakeRedis(), _settings())

    process = AsyncMock()
    process.returncode = 1
    process.communicate = AsyncMock(return_value=(b"192.0.2.3\n192.0.2.2\n", b""))

    with patch(
        "nerdush.network.discovery.asyncio.create_subprocess_exec",
        new=AsyncMock(return_value=process),
    ) as create_process:
        hosts = asyncio.run(service._run_fping("192.0.2.0/29"))

    args = create_process.await_args.args
    assert "-a" in args
    assert args[args.index("-t") + 1] == "2000"
    assert args[args.index("-r") + 1] == "0"
    assert args[args.index("-g") + 1] == "192.0.2.0/29"
    assert hosts == ["192.0.2.2", "192.0.2.3"]


# Regression case: unknown network id is rejected.
def test_unknown_network_id_is_rejected() -> None:
    service = NetworkDiscoveryService(FakeRedis(), _settings())
    try:
        asyncio.run(service.discover("not-allowed"))
    except ValueError as exc:
        assert "unknown network_id" in str(exc)
    else:
        raise AssertionError("unknown network id was accepted")


# Regression case: fast cache reuse and force refresh preserve per-host TTLs.
def test_fast_nmap_reuses_cache_and_force_refresh_bypasses_it() -> None:
    redis = FakeRedis()
    service = NetworkDiscoveryService(redis, _settings())
    service._run_fping = AsyncMock(return_value=["192.0.2.2"])
    service._run_nmap = AsyncMock(
        side_effect=[
            [service._empty_nmap_row("192.0.2.2")],
            [service._empty_nmap_row("192.0.2.2")],
        ]
    )

    first = asyncio.run(service.discover_nmap("servers"))
    second = asyncio.run(service.discover_nmap("servers"))
    forced = asyncio.run(service.discover_nmap("servers", force_refresh=True))

    assert first["networks"][0]["cache_hit"] is False
    assert second["networks"][0]["cache_hit"] is True
    assert forced["networks"][0]["cache_hit"] is False
    assert forced["networks"][0]["forced"] is True
    assert service._run_fping.await_count == 1
    assert service._run_nmap.await_count == 2
    fast_key = "nerdush:network-discovery:nmap:v3:servers:fast:192.0.2.2"
    deep_key = "nerdush:network-discovery:nmap:v3:servers:deep:192.0.2.2"
    assert redis.ttls[fast_key] == 1_209_600
    assert deep_key not in redis.values
    assert json.loads(redis.values[fast_key])["row"]["ip"] == "192.0.2.2"


# Regression case: cached nmap table does not trigger fping or nmap.
def test_cached_nmap_table_does_not_trigger_fping_or_nmap() -> None:
    redis = FakeRedis()
    service = NetworkDiscoveryService(redis, _settings())
    service._run_fping = AsyncMock(return_value=["192.0.2.2"])
    service._run_nmap = AsyncMock(
        side_effect=[
            [service._empty_nmap_row("192.0.2.2")],
            [service._empty_nmap_row("192.0.2.2")],
            [],
        ]
    )

    asyncio.run(service.discover_nmap("servers"))
    service._run_fping.reset_mock()
    service._run_nmap.reset_mock()
    cached = asyncio.run(service.discover_nmap("servers"))

    assert cached["networks"][0]["cache_hit"] is True
    service._run_fping.assert_not_awaited()
    service._run_nmap.assert_not_awaited()


# Regression case: only expired fast observations are rescanned.
def test_only_expired_fast_host_is_rescanned() -> None:
    redis = FakeRedis()
    service = NetworkDiscoveryService(redis, _settings())
    hosts = ["192.0.2.2", "192.0.2.3"]
    service._run_fping = AsyncMock(return_value=hosts)
    service._run_nmap = AsyncMock(
        side_effect=[
            [service._empty_nmap_row(ip) for ip in hosts],
            [service._empty_nmap_row(ip) for ip in hosts],
            [],
        ]
    )
    asyncio.run(service.discover_nmap("servers"))

    expired = service._nmap_host_cache_key("servers", "fast", "192.0.2.3")
    asyncio.run(redis.delete(expired))
    service._run_nmap = AsyncMock(
        return_value=[service._empty_nmap_row("192.0.2.3")]
    )

    result = asyncio.run(service.discover_nmap("servers"))

    service._run_nmap.assert_awaited_once()
    assert service._run_nmap.await_args.args[0] == ["192.0.2.3"]
    assert service._run_nmap.await_args.kwargs["protocol"] == "fast"
    network = result["networks"][0]
    assert network["fast_scanned_host_count"] == 1


# Regression case: failed host batch is reported and later batches continue.
def test_failed_host_batch_is_reported_and_later_batches_continue() -> None:
    redis = FakeRedis()
    settings = _settings()
    settings.nmap_scan_batch_size = 1
    service = NetworkDiscoveryService(redis, settings)
    service._run_nmap = AsyncMock(
        side_effect=[
            [service._empty_nmap_row("192.0.2.2")],
            RuntimeError("second batch failed"),
            [service._empty_nmap_row("192.0.2.4")],
        ]
    )

    results, errors = asyncio.run(
        service._scan_nmap_stage(
            service.networks["servers"],
            stage="fast",
            hosts=["192.0.2.2", "192.0.2.3", "192.0.2.4"],
        )
    )

    first = service._nmap_host_cache_key("servers", "fast", "192.0.2.2")
    second = service._nmap_host_cache_key("servers", "fast", "192.0.2.3")
    third = service._nmap_host_cache_key("servers", "fast", "192.0.2.4")
    assert first in redis.values
    assert redis.ttls[first] == 1_209_600
    assert second not in redis.values
    assert third in redis.values
    assert set(results) == {"192.0.2.2", "192.0.2.4"}
    assert errors == [
        {
            "stage": "fast",
            "protocol": "fast",
            "hosts": ["192.0.2.3"],
            "host_count": 1,
            "error_type": "RuntimeError",
            "message": "second batch failed",
        }
    ]


# Regression case: partial failures preserve other fast observations.
def test_fast_batch_failure_preserves_successful_hosts() -> None:
    redis = FakeRedis()
    settings = _settings()
    settings.nmap_scan_batch_size = 1
    service = NetworkDiscoveryService(redis, settings)
    service._run_fping = AsyncMock(return_value=["192.0.2.2", "192.0.2.3"])
    service._run_nmap = AsyncMock(
        side_effect=[
            [service._empty_nmap_row("192.0.2.2")],
            RuntimeError("fast timeout for host 3"),
            [service._empty_nmap_row("192.0.2.2")],
            [],
        ]
    )

    result = asyncio.run(service.discover_nmap("servers"))

    network = result["networks"][0]
    assert network["fast_scanned_host_count"] == 1
    assert network["scan_error_count"] == 1
    assert network["scan_errors"][0]["hosts"] == ["192.0.2.3"]
    assert [call.kwargs["protocol"] for call in service._run_nmap.await_args_list] == [
        "fast",
        "fast",
    ]


# Regression case: discovery cannot launch expensive probe profiles.
def test_nmap_uses_only_the_fast_profile() -> None:
    service = NetworkDiscoveryService(FakeRedis(), _settings())
    process = AsyncMock(returncode=0)
    process.communicate = AsyncMock(return_value=(b'<nmaprun/>', b''))
    with patch("nerdush.network.discovery.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)) as create:
        asyncio.run(service._run_nmap(["192.0.2.2"], protocol="fast"))
    args = create.await_args.args
    assert "-R" in args and "-sS" in args and "-T4" in args
    assert args[args.index("--top-ports") + 1] == "1000"
    assert not {"-p-", "-sV", "-O", "--script", "--traceroute", "-sU"}.intersection(args)
    assert args[-4:] == ("-oX", "-", "-iL", "-")
    process.communicate.assert_awaited_once_with(input=b"192.0.2.2\n")


@pytest.mark.parametrize("stage", ["deep", "all"])
def test_removed_stages_are_rejected_before_any_network_work(stage):
    service = NetworkDiscoveryService(FakeRedis(), _settings())
    service._run_fping, service._run_nmap = AsyncMock(), AsyncMock()
    with pytest.raises(ValueError, match="only fast is supported"):
        asyncio.run(service.discover_nmap("servers", stage=stage))
    service._run_fping.assert_not_awaited()
    service._run_nmap.assert_not_awaited()


@pytest.mark.parametrize("protocol", ["tcp", "udp"])
def test_deep_probe_profiles_are_rejected_before_process_creation(protocol):
    service = NetworkDiscoveryService(FakeRedis(), _settings())
    with patch("nerdush.network.discovery.asyncio.create_subprocess_exec", new=AsyncMock()) as create:
        with pytest.raises(ValueError, match="unsupported nmap protocol"):
            asyncio.run(service._run_nmap(["192.0.2.2"], protocol=protocol))
    create.assert_not_awaited()


def test_nmap_reverse_dns_uses_configured_dns_servers() -> None:
    settings = _settings()
    settings.nmap_dns_servers = ["192.0.2.53", "192.0.2.54"]
    service = NetworkDiscoveryService(FakeRedis(), settings)

    xml = b'<?xml version="1.0"?><nmaprun></nmaprun>'
    process = AsyncMock()
    process.returncode = 0
    process.communicate = AsyncMock(return_value=(xml, b""))

    with patch(
        "nerdush.network.discovery.asyncio.create_subprocess_exec",
        new=AsyncMock(return_value=process),
    ) as create_process:
        asyncio.run(
            service._run_nmap(
                ["192.0.2.2"],
                protocol="fast",
                dns_servers=["192.0.2.53", "192.0.2.54"],
            )
        )

    args = create_process.await_args.args
    assert "-R" in args
    assert "-n" not in args
    assert args[args.index("--dns-servers") + 1] == "192.0.2.53,192.0.2.54"


# Regression case: nmap reverse dns can be overridden per network.
def test_nmap_reverse_dns_can_be_overridden_per_network() -> None:
    settings = NetworkDiscoverySettings(
        nmap_dns_servers=["192.0.2.53"],
        networks=[
            NetworkDiscoveryNetworkSettings(
                id="inherit", cidr="192.0.2.0/29"
            ),
            NetworkDiscoveryNetworkSettings(
                id="override",
                cidr="198.51.100.0/29",
                dns_servers=["198.51.100.53"],
            ),
            NetworkDiscoveryNetworkSettings(
                id="system", cidr="203.0.113.0/29", dns_servers=[]
            ),
        ],
    )
    service = NetworkDiscoveryService(FakeRedis(), settings)

    assert service._effective_nmap_dns_servers(service.networks["inherit"]) == ["192.0.2.53"]
    assert service._effective_nmap_dns_servers(service.networks["override"]) == ["198.51.100.53"]
    assert service._effective_nmap_dns_servers(service.networks["system"]) == []


# Regression case: nmap cache is invalidated when effective dns servers change.
def test_nmap_cache_is_invalidated_when_effective_dns_servers_change() -> None:
    redis = FakeRedis()
    first_settings = NetworkDiscoverySettings(
        nmap_dns_servers=["192.0.2.53"],
        networks=[NetworkDiscoveryNetworkSettings(id="servers", cidr="192.0.2.0/29")],
    )
    first = NetworkDiscoveryService(redis, first_settings)
    first._run_fping = AsyncMock(return_value=["192.0.2.2"])
    first._run_nmap = AsyncMock(
        side_effect=[
            [first._empty_nmap_row("192.0.2.2")],
            [first._empty_nmap_row("192.0.2.2")],
            [],
        ]
    )
    asyncio.run(first.discover_nmap("servers"))

    second_settings = NetworkDiscoverySettings(
        nmap_dns_servers=["192.0.2.54"],
        networks=[NetworkDiscoveryNetworkSettings(id="servers", cidr="192.0.2.0/29")],
    )
    second = NetworkDiscoveryService(redis, second_settings)
    second._run_fping = AsyncMock(return_value=["192.0.2.2"])
    second._run_nmap = AsyncMock(
        side_effect=[
            [second._empty_nmap_row("192.0.2.2")],
            [second._empty_nmap_row("192.0.2.2")],
            [],
        ]
    )

    refreshed = asyncio.run(second.discover_nmap("servers"))
    assert refreshed["networks"][0]["cache_hit"] is False
    assert refreshed["networks"][0]["dns_servers"] == ["192.0.2.54"]
    assert second._run_nmap.await_count == 1
    assert second._run_nmap.await_args_list[0].kwargs["dns_servers"] == ["192.0.2.54"]

# Regression case: nmap xml is normalized into host attributes.
def test_nmap_xml_is_normalized_into_host_attributes() -> None:
    xml = b'''<?xml version="1.0"?>
<nmaprun>
  <host>
    <status state="up" reason="syn-ack"/>
    <address addr="192.0.2.2" addrtype="ipv4"/>
    <address addr="AA:BB:CC:DD:EE:FF" addrtype="mac" vendor="Example Vendor"/>
    <hostnames><hostname name="node02.example" type="PTR"/><hostname name="alias.example" type="user"/></hostnames>
    <ports>
      <port protocol="tcp" portid="22">
        <state state="open" reason="syn-ack"/>
        <service name="ssh" product="OpenSSH" version="9.2" method="probed" conf="10">
          <cpe>cpe:/a:openbsd:openssh:9.2</cpe>
        </service>
        <script id="ssh-hostkey" output="2048 SHA256:example"/>
      </port>
    </ports>
    <os>
      <osmatch name="Linux 5.10 - 6.2" accuracy="96">
        <osclass type="general purpose" vendor="Linux" osfamily="Linux" osgen="6.X" accuracy="96">
          <cpe>cpe:/o:linux:linux_kernel:6</cpe>
        </osclass>
      </osmatch>
    </os>
    <uptime seconds="86400" lastboot="Tue Aug 11 00:00:00 2026"/>
    <distance value="1"/>
    <trace><hop ttl="1" ipaddr="192.0.2.1" rtt="0.41" host="gw.example"/></trace>
  </host>
</nmaprun>'''
    root = __import__("xml.etree.ElementTree", fromlist=["ElementTree"]).fromstring(xml)
    rows = NetworkDiscoveryService._parse_nmap_xml(root)

    assert len(rows) == 1
    row = rows[0]
    assert row["ip"] == "192.0.2.2"
    assert row["hostname"] == "node02.example"
    assert row["hostnames"] == [{"name": "node02.example", "type": "PTR"}, {"name": "alias.example", "type": "user"}]
    assert row["mac"] == "aa:bb:cc:dd:ee:ff"
    assert row["mac_vendor"] == "Example Vendor"
    assert row["os"]["name"] == "Linux 5.10 - 6.2"
    assert row["os"]["accuracy"] == 96
    assert row["uptime"]["seconds"] == 86400
    assert row["distance"] == 1
    assert row["trace"][0]["ip"] == "192.0.2.1"
    port = row["ports"][0]
    assert port["port"] == 22
    assert port["protocol"] == "tcp"
    assert port["service"]["product"] == "OpenSSH"
    assert port["service"]["cpe"] == ["cpe:/a:openbsd:openssh:9.2"]
    assert port["scripts"]["ssh-hostkey"].startswith("2048")


# Regression case: cached show never scans.
def test_cached_show_never_scans() -> None:
    redis = FakeRedis()
    service = NetworkDiscoveryService(redis, _settings())
    service._run_fping = AsyncMock()
    service._run_nmap = AsyncMock()

    fping = asyncio.run(service.get_cached_fping("servers"))
    nmap = asyncio.run(service.get_cached_nmap("servers"))

    assert fping["networks"][0]["cache_missing"] is True
    assert nmap["networks"][0]["cache_missing"] is True
    service._run_fping.assert_not_awaited()
    service._run_nmap.assert_not_awaited()


# Regression case: cached host records are read in bounded parallel batches.
def test_cached_host_records_are_read_in_bounded_parallel_batches() -> None:
    settings = _settings()
    settings.nmap_scan_batch_size = 2
    service = NetworkDiscoveryService(FakeRedis(), settings)
    active = 0
    maximum = 0
    calls = 0

    # Load record.
    async def load_record(network, *, stage, ip):
        nonlocal active, maximum, calls
        calls += 1
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0)
        active -= 1

    service._load_nmap_host_cache = load_record
    asyncio.run(
        service._load_nmap_host_records(
            service.networks["servers"],
            ["192.0.2.2", "192.0.2.3", "192.0.2.4", "192.0.2.5"],
        )
    )

    assert calls == 4
    assert maximum == 2  # one fast record per host, bounded by batch size
