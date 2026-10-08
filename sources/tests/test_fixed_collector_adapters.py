"""Exercise retained collector connectivity, scope limits and factual provenance."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from nerdush.infrastructure_query.collectors import FixedCollectorAdapter
from nerdush.observations.adapters import observe_value
from nerdush.observations.records import ObservationSettings


@pytest.fixture
def catalogue():
    """Use the same declarations that bootstrap will load for the runtime."""
    return yaml.safe_load((Path(__file__).parents[1] / "YAML/standards/collectors.yml").read_text())


@pytest.fixture
def identity():
    """Keep logical host identity distinct from its execution inventory locator."""
    return {"status": "verified", "canonical_name": "node2", "asset_id": "asset:node2",
            "platform_family": "linux", "locators": {"inventory_host": "node2.internal",
                                                          "address": "192.168.55.162"},
            "identity": {"aliases": ["storage2"], "product_uuid": "machine-uuid", "ipv4": []}}


def adapter(catalogue, service, *, source="ssh", backend="linux", limit=3):
    """Create an adapter without a transport or new Redis connection."""
    return FixedCollectorAdapter(
        source, catalogue["sources"][source], {backend: service},
        topology_settings=SimpleNamespace(zfs_tool_max_dataset_records=limit),
        query_settings=SimpleNamespace(log_window_minutes=360, log_max_events=100,
                                       timezone="Asia/Jerusalem"),
        observations=ObservationSettings(freshness_max_age_seconds={source: 300}),
    )


class Linux:
    """Record the fixed old API calls and return their actual response shapes."""

    def __init__(self, *, mismatch=False, installed=True):
        self.calls = []
        self.mismatch = mismatch
        self.installed = installed

    async def query(self, host, operation, **kwargs):
        self.calls.append((host, operation, kwargs))
        selector = json.loads(kwargs["selector"]) if kwargs["selector"] else {}
        if operation == "hardware":
            data = {"cpu_model": "Xeon E5", "logical_cpu_count": 32,
                    "dmi": {"product_name": "PowerEdge", "sys_vendor": "Dell"}}
        elif operation == "memory":
            data = {"meminfo_bytes": {"MemTotal": 128 * 1024**3}}
        elif operation == "zfs":
            data = {"installed": self.installed,
                    "unavailable_reason": "zfs_or_zpool_not_installed"}
            if self.installed:
                data[selector["view"]] = [{"name": "dpool/a", "used_bytes": 100},
                                           {"name": "dpool/b", "used_bytes": 200}]
        elif operation == "log_anomalies":
            data = {"events": [{"message": "hardware error",
                                "timestamp": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}],
                    "time_filter_exact": True, "truncated": False}
        else:
            raise AssertionError(f"unexpected operation: {operation}")
        result = {"data": data, "collected_at": "2026-01-01T00:00:00+00:00",
                  "cache_hit": True, "source": "openssh-fixed-readonly"}
        if self.mismatch:
            result["identity_warning"] = "product UUID differs from the resident identity"
        return result


async def test_target_required_and_unsupported_fields_do_not_run_ssh(catalogue, identity):
    service = Linux()
    source = adapter(catalogue, service)
    unbounded = await source.read("hosts", ("hardware.cpu.model",), filters=("platform = linux",))
    unknown = await source.read("hosts", ("os.product",), identities=[identity])
    assert unbounded["issues"][0]["code"] == "target_required"
    assert unknown["issues"][0]["code"] == "unsupported_fields"
    assert service.calls == []


async def test_host_hardware_and_ram_are_read_from_inventory_identity(catalogue, identity):
    service = Linux()
    result = await adapter(catalogue, service).read(
        "hosts", ("hardware.cpu.model", "hardware.cpu.vcpus", "hardware.memory.usable_bytes"),
        identities=[identity], freshness="live", scope="chat1",
    )
    assert result["rows"] == [{"name": "node2", "asset": "asset:node2",
                                "hardware.cpu.model": "Xeon E5", "hardware.cpu.vcpus": 32,
                                "hardware.memory.usable_bytes": 128 * 1024**3}]
    assert result["query_complete"] is True
    assert {call[1] for call in service.calls} == {"hardware", "memory"}
    assert all(call[0] == "node2.internal" for call in service.calls)
    assert all(call[2]["force_refresh"] for call in service.calls)
    assert all(call[2]["expected_uuid"] == "machine-uuid" for call in service.calls)
    assert all("storage2" in call[2]["aliases"] for call in service.calls)


async def test_cache_read_keeps_original_observation_time(catalogue, identity):
    result = await adapter(catalogue, Linux()).read(
        "hosts", ("hardware.cpu.model",), identities=[identity],
    )
    value = observe_value(result, 0, "hardware.cpu.model")
    origin = result["observations"]["groups"][value.evidence_ids[0]]
    assert origin["source_observed_at"] == "2026-01-01T00:00:00+00:00"
    assert origin["acquisition"] == "cache"
    assert result["observations"]["assessments"]["by_evidence"][value.evidence_ids[0]]["freshness"] == "stale"


async def test_identity_mismatch_cannot_supply_a_fact_for_the_wrong_host(catalogue, identity):
    result = await adapter(catalogue, Linux(mismatch=True)).read(
        "hosts", ("hardware.cpu.model",), identities=[identity],
    )
    assert result["rows"][0]["hardware.cpu.model"] is None
    assert result["query_complete"] is False
    assert any(issue["code"] == "identity_mismatch" for issue in result["issues"])
    assert observe_value(result, 0, "hardware.cpu.model").availability == "source_failed"


async def test_zfs_rows_respect_bounded_collector_completeness(catalogue, identity):
    source = adapter(catalogue, Linux(), limit=2)
    result = await source.read("zfs_datasets", ("name", "used_bytes"), identities=[identity])
    assert [row["name"] for row in result["rows"]] == ["dpool/a", "dpool/b"]
    assert all(row["host.name"] == "node2" for row in result["rows"])
    assert result["query_complete"] is False
    assert result["selection_limited"] is True
    assert any(issue["code"] == "collector_limit_reached" for issue in result["issues"])
    assert await source.describe("hosts.storage.zfs") == await source.describe("zfs_pools")


async def test_zfs_uninstalled_is_not_a_transport_failure(catalogue, identity):
    result = await adapter(catalogue, Linux(installed=False)).read(
        "zfs_datasets", ("name",), identities=[identity],
    )
    assert result["rows"] == []
    assert result["query_complete"] is True
    assert result["issues"][0]["code"] == "not_applicable"


async def test_syslog_uses_fixed_safe_operation_and_reports_scan_limit(catalogue, identity):
    service = Linux()
    result = await adapter(catalogue, service).read(
        "syslog", ("message", "timestamp"), filters=("message ~~ hardware",),
        identities=[identity], time_range="2h",
    )
    host, operation, kwargs = service.calls[0]
    assert host == "node2.internal"
    assert operation == "log_anomalies"
    assert json.loads(kwargs["selector"]) == {"include_all": True, "since_minutes": 120, "max_events": 100}
    assert result["rows"][0]["message"] == "hardware error"
    assert result["query_complete"] is False
    assert result["selection_limited"] is True
    rejected = await adapter(catalogue, service).read(
        "syslog", ("message",), identities=[identity], time_range="2h; reboot",
    )
    assert rejected["rows"] == []
    assert len(service.calls) == 1


async def test_non_linux_identity_never_uses_linux_transport(catalogue, identity):
    service = Linux()
    identity["platform_family"] = "windows"
    result = await adapter(catalogue, service).read("hosts", ("hardware.cpu.model",), identities=[identity])
    assert service.calls == []
    assert result["query_complete"] is False
    assert observe_value(result, 0, "hardware.cpu.model").availability == "not_applicable"


async def test_only_installed_snmp_capabilities_are_advertised(catalogue, identity):
    class Snmp:
        async def query_interfaces(self, **kwargs):
            assert kwargs == {"host": "node2", "address": "192.168.55.162"}
            return {"interfaces": [{"name": "eno1", "oper_status": 1}],
                    "collected_epoch": 1767225600, "coverage": {"complete": False, "limit_reached": True}}

    source = adapter(catalogue, Snmp(), source="snmp_netconf", backend="snmp_interfaces")
    assert source.supports("snmp_interfaces")
    assert not source.supports("hosts")
    assert not source.supports("physical_components")
    result = await source.read("snmp_interfaces", ("name", "oper_status"), identities=[identity])
    assert result["rows"][0]["oper_status"] == 1
    assert result["query_complete"] is False
    assert result["observations"]["groups"]


async def test_hardware_time_range_fails_before_any_ssh_read(catalogue, identity):
    service = Linux()
    result = await adapter(catalogue, service).read(
        "hosts", ("hardware.cpu.model",), identities=[identity], time_range="today",
    )
    assert result["rows"] == []
    assert result["issues"][0]["code"] == "unsupported_time_range"
    assert service.calls == []


async def test_today_exact_midnight_filters_coarse_scan_and_unknown_times(catalogue, identity, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 10, 7, 0, 0, 30, tzinfo=UTC)
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

    class Journal(Linux):
        async def query(self, host, operation, **kwargs):
            result = await super().query(host, operation, **kwargs)
            result["data"]["events"] = [
                {"message": "previous day", "timestamp": "2026-10-06T23:59:59+03:00"},
                {"message": "midnight", "timestamp": "2026-10-07T00:00:00+03:00"},
                {"message": "today", "timestamp": "2026-10-07T03:00:15+03:00"},
                {"message": "unplaced", "timestamp": None},
                {"message": "naive", "timestamp": "2026-10-07T01:00:00"},
            ]
            return result

    monkeypatch.setattr("nerdush.infrastructure_query.collectors.datetime", Clock)
    service = Journal()
    result = await adapter(catalogue, service).read("syslog", ("message",), identities=[identity], time_range="today")
    assert json.loads(service.calls[0][2]["selector"])["since_minutes"] == 181
    assert [row["message"] for row in result["rows"]] == ["midnight", "today"]
    assert sum(issue["code"] == "unknown_event_time" for issue in result["issues"]) == 2
    assert result["query_complete"] is False


async def test_duration_window_has_exact_lower_bound(catalogue, identity, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 10, 7, 10, 0, 30, tzinfo=UTC)
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

    class Journal(Linux):
        async def query(self, host, operation, **kwargs):
            result = await super().query(host, operation, **kwargs)
            result["data"]["events"] = [
                {"message": "before", "timestamp": "2026-10-07T08:00:29+00:00"},
                {"message": "boundary", "timestamp": "2026-10-07T08:00:30+00:00"},
                {"message": "later", "timestamp": "2026-10-07T09:59:00+00:00"},
            ]
            return result

    monkeypatch.setattr("nerdush.infrastructure_query.collectors.datetime", Clock)
    result = await adapter(catalogue, Journal()).read("syslog", ("message",), identities=[identity], time_range="2h")
    assert [row["message"] for row in result["rows"]] == ["boundary", "later"]

