"""Real property evaluation, request isolation, metadata retention and failure boundaries."""

import asyncio
import json
import time
from pathlib import Path

import pytest
import yaml
from nerdush.topology2.build import build
from nerdush.topology2.dump import as_tree
from nerdush.topology2.live import LiveContextRequired, LiveUnavailable
from nerdush.topology2.livestatus import LivestatusError, build_reader
from nerdush.topology2.merge import read_path
from nerdush.topology2.sources import RawData


@pytest.fixture
def snapshot():
    """Bind identified and monitoring-only objects to the same Checkmk source."""
    return build(RawData(
        hosts={
            "node": {"name": "node", "alias": "Storage server", "address": "192.0.2.10",
                     "groups": ["Servers", "Storage"], "parents": ["switch", "gateway"],
                     "labels": {"cmk/os_family": "linux", "custom": "retained"}},
            "target": {"name": "target", "groups": ["Backup", "Endpoints"],
                       "parents": ["gateway"], "labels": {"tag": "backup"}, "alias": "Backup target",
                       "address": "backup.example.test"},
        },
        inventory={"node": {"Nodes": {"hardware": {"Nodes": {"system": {
            "Attributes": {"Pairs": {"uuid": "00000000-0000-0000-0000-000000000001"}},
        }}}}}},
        services={name: [{"description": "Memory", "display_name": "RAM",
                          "check_command": "check_mk-memory", "groups": ["OS", "Capacity"],
                          "labels": {"role": "memory"}, "plugin_output": "old collection output"}]
                  for name in ("node", "target")},
    ))


@pytest.fixture
def reader(monkeypatch):
    """Exercise named query rendering and decoding, replacing only the transport."""
    catalogue = yaml.safe_load((Path(__file__).parents[1] / "YAML/queries.yml").read_text())
    result = build_reader("/unused", catalogue["queries"], timeout_seconds=2)
    return result


def transport(monkeypatch, reader, *, delay=0, fault=None):
    """Return each query's columns in fixed order as an actual reader would decode them."""
    calls = []
    values = {"state": 1, "output": "fresh answer", "perf_data": "used=12;20;30"}

    async def query(self, lines):
        calls.append(lines)
        if delay:
            await asyncio.sleep(delay)
        if fault is not None:
            if isinstance(fault, Exception):
                raise fault
            return fault
        columns = next(line[9:].split() for line in lines if line.startswith("Columns: "))
        prefix = "Filter: host_name = " if lines[0] == "GET services" else "Filter: name = "
        name = next(line[len(prefix):] for line in lines if line.startswith(prefix))
        row = {"name": name, "host_name": name, "description": "Memory", "state": values["state"],
               "hard_state": 2, "plugin_output": values["output"], "long_plugin_output": "details\nline2",
               "perf_data": values["perf_data"], "last_check": 123.5, "next_check": 180,
               "last_state_change": 120, "acknowledged": 0, "scheduled_downtime_depth": 0}
        return [[row[c] for c in columns]]

    monkeypatch.setattr(type(reader), "_request", query)
    return calls, values


def host(snapshot):
    """Select the single identified fixture host."""
    return next(iter(snapshot.hosts.values()))


def test_metadata_retains_all_groups_labels_parents_alias_and_service_bindings(snapshot):
    h = host(snapshot)
    assert h.checkmk_groups == ("Servers", "Storage")
    assert h.checkmk_group == "Servers"
    assert h.checkmk_labels["custom"] == "retained"
    assert h.checkmk_parents == ("switch", "gateway")
    assert h.checkmk_alias == "Storage server"
    assert h.reported_checkmk_address == "192.0.2.10"
    for svc in (h.services["Memory"], snapshot.monitoring_targets["target"].checks["Memory"]):
        assert svc.checkmk_description == "Memory"
        assert svc.checkmk_groups == ("OS", "Capacity")
        assert svc.checkmk_labels == {"role": "memory"}
        assert svc.check_command == "check_mk-memory"
        assert svc.display_name == "RAM"
    target = snapshot.monitoring_targets["target"]
    assert target.checkmk_groups == ("Backup", "Endpoints")
    assert target.checkmk_parents == ("gateway",)
    assert target.checkmk_alias == "Backup target"
    assert target.reported_checkmk_address == "backup.example.test"
    assert target.checkmk_labels == {"tag": "backup"}


