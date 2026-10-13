"""Offline regressions for exact-host auth and connection-address precedence."""
import asyncio
import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from nerdush.config import TopologySettings, TopologyCollectorSettings
from nerdush.discovery import probes, snmp_tools
from nerdush.discovery.snmp_auth import SnmpAuthError, select_snmp_auth
from nerdush.topology2.connection_inventory import candidates


def settings():
    secret = secrets.token_hex(16)
    return TopologySettings(snmp_community={
        "default": secrets.token_hex(16),
        "test-node-a": secret,
        "test-node-b": secret,
        "unset-node": None,
        "empty-node": "",
    }, snmp_version="1", snmp_port=1161)


def test_selector_exact_names_and_fail_closed():
    config = settings()
    selected = select_snmp_auth(config, "test-node-a")
    assert selected.version == "1" and selected.port == 1161
    assert selected.community not in repr(selected)
    for host in ("test-node-a.example.test", "TEST-NODE-A", "other", "192.0.2.10"):
        assert select_snmp_auth(config, host).community == select_snmp_auth(config).community
    assert select_snmp_auth(config, "test-node-b").community == selected.community
    for host in ("unset-node", "empty-node"):
        with pytest.raises(SnmpAuthError, match="snmp_auth_secret_unavailable"):
            select_snmp_auth(config, host)


def test_probe_uses_selector_and_redacts_errors(monkeypatch):
    config = settings()
    expected = select_snmp_auth(config, "test-node-a")
    captured = []
    monkeypatch.setattr(probes.UdpTransportTarget, "create", AsyncMock(return_value=object()))
    monkeypatch.setattr(probes, "CommunityData", lambda value, mpModel: captured.append((value, mpModel)))
    monkeypatch.setattr(probes, "get_cmd", AsyncMock(side_effect=RuntimeError(expected.community)))
    result = asyncio.run(probes.probe_snmp_host("192.0.2.10", host="test-node-a", settings=config,
                                               engine=object(), timeout_seconds=1))
    assert captured == [(expected.community, 0)]
    assert expected.community not in str(result)
    assert result["available"] is False
    assert result["version"] == "1" and result["port"] == 1161


@pytest.mark.parametrize("operation", ["inventory", "interfaces", "system", "neighbors", "subtree"])
def test_all_collectors_use_exact_host_auth(monkeypatch, operation):
    config = settings()
    expected = select_snmp_auth(config, "test-node-a")
    captured = []
    endpoints = []
    async def create(endpoint, **kwargs):
        endpoints.append(endpoint)
        return object()
    async def get(*args, **kwargs):
        captured.append(args[1])
        return None, 0, 0, []
    monkeypatch.setattr(snmp_tools, "SnmpEngine", MagicMock())
    monkeypatch.setattr(snmp_tools.UdpTransportTarget, "create", create)
    monkeypatch.setattr(snmp_tools, "CommunityData", lambda value, mpModel: (value, mpModel))
    monkeypatch.setattr(snmp_tools, "get_cmd", get)
    monkeypatch.setattr(snmp_tools, "next_cmd", get)
    service = snmp_tools.SnmpInterfaceService(config)
    kwargs = {"host": "test-node-a", "address": "192.0.2.10"}
    if operation in {"system", "neighbors"}:
        result = asyncio.run(service.query_standard(**kwargs, operation=operation))
    elif operation == "subtree":
        result = asyncio.run(service.query_subtree(**kwargs, profile="ip"))
    else:
        result = asyncio.run(getattr(service, "query_" + operation)(**kwargs))
    assert "error" not in result
    assert captured and all(item == (expected.community, 0) for item in captured)
    assert endpoints == [("192.0.2.10", 1161)]
    assert expected.community not in str(result)
    assert snmp_tools._auth(config).version == config.snmp_version


def test_concurrent_queries_do_not_share_auth(monkeypatch):
    config = settings()
    expected = select_snmp_auth(config, "test-node-a")
    monkeypatch.setattr(snmp_tools, "SnmpEngine", MagicMock())
    monkeypatch.setattr(snmp_tools.UdpTransportTarget, "create", AsyncMock(return_value=object()))
    seen = []
    async def get(engine, target, settings, var_binds):
        first = snmp_tools._auth(settings)
        await asyncio.sleep(0)
        assert snmp_tools._auth(settings) == first
        seen.append(first)
        return []
    monkeypatch.setattr(snmp_tools, "_get", get)
    async def run():
        service = snmp_tools.SnmpInterfaceService(config)
        return await asyncio.gather(*(service.query_standard(host=host, address="192.0.2.10", operation="system")
                                     for host in ("test-node-a", "unrelated")))
    asyncio.run(run())
    assert expected in seen and select_snmp_auth(config) in seen


def test_missing_secret_does_not_start_transport(monkeypatch):
    config = settings()
    engine = MagicMock()
    monkeypatch.setattr(snmp_tools, "SnmpEngine", engine)
    result = asyncio.run(snmp_tools.SnmpInterfaceService(config).query_inventory(
        host="unset-node", address="192.0.2.10"))
    assert result == {"error": "snmp_auth_secret_unavailable", "host": "unset-node"}
    engine.assert_not_called()


@pytest.mark.parametrize("explicit,checkmk,expected", [
    (None, "192.0.2.10", "192.0.2.10"),
    ("192.0.2.20", "192.0.2.10", "192.0.2.20"),
    (None, "", "node"),
])
def test_connection_address_precedence(tmp_path, explicit, checkmk, expected):
    variables = {"ansible_host": explicit} if explicit else {}
    raw = SimpleNamespace(hosts={"node": {"address": checkmk}}, inventory={})
    config = SimpleNamespace(ansible_inventory_baseline=str(tmp_path / "absent"),
                             enrichment=SimpleNamespace(include_inventory_hosts=True))
    standard = {"inventory": {"connection_variables": ["ansible_host"], "excluded_addresses": []}}
    plan = candidates(raw, {"_meta": {"hostvars": {"node": variables}}}, config, standard, "g1")
    assert len(plan.targets) == 1
    assert plan.targets[0].address == expected
    assert plan.targets[0].variables["ansible_host"] == expected


