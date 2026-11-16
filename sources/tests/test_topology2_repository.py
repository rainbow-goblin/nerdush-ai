"""Exercise resident startup, pinned generations and fresh request-time property reads."""

import ast
import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from nerdush.topology2 import repository as resident_module
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.dump import as_tree, write_graph2_dump
from nerdush.topology2.livestatus import build_reader
from nerdush.topology2.repository import (
    Topology2Repository,
    Topology2Unavailable,
    build_repository,
)
from nerdush.topology2.sources import RawData


def raw_data():
    """Provide an identified host plus a monitoring-only target using genuine source shapes."""
    return RawData(hosts={"node": {"labels": {"cmk/os_family": "linux"}}, "target": {}},
                   inventory={"node": {"Nodes": {"hardware": {"Nodes": {"system": {"Attributes": {"Pairs": {
                       "uuid": "00000000-0000-0000-0000-000000000001",
                   }}}}}}}}, services={"node": [{"description": "Memory", "check_command": "check_mk-mem_linux"}]})


@pytest.fixture
def repo():
    return Topology2Repository(build_reader("/unused", default_catalogue(), timeout_seconds=1))


@pytest.mark.asyncio
async def test_history_identity_uses_current_hardware_and_requires_weak_identity_confirmation(repo, monkeypatch):
    collector(monkeypatch)
    first = await repo.initialize()
    identity = await repo.resolve_host_identity("node")
    reference = {"entity_kind": "host", "reference": "node", "asset_id": identity["asset_id"],
                 "graph_generation": first.generation, "locators": {"name": "node",
                 "product_uuid": identity["identity"]["product_uuid"]}}
    current = await repo.refresh()
    resolved = await repo.resolve_history_reference(reference)
    assert resolved["status"] == "verified" and resolved["generation"] == current.generation
    weak = {**reference, "locators": {"name": "node"}}
    assert (await repo.resolve_history_reference(weak))["status"] == "unverified"
    mismatch = {**reference, "locators": {"name": "node", "product_uuid": "unknown-hardware"}}
    assert (await repo.resolve_history_reference(mismatch))["status"] == "not_found"


def collector(monkeypatch, *, fault=None):
    """Replace only collection so the real builder, publication and request mechanics remain exercised."""
    calls = []

    async def collect(reader):
        calls.append(True)
        await asyncio.sleep(0)
        if fault:
            raise fault
        reader._cache[("raw", ())] = [{"large_response": "transient"}]
        return raw_data()

    monkeypatch.setattr(resident_module, "collect", collect)
    return calls


@pytest.mark.asyncio
async def test_source_locators_share_resident_identity_and_reject_ambiguous_hosts(repo, monkeypatch):
    from copy import deepcopy

    assert (await repo.resolve_host_identity("node"))["error"] == "topology2_unavailable"
    calls = collector(monkeypatch)
    await repo.initialize()
    host = next(iter(repo.snapshot.hosts.values()))
    host.aliases = ("node-alias",)
    host.checkmk_address = "192.0.2.10"
    repo.snapshot.by_ip["192.0.2.10"] = {host.asset}
    from nerdush.topology2.merge import reindex
    reindex(repo.snapshot)
    resolved = await repo.resolve_host_identity("NODE-ALIAS")
    assert resolved["canonical_name"] == host.name
    assert resolved["locators"] == {
        "inventory_host": host.name, "checkmk_host": host.name, "address": "192.0.2.10",
    }
    assert resolved["identity"]["ipv4"] == ["192.0.2.10"]
    assert (await repo.resolve_host_identity("192.0.2.10"))["locators"]["inventory_host"] == host.name
    target = await repo.resolve_host_identity("target")
    assert target["locators"]["checkmk_host"] == "target"
    assert not target["locators"].get("inventory_host")
    duplicate = deepcopy(host)
    duplicate.asset = "other-asset"
    duplicate.name = "other-host"
    repo.snapshot.hosts[duplicate.asset] = duplicate
    reindex(repo.snapshot)
    assert (await repo.resolve_host_identity("node-alias"))["error"] == "host_identity_ambiguous"
    assert (await repo.resolve_host_identity("missing"))["error"] == "host_identity_not_found"
    assert calls == [True]


def test_initialize_collects_once_and_retains_objects_and_metadata(repo, monkeypatch):
    calls = collector(monkeypatch)
    with pytest.raises(Topology2Unavailable):
        _ = repo.snapshot
    assert not repo.ready

    async def exercise():
        first, second = await asyncio.gather(repo.initialize(), repo.initialize())
        third = await repo.initialize()
        assert first is second is third is repo.capture()
        assert repo.snapshot is first.snapshot
        assert repo.ready and len(repo.snapshot.hosts) == 1 and len(repo.snapshot.monitoring_targets) == 1
        assert first.collected_at and first.generation.startswith("topology2-")

    asyncio.run(exercise())
    assert len(calls) == 1 and not repo.reader._cache


