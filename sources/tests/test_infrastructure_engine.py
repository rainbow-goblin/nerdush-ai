"""Private adapter acquisition compiler preserves population, identity and full-result coverage."""
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from nerdush.config import load_settings
from nerdush.infrastructure_query.engine import InfrastructureQueryService
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.query import GraphQueryService


@dataclass
class Host:
    """Use real declared record traversal and the native owning-host convention."""
    name: str
    asset: str
    hardware: dict
    state: int | None = None
    pools: dict = field(default_factory=dict)


@dataclass
class Snapshot:
    """Pin one full resident generation independently of its delivered preview."""
    hosts: dict
    source_failures: dict = field(default_factory=dict)


@pytest.fixture(scope="module")
def settings():
    """Exercise the actual configured YAML standard and protocol loader."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-only-token")
        yield load_settings(Path(__file__).parents[1] / "config.yml")


class Repository:
    """Keep source I/O fake while using the real graph compiler and retention."""
    def __init__(self, hosts, aliases=None, failures=None):
        kinds = {
            "Snapshot": {"fields": {"hosts": {"type": "map[str -> Host]"}}},
            "Host": {"fields": {"name": {"type": "str"}, "asset": {"type": "str"},
                                 "hardware": {"type": "Hardware"}, "state": {"type": "int"},
                                 "pools": {"type": "map[str -> Pool]"}}},
            "Hardware": {"fields": {"ram": {"type": "int"}}},
            "Pool": {"fields": {"name": {"type": "str"}, "health": {"type": "str"}}},
        }
        self.reader = SimpleNamespace(catalogue=SimpleNamespace(declaration=SimpleNamespace(kinds=kinds)))
        self.hosts = {host.name: host for host in hosts}
        self.aliases = aliases or {}
        self.failures = failures or {}
        self.resolutions = []

    def capture(self):
        return SimpleNamespace(snapshot=Snapshot({host.asset: host for host in self.hosts.values()}, self.failures),
                               generation="test-generation", collected_at=datetime.now(UTC).isoformat())

    async def resolve_host_identity(self, selector):
        self.resolutions.append(selector)
        canonical = self.aliases.get(selector, selector)
        if canonical in self.hosts or canonical.startswith("node"):
            host = self.hosts.get(canonical)
            return {"status": "verified", "canonical_name": canonical,
                    "asset_id": host.asset if host else "asset:" + canonical}
        return {"status": "unverified", "selector": selector}


class Live:
    """Supply already observed socket rows and declare their native types."""
    def __init__(self, rows=(), failure=None):
        self.rows, self.failure, self.calls = list(rows), failure, []

    async def query(self, query):
        self.calls.append(query)
        if query.startswith("GET columns"):
            return {"rows": [{"name": "name", "type": "string"},
                             {"name": "state", "type": "int"},
                             {"name": "last_check", "type": "time"}], "query_complete": True}
        if self.failure:
            return {"error": self.failure, "source": "livestatus", "query_complete": False}
        columns = next((line[9:].split() for line in query.splitlines() if line.startswith("Columns:")), [])
        rows = [{key: row.get(key) for key in columns} for row in self.rows]
        return {"rows": rows, "columns": columns, "source": "livestatus", "query_complete": True}


class Remote:
    """A declared optional remote provider may fill gaps only for explicit hosts."""
    name = "ssh"
    requires_target = True

    def __init__(self, ram=1024):
        self.ram, self.calls = ram, []

    def supports(self, path):
        return path == "hosts"

    async def describe(self, path):
        return {"name": {"type": "str"}, "hardware.ram": {"type": "int"}}

    async def read(self, path, fields, **kwargs):
        self.calls.append((fields, kwargs))
        return {"rows": [{"name": identity["canonical_name"], "hardware.ram": self.ram}
                         for identity in kwargs["identities"]], "source": "ssh", "query_complete": True}


class Captured:
    """Represent a complete cached observation with a real historical source time."""
    name = "cache"
    requires_target = False

    def supports(self, path):
        return path == "hosts"

    async def describe(self, path):
        return {"name": {"type": "str"}, "hardware.ram": {"type": "int"}}

    async def read(self, path, fields, **kwargs):
        return {"rows": [{"name": "node1", "hardware.ram": 512}], "source": "topology",
                "source_observed_at": (datetime.now(UTC) - timedelta(days=7)).isoformat(),
                "query_complete": True}


def engine(settings, hosts, live=None, *, aliases=None, failures=None, adapters=(),
           priority=("cache", "checkmk"), enabled=lambda _: True, page_size=50):
    """Wire the production graph service to the new engine, using explicit settings."""
    repository = Repository(hosts, aliases, failures)
    bounds = settings.agent.topology2_query.model_copy(update={"page_size": page_size})
    graph = GraphQueryService(repository, bounds, observations=settings.agent.observations)
    graph.begin_scope("turn")
    service = InfrastructureQueryService(graph, live, repository, priority=priority, enabled=enabled,
        standard=settings.agent.interface_standard, settings=settings.agent.infrastructure_query,
        declaration=settings.agent.e0_declaration, adapters=adapters)
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['checkmk', 'cache'])
async def test_internal_collection_returns_complete_rows_without_retaining_a_preview(settings, source):
    hosts = [Host(f'node{index}', f'asset:node{index}', {'ram': 512}) for index in range(3)]
    live = Live([{'name': host.name, 'state': 0, 'last_check': datetime.now(UTC).timestamp()}
                 for host in hosts]) if source == 'checkmk' else None
    service = engine(settings, hosts, live, priority=(source,), page_size=1)
    result = await service._query_legacy('GET hosts\nColumns: name', scope='turn', retain_result=False)
    assert {row['name'] for row in result['rows']} == {host.name for host in hosts}
    assert 'result_ref' not in result and not service.graph.results
    assert result['observations']['groups']


@pytest.mark.asyncio
async def test_union_is_formed_before_filter_statistics_and_limit(settings):
    live = Live([{"name": "node2", "state": 2, "last_check": datetime.now(UTC).timestamp()}])
    service = engine(settings, [Host("node1", "asset:node1", {"ram": 512}, state=0)], live)
    result = await service._query_legacy("GET hosts\nColumns: name state\nFilter: state = 2\nLimit: 1", scope="turn")
    assert result["rows"] == [{"name": "node2", "state": 2}]
    assert result["source_attempts"] == ["cache", "checkmk"]
    statistic = await service._query_legacy("GET hosts\nStats: count AS hosts", scope="turn")
    assert statistic["rows"] == [{"hosts": 2}]
    assert not any("Limit:" in call or "Stats:" in call for call in live.calls if not call.startswith("GET columns"))


@pytest.mark.asyncio
async def test_alias_identity_merges_one_object_and_retains_conflicting_evidence(settings):
    checked = datetime.now(UTC).timestamp()
    live = Live([{"name": "alias-one", "state": 2, "last_check": checked}])
    service = engine(settings, [Host("node1", "asset:node1", {"ram": 512}, state=0)], live,
                     aliases={"alias-one": "node1"})
    result = await service._query_legacy("GET hosts\nColumns: name state", scope="turn")
    assert len(result["rows"]) == 1
    assert result["rows"][0]["state"] == 2
    conflicts = [entry for entry in result["issues"] if entry.get("code") == "conflicting_observations"]
    state = next(entry for entry in conflicts if entry["path"] == "state")
    assert {entry["value"] for entry in state["observations"]} == {0, 2}
    assert all(entry["evidence_ids"] for entry in state["observations"])


@pytest.mark.asyncio
async def test_partial_empty_sources_never_establish_absence(settings):
    service = engine(settings, [], Live(), failures={"inventory": "source offline"})
    result = await service._query_legacy("GET hosts\nColumns: name\nFilter: name = missing", scope="turn")
    assert result["rows"] == []
    assert result["availability"] == "unknown"
    assert result["coverage"]["objects"] == "partial"
    assert result["query_complete"] is False


@pytest.mark.asyncio
async def test_full_selection_unknown_field_is_not_hidden_by_model_preview(settings):
    service = engine(settings, [Host("node1", "asset:node1", {"ram": 512}),
                               Host("node2", "asset:node2", {"ram": None})],
                     priority=("cache",), page_size=1)
    result = await service._query_legacy("GET hosts\nColumns: name, hardware.ram AS ram", scope="turn")
    assert len(result["rows"]) == 1
    assert result["preview"]["total_rows"] == 2 and result["preview"]["complete"] is False
    assert result["coverage"]["fields"] == "partial"
    assert result["coverage"]["missing_fields"] == ["ram"]
    assert service.result(result["result_ref"], scope="turn")["rows"][1]["ram"] is None


@pytest.mark.asyncio
async def test_disabled_optional_provider_does_not_reduce_known_cache_coverage(settings):
    remote = Remote()
    service = engine(settings, [Host("node1", "asset:node1", {"ram": 512})],
        priority=("cache", "ssh"), adapters=(remote,), enabled=lambda name: name != "ssh")
    result = await service._query_legacy("GET hosts\nHost: node1\nColumns: hardware.ram AS ram", scope="turn")
    assert result["rows"] == [{"ram": 512}]
    assert result["coverage"]["fields"] == "complete" and result["query_complete"] is True
    assert result["source_attempts"] == ["cache"] and not remote.calls
    assert not any(entry.get("code") == "source_disabled" for entry in result["issues"])


@pytest.mark.asyncio
async def test_known_stale_value_remains_complete_when_refresh_provider_is_disabled(settings):
    remote = Remote()
    service = engine(settings, [Host("node1", "asset:node1", {"ram": 512})],
        priority=("cache", "ssh"), adapters=(remote,), enabled=lambda name: name != "ssh")
    service.adapters["cache"] = Captured()
    result = await service._query_legacy("GET hosts\nHost: node1\nColumns: hardware.ram AS ram", scope="turn")
    assert result["rows"] == [{"ram": 512}]
    assert result["coverage"]["fields"] == "complete" and result["query_complete"] is True
    assert result["freshness"]["status"] == "stale" and not remote.calls


@pytest.mark.asyncio
async def test_missing_field_with_disabled_remote_keeps_object_coverage_separate(settings):
    service = engine(settings, [Host("node1", "asset:node1", {"ram": None})],
        priority=("cache", "ssh"), adapters=(Remote(),), enabled=lambda name: name != "ssh")
    result = await service._query_legacy("GET hosts\nHost: node1\nColumns: hardware.ram AS ram", scope="turn")
    assert result["coverage"]["objects"] == "complete"
    assert result["coverage"]["fields"] == "partial" and result["query_complete"] is False
    assert any(entry.get("code") == "source_disabled" and entry.get("fields") == ["hardware.ram"]
               for entry in result["issues"])


@pytest.mark.asyncio
async def test_targeted_remote_fills_nested_gap_before_calculation(settings):
    remote = Remote(2048)
    service = engine(settings, [Host("node1", "asset:node1", {"ram": None})],
                     priority=("cache", "ssh"), adapters=(remote,))
    result = await service._query_legacy("GET hosts\nHost: node1\nColumns: hardware.ram / 1024 AS ram", scope="turn")
    assert result["rows"] == [{"ram": 2.0}]
    assert result["source_attempts"] == ["cache", "ssh"]
    assert remote.calls[0][1]["identities"][0]["canonical_name"] == "node1"
    assert "hardware.ram" in remote.calls[0][0]
    assert remote.calls[0][1]['freshness'] == 'live'


@pytest.mark.parametrize('value', [512, 2048])
async def test_auto_refresh_bypasses_backend_cache_for_stale_measurement(settings, value):
    class FreshRemote(Remote):
        async def read(self, *args, **kwargs):
            result = await super().read(*args, **kwargs)
            result['source_observed_at'] = datetime.now(UTC).isoformat()
            return result
    remote = FreshRemote(value)
    service = engine(settings, [Host('node1', 'asset:node1', {'ram': 512})],
                     priority=('cache', 'ssh'), adapters=(remote,))
    service.adapters['cache'] = Captured()
    result = await service._query_legacy(
        'GET hosts\nHost: node1\nColumns: hardware.ram', scope='turn')
    assert remote.calls[0][1]['freshness'] == 'live'
    assert result['rows'][0]['hardware.ram'] == value
    from nerdush.infrastructure_query.results import cell_freshness
    assert cell_freshness(service.result(result['result_ref'], scope='turn'), 0, 'hardware.ram') == 'fresh'


@pytest.mark.asyncio
async def test_retained_combine_filters_complete_inputs_without_source_reads(settings):
    service = engine(settings, [Host("node1", "asset:node1", {"ram": 512}),
                               Host("node2", "asset:node2", {"ram": 1024})], priority=("cache",))
    first = await service._query_legacy("GET hosts\nColumns: name\nFilter: name = node1", scope="turn")
    second = await service._query_legacy("GET hosts\nColumns: name\nFilter: name = node2", scope="turn")
    result = await service._query_legacy(f"GET result\nResultRef: {first['result_ref']}\n"
        f"Combine: union {second['result_ref']}\nColumns: name\nOrderBy: name desc", scope="turn")
    assert result["rows"] == [{"name": "node2"}, {"name": "node1"}]
    assert result["source_attempts"] == ["retained"]
    assert result["observations"]["groups"]


@pytest.mark.asyncio
async def test_nested_graph_parent_host_and_original_key_remain_available(settings):
    host = Host("node1", "asset:node1", {"ram": 512}, pools={"tank": {"name": "tank", "health": "ONLINE"}})
    service = engine(settings, [host], priority=("cache",))
    result = await service._query_legacy("GET hosts.pools\nColumns: key, host.name AS owner, name, "
                                 "parent.hardware.ram AS ram", scope="turn")
    assert result["rows"] == [{"key": "tank", "owner": "node1", "name": "tank", "ram": 512}]


@pytest.mark.asyncio
async def test_bounded_empty_syslog_is_unknown_in_explicit_host_time_scope(settings):
    class Logs(Remote):
        def supports(self, path):
            return path == "syslog"

        async def describe(self, path):
            return {"host.name": {"type": "str"}, "timestamp": {"type": "str"},
                    "message": {"type": "str"}}

        async def read(self, path, fields, **kwargs):
            self.calls.append((fields, kwargs))
            return {"rows": [], "source": "ssh", "query_complete": False,
                    "selection_limited": True, "issues": [{"source": "ssh", "code": "truncated",
                                                           "message": "Configured log scan bound reached"}]}

    logs = Logs()
    service = engine(settings, [Host("node1", "asset:node1", {"ram": 512})],
                     priority=("cache", "ssh"), adapters=(logs,))
    result = await service._query_legacy("GET syslog\nHost: node1\nTimeRange: today\nColumns: timestamp message", scope="turn")
    assert result["rows"] == [] and result["availability"] == "unknown"
    assert result["coverage"]["objects"] == "partial" and result["query_complete"] is False
    assert logs.calls[0][1]["time_range"] == "today"


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", [False, True])
async def test_native_aggregate_reads_observation_inputs_when_refresh_is_enabled(settings, refresh):
    class Monitoring(Live):
        async def query(self, query):
            if query.startswith("GET columns"):
                return await super().query(query)
            self.calls.append(query)
            if "Stats:" in query:
                return {"rows": [{"state = 2": 0}], "columns": ["state = 2"],
                        "source": "livestatus", "query_complete": True}
            return {"rows": [], "columns": ["name"], "source": "livestatus", "query_complete": True}

    live = Monitoring()
    service = engine(settings, [], live, priority=("checkmk",))
    service.graph.observation_policy = settings.agent.observations.model_copy(update={"refresh_stale_live": refresh})
    result = await service._query_legacy("GET services\nStats: state = 2", scope="turn")
    assert result["rows"] == [{"state = 2": 0}] and result["coverage"]["objects"] == "complete"
    assert live.calls[-1] == ("GET services\nColumns: state last_check" if refresh
                               else "GET services\nStats: state = 2")
    empty = await service._query_legacy("GET services\nColumns: name", scope="turn")
    assert empty["availability"] == "absent" and empty["coverage"]["objects"] == "complete"


@pytest.mark.asyncio
async def test_problem_reports_keep_yaml_hard_actionable_queries_and_warning_scope(settings):
    service = engine(settings, [], Live())
    calls = []

    async def run(name, **kwargs):
        calls.append((name, kwargs))
        if name.endswith("hosts"):
            return [{"name": "node1", "state": 1, "plugin_output": "down", "last_check": 123}]
        if name.startswith("actionable"):
            return [{"host_name": "node1", "description": "Disk", "state": 2,
                     "plugin_output": "full", "last_check": 123}]
        return [{"host_name": "node1", "description": "Disk", "state": state,
                 "plugin_output": "problem", "last_check": 123} for state in (1, 2, 3)]

    service.repository.reader.run = run
    critical = await service._query_legacy("GET problems\nSeverity: critical\nActionable: true", scope="turn")
    assert {row["state"] for row in critical["rows"]} == {"DOWN", "CRIT"}
    assert [name for name, _ in calls] == ["actionable_services", "actionable_hosts"]
    assert all(kwargs == {"fresh": True} for _, kwargs in calls)
    templates = default_catalogue().queries
    for name in ("actionable_services", "actionable_hosts"):
        assert {"state_type = 1", "acknowledged = 0", "scheduled_downtime_depth = 0"} <= set(templates[name].filters)
    warning = await service._query_legacy("GET problems\nSeverity: warning\nColumns: host_name state", scope="turn")
    assert warning["rows"] == [{"host_name": "node1", "state": "WARN"}]


@pytest.mark.asyncio
async def test_problem_filter_stats_keep_healthy_rows_and_partial_empty_unknown(settings):
    service = engine(settings, [], Live())

    async def run(name, **kwargs):
        if name.endswith("services"):
            raise OSError("socat: connection reset by peer")
        return [{"name": "node1", "state": 1, "plugin_output": "Host DOWN", "last_check": 123}]

    service.repository.reader.run = run
    filtered = await service._query_legacy("GET problems\nColumns: host_name state\nFilter: state = DOWN", scope="turn")
    assert filtered["rows"] == [{"host_name": "node1", "state": "DOWN"}]
    assert filtered["coverage"]["objects"] == "partial" and filtered["query_complete"] is False
    assert any(entry.get("error") == "socat: connection reset by peer" for entry in filtered["issues"])
    statistic = await service._query_legacy("GET problems\nStats: count AS problems", scope="turn")
    assert statistic["rows"] == [{"problems": 1}] and statistic["query_complete"] is False
    empty = await service._query_legacy("GET problems\nColumns: host_name\nFilter: state = CRIT", scope="turn")
    assert empty["rows"] == [] and empty["availability"] == "unknown"