def test_ambiguous_mapping_never_guesses(tmp_path):
    raw = SimpleNamespace(hosts={"node": {"address": "192.0.2.10"},
                                 "other": {"address": "192.0.2.20"}}, inventory={})
    config = SimpleNamespace(ansible_inventory_baseline=str(tmp_path / "absent"),
                             enrichment=SimpleNamespace(include_inventory_hosts=True))
    standard = {"inventory": {"connection_variables": ["ansible_host"], "excluded_addresses": []}}
    plan = candidates(raw, {"_meta": {"hostvars": {"node": {"ansible_host": "192.0.2.20"}}}},
                      config, standard, "g1")
    assert not plan.targets
    assert plan.failures["inventory:node"] == "ambiguous name/address mapping"


def test_connection_probe_preserves_host_identity_and_ip(monkeypatch):
    from nerdush.topology2 import connection_inventory as connections

    config = settings()
    config.collectors = TopologyCollectorSettings(snmp=True)
    config.checkmk_agent_probe_enabled = False
    config.juniper_netconf_enabled = False
    expected = select_snmp_auth(config, "test-node-a")
    probe = AsyncMock(return_value={"available": True})
    monkeypatch.setattr(probes, "SnmpEngine", MagicMock())
    monkeypatch.setattr(probes, "_probe_snmp", probe)
    monkeypatch.setattr(connections, "classify_target", lambda target, standard: None)
    target = connections.ConnectionTarget("test-node-a", "baseline-alias", "192.0.2.10", {}, {}, True)
    from nerdush.topology2.enrichment_collectors import load_standard
    from nerdush.topology2.merge import default_declaration
    from pathlib import Path
    standard = load_standard(str(Path(__file__).parents[1] / "YAML/enrichment.yml"), default_declaration())
    asyncio.run(connections.probe_targets(connections.ConnectionInventory([target], "g1"), config, standard))
    assert probe.await_args.args == ("192.0.2.10",)
    assert probe.await_args.kwargs["community"] == expected.community
    assert probe.await_args.kwargs["version"] == expected.version
    assert probe.await_args.kwargs["port"] == expected.port


def test_collector_error_redaction_and_context_reset(monkeypatch):
    config = settings()
    expected = select_snmp_auth(config, "test-node-a")
    monkeypatch.setattr(snmp_tools, "SnmpEngine", MagicMock())
    monkeypatch.setattr(snmp_tools.UdpTransportTarget, "create", AsyncMock(side_effect=RuntimeError(expected.community)))
    result = asyncio.run(snmp_tools.SnmpInterfaceService(config).query_inventory(host="test-node-a", address="192.0.2.10"))
    assert expected.community not in str(result)
    assert result["error"] == "snmp_transport_error"
    assert snmp_tools._QUERY_AUTH.get() is None



def test_mapping_secrets_are_hidden_in_repr_and_serialization():
    config = settings()
    secret = select_snmp_auth(config, "test-node-a").community
    assert secret not in repr(config)
    assert secret not in config.model_dump_json()


def test_legacy_scalar_remains_default_and_string_compatible():
    secret = secrets.token_hex(16)
    config = TopologySettings(snmp_community=secret)
    assert config.snmp_community == secret
    assert select_snmp_auth(config, "any-host").community == secret


def test_missing_map_default_fails_only_unconfigured_hosts():
    secret = secrets.token_hex(16)
    config = TopologySettings(snmp_community={"test-node-a": secret})
    assert select_snmp_auth(config, "test-node-a").community == secret
    with pytest.raises(SnmpAuthError, match="snmp_auth_secret_unavailable"):
        select_snmp_auth(config, "other")


def test_outer_settings_validation_does_not_echo_private_mapping():
    from pydantic import ValidationError

    from nerdush.config import Settings
    secret = secrets.token_hex(16)
    with pytest.raises(ValidationError) as caught:
        Settings(topology={"snmp_community": {"test-node-a": secret}, "snmp_port": 0})
    assert secret not in str(caught.value)


@pytest.mark.parametrize("host", ["unset-node", "empty-node"])
@pytest.mark.parametrize("operation", ["inventory", "interfaces", "system", "neighbors", "subtree", "probe"])
def test_empty_host_entry_never_falls_back_or_starts_transport(monkeypatch, host, operation):
    config = settings()
    engine = MagicMock()
    transport = AsyncMock()
    monkeypatch.setattr(snmp_tools, "SnmpEngine", engine)
    monkeypatch.setattr(probes, "_probe_snmp", transport)
    service = snmp_tools.SnmpInterfaceService(config)
    kwargs = {"host": host, "address": "192.0.2.10"}
    if operation in {"system", "neighbors"}:
        result = asyncio.run(service.query_standard(**kwargs, operation=operation))
    elif operation == "subtree":
        result = asyncio.run(service.query_subtree(**kwargs, profile="ip"))
    elif operation == "probe":
        result = asyncio.run(probes.probe_snmp_host(**kwargs, settings=config, engine=object(), timeout_seconds=1))
    else:
        result = asyncio.run(getattr(service, "query_" + operation)(**kwargs))
    assert result["error"] == "snmp_auth_secret_unavailable"
    engine.assert_not_called()
    transport.assert_not_awaited()