def test_dump_captures_the_same_resident_generation_without_reading_sources(repo, monkeypatch):
    calls = collector(monkeypatch)
    resident = asyncio.run(repo.initialize())
    for _ in range(2):
        output = io.BytesIO()
        manifest = write_graph2_dump(resident.snapshot, None, output, resident=resident)
        assert manifest["source"] == "process_memory" and manifest["generation"] == resident.generation
        assert manifest["collected_at"] == resident.collected_at
        assert "comparison" not in manifest and "summary" in manifest
        with ZipFile(output) as archive:
            assert json.loads(archive.read("graph2.json")) == as_tree(repo.snapshot, compact=True)
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["required", "empty", "exception", "build"])
def test_failed_refresh_retains_the_last_complete_graph(repo, monkeypatch, failure):
    collector(monkeypatch)

    async def exercise():
        original = await repo.initialize()

        async def bad_collection(reader):
            reader._cache[("raw", ())] = [{}]
            if failure == "exception":
                raise RuntimeError("source failed")
            if failure == "empty":
                return RawData()
            raw = raw_data()
            if failure == "required":
                raw.failures[raw.source_queries["inventory"]] = "timeout"
            return raw

        monkeypatch.setattr(resident_module, "collect", bad_collection)
        if failure == "build":
            def fail_build(*args, **kwargs):
                raise ValueError("invalid declaration")
            monkeypatch.setattr(resident_module, "build", fail_build)
        with pytest.raises((Topology2Unavailable, RuntimeError, ValueError)):
            await repo.refresh()
        assert repo.capture() is original and repo.ready
        assert not repo.reader._cache

    asyncio.run(exercise())


def test_failed_startup_is_not_published_and_can_be_retried(repo, monkeypatch):
    collector(monkeypatch, fault=RuntimeError("socket unavailable"))

    async def exercise():
        with pytest.raises(RuntimeError, match="socket unavailable"):
            await repo.initialize()
        assert not repo.ready
        with pytest.raises(Topology2Unavailable):
            repo.capture()
        calls = collector(monkeypatch)
        await repo.initialize()
        assert repo.ready and len(calls) == 1

    asyncio.run(exercise())


def test_refresh_stages_a_new_generation_while_queries_keep_using_the_old_graph(repo, monkeypatch):
    collector(monkeypatch)

    async def exercise():
        original = await repo.initialize()
        entered, release = asyncio.Event(), asyncio.Event()

        async def staged_collection(_):
            entered.set()
            await release.wait()
            raw = raw_data()
            raw.hosts["new-target"] = {}
            return raw

        monkeypatch.setattr(resident_module, "collect", staged_collection)
        refresh = asyncio.create_task(repo.refresh())
        await entered.wait()
        assert repo.capture() is original
        assert await repo.request(lambda graph: graph is original.snapshot)
        release.set()
        replacement = await refresh
        assert replacement is repo.capture() and replacement.generation != original.generation
        assert "new-target" in replacement.snapshot.monitoring_targets
        assert "new-target" not in original.snapshot.monitoring_targets

    asyncio.run(exercise())




def test_cancelled_refresh_never_replaces_the_resident_graph(repo, monkeypatch):
    collector(monkeypatch)

    async def exercise():
        original = await repo.initialize()
        entered = asyncio.Event()

        async def collecting(_):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(resident_module, "collect", collecting)
        task = asyncio.create_task(repo.refresh())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert repo.capture() is original

    asyncio.run(exercise())




def test_resident_requests_reuse_static_objects_and_read_live_again_on_every_access(repo, monkeypatch):
    collections = collector(monkeypatch)
    queries = []
    reading = {"perf_data": "mem_total=1000;;;;"}

    async def source(self, lines):
        queries.append(lines)
        columns = next(line[9:].split() for line in lines if line.startswith("Columns: "))
        row = {"host_name": "node", "description": "Memory", "state": 0, "hard_state": 0,
               "plugin_output": "current", "long_plugin_output": "", "last_check": 100,
               "next_check": 0, "last_state_change": 0, "acknowledged": 0,
               "scheduled_downtime_depth": 0, **reading}
        return [[row[c] for c in columns]]

    monkeypatch.setattr(type(repo.reader), "_request", source)

    async def exercise():
        resident = await repo.initialize()
        before = as_tree(resident.snapshot)

        def consume(graph):
            assert graph is resident.snapshot
            host = next(iter(graph.hosts.values()))
            first = host.hardware.memory.mem_total
            reading["perf_data"] = "mem_total=2000;;;;"
            return first, host.hardware.memory.mem_total

        assert await repo.request(consume) == (1000, 2000)
        assert await repo.request(lambda graph: next(iter(graph.hosts.values())).hardware.memory.mem_total) == 2000
        assert as_tree(repo.snapshot) == before

    asyncio.run(exercise())
    assert len(collections) == 1 and len(queries) == 3


