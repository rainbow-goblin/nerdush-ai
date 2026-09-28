import asyncio
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from nerdush.config import TopologySettings
from nerdush.discovery.linux_openssh import LinuxTarget
from nerdush.discovery.pfsense_config import (
    PfSenseConfigService,
    _read_config_via_scp,
    parse_pfsense_config,
)
from nerdush.topology.graph import build_canonical_graph

CONFIG = b"""<pfsense>
  <system><hostname>pf01</hostname><domain>example.internal</domain>
    <dnsserver>192.0.2.53</dnsserver><timezone>UTC</timezone></system>
  <interfaces><wan><if>igb0</if><ipaddr>192.0.2.10</ipaddr><subnet>24</subnet></wan></interfaces>
  <virtualip><vip><mode>carp</mode><interface>wan</interface><subnet>192.0.2.20</subnet>
    <subnet_bits>24</subnet_bits><password>must-not-leak</password></vip></virtualip>
  <hasync><pfsyncenabled/><pfsyncinterface>wan</pfsyncinterface><pfsyncpeerip>192.0.2.11</pfsyncpeerip>
    <synchronizetoip>192.0.2.11</synchronizetoip><password>must-not-leak</password></hasync>
  <unbound><hosts><host>api</host><domain>example.internal</domain><ip>192.0.2.20</ip></hosts>
    <domainoverrides><domain>corp.example</domain><ip>192.0.2.53</ip></domainoverrides></unbound>
  <ntpd><enable/><prefer>time.example</prefer><ispool>pool.ntp.org</ispool></ntpd>
  <installedpackages><haproxy><enable/><carpdev>192.0.2.20</carpdev>
    <ha_backends><item><name>api</name><status>active</status><type>tcp</type>
      <backend_serverpool>api-pool</backend_serverpool><a_extaddr><item>
        <extaddr>192.0.2.20</extaddr><extaddr_port>6443</extaddr_port>
      </item></a_extaddr></item></ha_backends>
    <ha_pools><item><name>api-pool</name><balance>source</balance><check_type>Basic</check_type>
      <ha_servers><item><status>active</status><name>master1.example.internal.</name>
        <address>192.0.2.101</address><port>6443</port></item></ha_servers>
    </item></ha_pools></haproxy></installedpackages>
  <filter><rule><id>1</id><type>pass</type><interface>wan</interface><protocol>tcp</protocol>
    <destination><address>192.0.2.20</address><port>6443</port></destination></rule></filter>
  <cert><refid>cert1</refid><descr>API</descr><crt>secret-pem</crt><prv>secret-key</prv></cert>
  <system><hostname>pf01</hostname><domain>example.internal</domain>
    <dnsserver>192.0.2.53</dnsserver><timezone>UTC</timezone>
    <user><name>root</name><password>secret-hash</password></user></system>
</pfsense>"""


class FakeRedis:
    # Initialize FakeRedis from the supplied settings and collaborators.
    def __init__(self):
        self.values = {}

    # Retrieve the requested value.
    async def get(self, key):
        item = self.values.get(key)
        if not item:
            return None
        value, expires = item
        if expires and expires <= time.monotonic():
            self.values.pop(key, None)
            return None
        return value

    # Set the requested value.
    async def set(self, key, value, *, ex=None, px=None, nx=False, **_kwargs):
        if nx and await self.get(key) is not None:
            return False
        ttl = float(ex) if ex is not None else (float(px) / 1000 if px else None)
        self.values[key] = (
            value,
            time.monotonic() + ttl if ttl is not None else None,
        )
        return True

    # Set up the test scenario for pttl.
    async def pttl(self, key):
        item = self.values.get(key)
        if not item or await self.get(key) is None:
            return -2
        return max(0, int((item[1] - time.monotonic()) * 1000)) if item[1] else -1

    # Set up the test scenario for eval.
    async def eval(self, _script, _count, key, token):
        if await self.get(key) == token:
            self.values.pop(key, None)
            return 1
        return 0


# Regression case: parser normalizes control plane without secret material.
def test_parser_normalizes_control_plane_without_secret_material():
    config = parse_pfsense_config(CONFIG, source_host="pf01")

    assert config["schema"] == "pfsense-config/v1"
    assert config["summary"]["virtual_ips"] == 1
    assert config["summary"]["haproxy_frontends"] == 1
    assert config["haproxy"]["pools"][0]["servers"][0]["port"] == 6443
    assert config["dns"]["host_records"][0]["name"] == "api.example.internal"
    serialized = json.dumps(config)
    assert "must-not-leak" not in serialized
    assert "secret-pem" not in serialized
    assert "secret-key" not in serialized
    assert "secret-hash" not in serialized
    assert config["source"]["raw_config_stored"] is False