def test_first_property_access_waits_and_returns_value_in_that_same_access(snapshot, reader, monkeypatch):
    calls, _ = transport(monkeypatch, reader, delay=0.02)
    events = []

    def consume(graph):
        events.append("before property")
        value = host(graph).services["Memory"].plugin_output
        # There has been no second property access at this assertion.
        assert len(calls) == 1
        assert value == "fresh answer"
        events.append("after property")
        return value

    async def exercise():
        task = asyncio.create_task(snapshot.request(reader, consume))
        while not calls and not task.done():
            await asyncio.sleep(0)
        if task.done():
            await task
        assert events == ["before property"]
        assert not task.done()
        # Event-loop work continues while the synchronous property waits.
        events.append("event loop remains available")
        return await task

    assert asyncio.run(exercise()) == "fresh answer"
    assert events == ["before property", "event loop remains available", "after property"]


def test_each_live_access_collects_fresh_and_bypasses_pass_cache(snapshot, reader, monkeypatch):
    calls, values = transport(monkeypatch, reader)
    key = ("service_live", (("name", "node"), ("service", "Memory")))
    reader._cache[key] = [{"plugin_output": "stale reader cache"}]
    before = as_tree(snapshot)

    def consume(graph):
        svc = host(graph).services["Memory"]
        assert svc.state == 1
        assert svc.live.hard_state == 2
        assert svc.last_check == 123.5
        assert svc.perf_data == "used=12;20;30"
        return svc.plugin_output

    async def exercise():
        assert await snapshot.request(reader, consume) == "fresh answer"
        values["output"] = "new request answer"
        assert await snapshot.request(reader, consume) == "new request answer"

    asyncio.run(exercise())
    assert len(calls) == 10
    assert reader._cache[key][0]["plugin_output"] == "stale reader cache"
    assert as_tree(snapshot) == before
    assert "fresh answer" not in json.dumps(before)


def test_static_reads_and_dump_never_collect_live_even_inside_a_request(snapshot, reader, monkeypatch):
    calls, _ = transport(monkeypatch, reader)
    assert asyncio.run(snapshot.request(reader, lambda graph: (host(graph).name, as_tree(graph))))[0] == "node"
    assert calls == []


@pytest.mark.parametrize("owner_kind", ["host", "service"])
def test_direct_named_live_queries_always_collect_without_a_fresh_option(snapshot, reader, monkeypatch, owner_kind):
    calls, values = transport(monkeypatch, reader)
    owner = host(snapshot) if owner_kind == "host" else host(snapshot).services["Memory"]
    _, spec = reader.catalogue.binding(owner)
    arguments = {name: getattr(owner, attribute) for name, attribute in spec["owners"][type(owner).__name__].items()}
    key = (spec["query"], tuple(sorted(arguments.items())))
    reader._cache[key] = [{"plugin_output": "stale pass result"}]

    async def consume():
        first = await reader.run(spec["query"], **arguments)
        values["output"] = "changed after the first direct read"
        second = await reader.run(spec["query"], fresh=False, **arguments)
        return first[0]["plugin_output"], second[0]["plugin_output"]

    assert asyncio.run(consume()) == ("fresh answer", "changed after the first direct read")
    assert len(calls) == 2
    assert reader._cache[key] == [{"plugin_output": "stale pass result"}]


@pytest.mark.parametrize("monitoring_target", [False, True])
def test_repeated_host_and_service_reads_see_changes_in_the_same_consumer(snapshot, reader, monkeypatch, monitoring_target):
    calls, values = transport(monkeypatch, reader)
    before = as_tree(snapshot)

    def consume(graph):
        owner = graph.monitoring_targets["target"] if monitoring_target else host(graph)
        service = owner.checks["Memory"] if monitoring_target else owner.services["Memory"]
        assert owner.state == 1
        values["state"] = 0
        assert owner.state == 0
        first = service.plugin_output
        values["output"] = "changed during the same consumer"
        second = service.plugin_output
        assert (first, second) == ("fresh answer", "changed during the same consumer")

    asyncio.run(snapshot.request(reader, consume))
    assert len(calls) == 4
    assert as_tree(snapshot) == before