def test_repository_factory_reuses_operator_transport_settings():
    settings = SimpleNamespace(livestatus_socket="/operator/socket", query_timeout_seconds=10,
                               max_concurrent_queries=3)
    repo = build_repository(settings)
    assert not repo.ready
    assert (repo.reader.socket_path, repo.reader.timeout_seconds, repo.reader.max_concurrent) == ("/operator/socket", 10, 3)


@pytest.mark.parametrize("source_failure", [False, True])
def test_actual_telegram_startup_awaits_resident_topology_before_agent_initialization(repo, monkeypatch, source_failure):
    """Execute the actual startup callback with unrelated dependencies isolated."""
    calls = collector(monkeypatch, fault=RuntimeError("startup socket failed") if source_failure else None)
    events = []

    def async_step(name, must_be_ready=False):
        async def step(*args):
            if must_be_ready:
                assert repo.ready
            events.append(name)
        return step

    path = Path(__file__).parents[1] / "nerdush/telegram/app.py"
    tree = ast.parse(path.read_text())
    schedule = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "schedule_poll")
    app_builder = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "build_telegram_application")
    callback = next(n for n in app_builder.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "post_init")
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), schedule, callback], type_ignores=[])
    disabled = SimpleNamespace(enabled=False)
    settings = SimpleNamespace(topology=SimpleNamespace(host_card_refresh_seconds=30, discovery_schedule_enabled=False),
                               agent=SimpleNamespace(persistence=disabled,
                                                     topology2_query=SimpleNamespace(
                                                         static_ttl_seconds=900,
                                                                                                          refresh_ahead_ratio=0.8,
                                                         refresh_min_delay_seconds=1,
                                                     ),
                                                     context_broker=SimpleNamespace(
                                                         collector_sources=SimpleNamespace(checkmk=True))),
                               session_lifecycle=SimpleNamespace(retention_cleanup_enabled=True, janitor_enabled=False),
                               llm=SimpleNamespace(chat_warmup=disabled, embedding_warmup=disabled))
    container = SimpleNamespace(settings=settings, topology2=repo,
                                redis=SimpleNamespace(ping=async_step("redis")),
                                agent=SimpleNamespace(initialize=async_step("agent", True)),
                                conversation_segments=SimpleNamespace(ensure_index=async_step("segments", True)))
    jobs = []

    class JobQueue:
        def get_jobs_by_name(self, name):
            return [job for job in jobs if job[1]["name"] == name]

        def run_once(self, callback, **options):
            jobs.append((callback, options))

    namespace = {
        "container": container,
        "topology_operation": __import__("nerdush.telegram.app", fromlist=["topology_operation"]).topology_operation,
        "schedule_kubernetes_refresh": __import__("nerdush.telegram.app", fromlist=["schedule_kubernetes_refresh"]).schedule_kubernetes_refresh,
        "set_commands": async_step("commands", True),
        "topology2_static_refresh_job": object(),
        "topology2_live_refresh_job": object(),
        "logger": SimpleNamespace(info=lambda *args: None),
    }
    exec(compile(ast.fix_missing_locations(module), str(path), "exec"), namespace)  # noqa: S102 - trusted callback AST
    if source_failure:
        with pytest.raises(RuntimeError, match="startup socket failed"):
            asyncio.run(namespace["post_init"](SimpleNamespace(job_queue=None)))
        assert events == ["redis"] and not repo.ready
    else:
        asyncio.run(namespace["post_init"](SimpleNamespace(job_queue=JobQueue())))
        assert events == ["redis", "agent", "commands"]
        assert repo.ready
        assert [options["name"] for _, options in jobs] == [
            "topology2-static-refresh",
        ]
        assert [options["when"] for _, options in jobs] == [720]
        assert jobs[0][1]["job_kwargs"] == {"misfire_grace_time": None}
    assert len(calls) == 1




def test_optional_source_failure_remains_visible_in_the_resident_graph(repo, monkeypatch):
    async def collect(_):
        raw = raw_data()
        name = raw.source_queries["services"]
        assert name not in raw.required_queries
        raw.failures[name] = "timeout"
        raw.services.clear()
        return raw

    monkeypatch.setattr(resident_module, "collect", collect)
    resident = asyncio.run(repo.initialize())
    assert repo.ready and resident.snapshot.source_failures == {
        repo.reader.catalogue.collection["services"]["query"]: "timeout",
    }