# Regression case: parser accepts configuration without high availability section.
def test_parser_accepts_configuration_without_high_availability_section():
    config = parse_pfsense_config(
        b"<pfsense><system><hostname>pf02</hostname></system></pfsense>",
        source_host="pf02",
    )

    assert config["high_availability"] == {
        "pfsync_enabled": False,
        "pfsync_interface": None,
        "pfsync_peer": None,
        "config_sync_peer": None,
        "synchronized_sections": [],
    }


# Regression case: scp uses dedicated strict known hosts file.
def test_scp_uses_dedicated_strict_known_hosts_file(tmp_path: Path):
    known_hosts = tmp_path / "pfsense_known_hosts"
    known_hosts.write_text("trusted-host-key\n", encoding="utf-8")
    settings = TopologySettings(pfsense_known_hosts_path=str(known_hosts))
    target = LinuxTarget("pf01", "192.0.2.10", user="root")

    # Execute the requested value.
    def execute(command, **_kwargs):
        Path(command[-1]).write_bytes(CONFIG)
        return SimpleNamespace(returncode=0, stderr=b"")

    with patch(
        "nerdush.discovery.pfsense_config.subprocess.run", side_effect=execute
    ) as run:
        result = _read_config_via_scp(
            target,
            settings=settings,
            timeout_seconds=30,
            max_output_bytes=4_194_304,
        )

    command = run.call_args.args[0]
    assert result == CONFIG
    assert f"UserKnownHostsFile={known_hosts}" in command
    assert "StrictHostKeyChecking=yes" in command


# Regression case: scp timeout preserves bounded stderr detail.
def test_scp_timeout_preserves_bounded_stderr_detail(tmp_path: Path):
    known_hosts = tmp_path / "pfsense_known_hosts"
    known_hosts.write_text("trusted-host-key\n", encoding="utf-8")
    settings = TopologySettings(pfsense_known_hosts_path=str(known_hosts))
    target = LinuxTarget("pf01", "192.0.2.10", user="root")
    failure = subprocess.TimeoutExpired(
        cmd=["scp"], timeout=30, stderr=b"host key verification prompt"
    )

    with (
        patch(
            "nerdush.discovery.pfsense_config.subprocess.run",
            side_effect=failure,
        ),
        pytest.raises(RuntimeError, match="host key verification prompt"),
    ):
        _read_config_via_scp(
            target,
            settings=settings,
            timeout_seconds=30,
            max_output_bytes=4_194_304,
        )


# Regression case: graph gets compact pfsense dependency projection.
def test_graph_gets_compact_pfsense_dependency_projection():
    config = parse_pfsense_config(CONFIG, source_host="pf01")
    graph = build_canonical_graph(
        checkmk={"hosts": [{"name": "pf01", "address": "192.0.2.10"}], "services": []},
        pfsense_configs={"pf01": config},
    )

    host = next(node for node in graph["nodes"] if node["id"] == "host:pf01")
    assert host["attributes"]["pfsense"]["summary"]["firewall_rules"] == 1
    assert "firewall" not in host["attributes"]["pfsense"]
    kinds = {node.get("attributes", {}).get("service_kind") for node in graph["nodes"]}
    assert {"dns_resolver", "virtual_ip", "haproxy_frontend", "haproxy_pool"} <= kinds
    assert any(edge["relation"] == "depends_on" for edge in graph["edges"])


# Regression case: service reuses digest normalized snapshot.
def test_service_reuses_digest_normalized_snapshot():
    # Run the requested value.
    async def run():
        redis = FakeRedis()
        settings = TopologySettings(pfsense_config_min_interval_seconds=1)
        service = PfSenseConfigService(redis, settings)
        target = LinuxTarget("pf01", "192.0.2.10", user="root")
        with (
            patch(
                "nerdush.discovery.pfsense_config.resolve_inventory_ssh_target",
                return_value=target,
            ),
            patch(
                "nerdush.discovery.pfsense_config._read_config_via_scp",
                return_value=CONFIG,
            ) as execute,
        ):
            first = await service.refresh("pf01", discovery=True)
            second = await service.refresh("pf01", discovery=True)
            query = await service.query("pf01", "haproxy", selector="api")
        assert first["unchanged"] is False
        assert second["unchanged"] is True
        assert query["cache_hit"] is True
        assert second["rate_limited"] is True
        assert execute.call_count == 1

    asyncio.run(run())