def test_monitoring_only_target_and_check_have_the_same_live_properties(snapshot, reader, monkeypatch):
    calls, _ = transport(monkeypatch, reader)

    def consume(graph):
        target = graph.monitoring_targets["target"]
        return target.state, target.checks["Memory"].plugin_output

    assert asyncio.run(snapshot.request(reader, consume)) == (1, "fresh answer")
    assert len(calls) == 2


def test_read_path_can_read_live_properties_as_plain_fields(snapshot, reader, monkeypatch):
    transport(monkeypatch, reader)
    asset = next(iter(snapshot.hosts))
    assert asyncio.run(snapshot.request(reader, lambda graph: read_path(graph, asset, "services.Memory.plugin_output"))) == "fresh answer"


def test_no_placeholder_or_stale_value_is_returned_outside_a_request(snapshot):
    with pytest.raises(LiveContextRequired):
        _ = host(snapshot).services["Memory"].plugin_output
    with pytest.raises(LiveContextRequired):
        _ = host(snapshot).state


@pytest.mark.parametrize("fault", [[], [["bad"]], LivestatusError("socket unavailable")])
def test_failed_live_reads_raise_in_the_first_access_and_can_retry_in_next_request(snapshot, reader, monkeypatch, fault):
    transport(monkeypatch, reader, fault=fault)
    with pytest.raises((LivestatusError, LiveUnavailable)):
        asyncio.run(snapshot.request(reader, lambda graph: host(graph).services["Memory"].plugin_output))
    transport(monkeypatch, reader)
    assert asyncio.run(snapshot.request(reader, lambda graph: host(graph).services["Memory"].plugin_output)) == "fresh answer"


def test_empty_output_and_zero_state_are_real_values(snapshot, reader, monkeypatch):
    _, values = transport(monkeypatch, reader)
    values.update(state=0, output="", perf_data="")
    assert asyncio.run(snapshot.request(reader, lambda graph: (
        host(graph).services["Memory"].state, host(graph).services["Memory"].plugin_output,
    ))) == (0, "")


def test_async_consumers_are_rejected_before_collecting(snapshot, reader):
    async def consumer(graph):
        return host(graph).state

    with pytest.raises(TypeError, match="synchronous"):
        asyncio.run(snapshot.request(reader, consumer))


def test_concurrent_requests_keep_distinct_observations_and_no_shared_cache(snapshot, reader, monkeypatch):
    calls, _ = transport(monkeypatch, reader, delay=0.01)

    async def exercise():
        return await asyncio.gather(*[
            snapshot.request(reader, lambda graph: host(graph).services["Memory"].plugin_output)
            for _ in range(3)
        ])

    assert asyncio.run(exercise()) == ["fresh answer"] * 3
    assert len(calls) == 3
    assert not reader._cache


@pytest.mark.parametrize("alteration", [
    {"host_name": "different-host"}, {"description": "different-service"},
    {"state": "0"}, {"last_check": float("nan")}, {"plugin_output": None},
])
def test_live_identity_and_types_are_verified_before_returning(snapshot, reader, monkeypatch, alteration):
    async def query(self, lines):
        columns = next(line[9:].split() for line in lines if line.startswith("Columns: "))
        row = dict.fromkeys(columns, 0)
        row.update(host_name="node", description="Memory", plugin_output="", long_plugin_output="", perf_data="")
        row.update(alteration)
        return [[row[c] for c in columns]]

    monkeypatch.setattr(type(reader), "_request", query)
    with pytest.raises(LiveUnavailable):
        asyncio.run(snapshot.request(reader, lambda graph: host(graph).services["Memory"].state))


def test_live_timeout_is_raised_in_the_waiting_access(snapshot, reader, monkeypatch):
    async def query(self, lines):
        await asyncio.Event().wait()

    reader.timeout_seconds = 0.01
    monkeypatch.setattr(type(reader), "_request", query)
    with pytest.raises(LiveUnavailable, match="deadline"):
        asyncio.run(snapshot.request(reader, lambda graph: host(graph).state))


@pytest.mark.parametrize("registration_delay", [0, 0.05])
def test_cancellation_kills_and_waits_for_the_live_socat_process(snapshot, reader, monkeypatch, registration_delay):
    started = asyncio.Event()
    finished = asyncio.Event()
    stopped = []
    submitted = []
    submit = asyncio.run_coroutine_threadsafe

    def delayed_submit(coroutine, loop):
        """Let the transport start before its submitting worker can register it."""
        future = submit(coroutine, loop)
        submitted.append(future)
        if registration_delay:
            # This runs in the synchronous property worker, not the event loop.
            time.sleep(registration_delay)
        return future

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", delayed_submit)

    class Process:
        returncode = None

        async def communicate(self, payload):
            started.set()
            await asyncio.Event().wait()

        def kill(self):
            stopped.append("killed")
            self.returncode = -9

        async def wait(self):
            stopped.append("waited")
            finished.set()
            return self.returncode

    async def spawn(*args, **kwargs):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    async def exercise():
        task = asyncio.create_task(snapshot.request(reader, lambda graph: host(graph).state))
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Request closure must own every already-submitted read. Transport
        # cleanup is asynchronous, so await its actual completion, not a count
        # of scheduling turns which cannot synchronize a worker thread.
        assert submitted and all(future.cancelled() for future in submitted)
        await asyncio.wait_for(finished.wait(), timeout=1)
        assert stopped == ["killed", "waited"]

    asyncio.run(exercise())
    with pytest.raises(LiveContextRequired):
        _ = host(snapshot).state


def test_new_live_module_verbosity_can_be_configured():
    from nerdush.config import Topology2LoggingSettings
    assert Topology2LoggingSettings(components={"live": "DEBUG"}).components == {"live": "DEBUG"}


def test_host_ping_metrics_are_typed_same_access_and_request_local(snapshot, reader, monkeypatch):
    calls, values = transport(monkeypatch, reader)
    values['perf_data'] = 'rta=0.284ms;200;500;0; rtmin=0ms;;;; rtmax=0.650ms;;;; pl=0%;80;100;0;100'
    before = as_tree(snapshot)

    def consume(graph):
        observation = host(graph).metrics
        assert observation['rta'].unit == 'ms'
        assert observation['pl'].unit == '%'
        assert observation['rta'].warning.upper == 200
        return observation['rta'].value

    from decimal import Decimal
    assert asyncio.run(snapshot.request(reader, consume)) == Decimal('0.284')
    assert len(calls) == 1
    values['perf_data'] = values['perf_data'].replace('rta=0.284ms', 'rta=1.234ms')
    assert asyncio.run(snapshot.request(reader, consume)) == Decimal('1.234')
    assert len(calls) == 2
    assert as_tree(snapshot) == before


def test_probe_reads_twice_and_correlates_each_access_with_transport(snapshot, reader, monkeypatch, caplog):
    import logging
    import re

    from nerdush.topology2.probe_live import probe_live

    calls, _ = transport(monkeypatch, reader)
    with caplog.at_level(logging.INFO):
        result = asyncio.run(probe_live(snapshot, reader, "node", "Memory"))
    assert len(calls) == 2
    assert len(result["reads"]) == 2 and result["static_graph_unchanged"]
    starts = [r.message for r in caplog.records if "live read started" in r.message]
    done = [r.message for r in caplog.records if "live read completed" in r.message]
    queries = [r.message for r in caplog.records if "query started" in r.message]
    ids = [re.search(r"read_id=([a-f0-9]+)", line)[1] for line in starts]
    assert len(ids) == len(set(ids)) == 2
    for read_id in ids:
        assert any(f"request_id={read_id}" in line for line in queries)
        assert any(f"read_id={read_id}" in line and '"last_check": 123.5' in line for line in done)
    assert '"host": "node"' in starts[0] and '"service": "Memory"' in starts[0]


def test_probe_cli_reads_only_selected_service_and_saves_results_under_requested_directory(reader, monkeypatch, tmp_path):
    from nerdush.topology2.probe_live import main

    config = tmp_path / "config.yml"
    config.write_text("checkmk:\n  livestatus_socket: /unused\n  query_timeout_seconds: 2\n")
    original = config.read_bytes()
    output = tmp_path / "probe.json"
    calls, _ = transport(monkeypatch, reader)
    assert main(["--config", str(config), "--host", "node", "--service", "Memory", "--output", str(output)]) == 0
    report = json.loads(output.read_text())
    assert len(calls) == 2
    assert all(lines[0] == "GET services" for lines in calls)
    assert report["static_graph_unchanged"]
    assert [r["observation"]["last_check"] for r in report["reads"]] == [123.5, 123.5]
    assert output.with_suffix(".log").read_text().count("live read completed") == 2
    assert config.read_bytes() == original

