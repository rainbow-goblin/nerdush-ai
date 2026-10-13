"""Derived indexes must preserve full LQL semantics and pinned generations."""
import asyncio
from copy import copy, deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from nerdush.config import Topology2QuerySettings
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.merge import reindex
from nerdush.topology2.model import Snapshot
from nerdush.topology2.query_expressions import Expression
from nerdush.topology2.query_language import execute
from nerdush.topology2.query_schema import QuerySchema
from nerdush.topology2.records import Disk, Host, Memory
from nerdush.topology2.repository import ResidentGraph, Topology2Repository
from nerdush.topology2.schema import Declaration, SchemaError


@pytest.fixture
def graph():
    """Exercise duplicate identifiers, missing evidence and enclosing-owner scopes."""
    hosts = {}
    for i in range(40):
        host = Host(asset=f"asset:{i}", name=f"node{i}", identity_anchor="serial",
                    platform="linux", machine_type="physical", criticality="production",
                    aliases=(f"Alias{i}",), checkmk_address=f"192.0.2.{i+1}")
        host.hardware.memory = Memory(usable_bytes=i * 1024 if i % 3 else None)
        host.hardware.disks = {
            "sda": Disk(kind="physical", bus="sata", size_bytes=i * 100, serial="shared"),
            "dm": Disk(kind="mapper", bus=None, size_bytes=None),
        }
        hosts[host.asset] = host
    snapshot = Snapshot(hosts=hosts)
    reindex(snapshot)
    return snapshot


def run(graph, query, metrics=None):
    return execute(graph, query, QuerySchema(default_catalogue()), Topology2QuerySettings(), metrics=metrics)


@pytest.mark.parametrize("query", [
    "GET hosts\nColumns: name hardware.memory.usable_bytes\nFilter: name = node2",
    "GET hosts\nColumns: name\nFilter: aliases >= Alias2",
    "GET hosts\nColumns: name\nFilter: aliases <= aLIAS2",
    "GET hosts\nColumns: name\nFilter: aliases < Alias2",
    "GET hosts\nColumns: name\nFilter: aliases = \"\"",
    "GET hosts\nColumns: name\nFilter: name =~ NODE2",
    "GET hosts\nColumns: name\nFilter: hardware.memory.usable_bytes >= 2048\nFilter: hardware.memory.usable_bytes < 10240",
    "GET hosts\nColumns: name\nFilter: hardware.memory.usable_bytes exists\nNegate:",
    "GET hosts\nColumns: name\nFilter: hardware.memory.usable_bytes > 6000\nFilter: name = node0\nOr: 2",
    "GET hosts\nColumns: name\nFilter: hardware.memory.usable_bytes > 6000\nFilter: name = node0\nAnd: 2",
    "GET hosts\nColumns: name\nFilter: platform = linux\nFilter: machine_type = physical",
    "GET hosts.hardware.disks\nColumns: host.name key kind size_bytes\nFilter: host.name = node2\nFilter: kind = physical",
    "GET hosts.hardware.disks\nColumns: parent.parent.name key\nFilter: hardware.memory.usable_bytes > 2000",
    "GET hosts.hardware.disks\nColumns: host.name key\nFilter: bus != sata\nNegate:",
    "GET hosts.hardware.disks\nColumns: kind\nStats: sum size_bytes AS capacity\nStats: count AS devices\nFilter: host.name = node2",
    "GET hosts\nColumns: name, len(hardware.disks) AS disks\nFilter: len(hardware.disks) >= 2\nOrderBy: name desc\nLimit: 3",
    "GET hosts\nColumns: name\nFilter: name ~ node[12]$",
    "GET hosts\nColumns: name\nFilter: name contains 2",
    "GET hosts\nColumns: name\nFilter: hardware.memory.usable_bytes / 1024 > 2",
    "GET hosts.hardware.disks\nColumns: host.name key\nFilter: size_bytes >= 0\nStats: count AS disks",
])
def test_indexed_selection_equals_traversal_including_coverage(graph, query):
    fallback = copy(graph)
    fallback.indexes = None
    assert run(graph, query) == run(fallback, query)


def test_filters_and_coverage_do_not_evaluate_unselected_records(graph, monkeypatch):
    calls = []
    original = Expression.value
    def observed(self, record, owner):
        calls.append(owner.host.name if owner.host else "")
        return original(self, record, owner)
    monkeypatch.setattr(Expression, "value", observed)
    metrics = {}
    result = run(graph, "GET hosts\nColumns: name hardware.memory.usable_bytes\nFilter: name = node2", metrics)
    assert set(calls) == {"node2"}
    assert result["coverage"]["inputs"] == 40
    assert result["coverage"]["fields"]["name"]["known"] == 40
    assert metrics["predicate_evaluations"] == 0
    assert metrics["indexed_fields"] == ["hosts:name"]


def test_composites_consumed_and_unsupported_expression_uses_scope(graph):
    metrics = {}
    run(graph, "GET hosts\nColumns: name\nFilter: platform = linux\nFilter: machine_type = physical", metrics)
    assert "hosts:(platform,machine_type)" in metrics["indexed_fields"]
    run(graph, "GET hosts\nColumns: name\nFilter: len(name) > 0", metrics)
    assert metrics["access"] == "scope_index"
    assert metrics["predicate_evaluations"] == 40


def test_rebuild_removes_deleted_records_and_preserves_old_bundle(graph):
    old = graph.indexes
    del graph.hosts["asset:2"]
    del graph.hosts["asset:3"].hardware.disks["sda"]
    reindex(graph)
    assert old.scopes["hosts"].fields["name"].postings["node2"]
    assert not graph.by_reference.get("node2")
    assert len(graph.indexes.scopes["hosts.hardware.disks"].rows) == 77


@pytest.mark.parametrize("change", [
    {"scopes": ["hosts.nonexistent"]},
    {"composites": {"hosts": [["platform", "hardware.disks.kind"]]}},
    {"references": {"by_name": [{"scope": "hosts", "fields": ["hardware.disks.kind"]}]}},
])
def test_index_standard_rejects_unresolvable_declarations(change):
    document = yaml.safe_load((Path(__file__).parents[1] / "YAML/schema.yml").read_text())
    document["indexing"].update(deepcopy(change))
    with pytest.raises(SchemaError, match="indexing:"):
        Declaration(document)


@pytest.mark.asyncio
async def test_repository_rebuild_without_collection_is_atomic(graph, monkeypatch):
    repository = Topology2Repository(SimpleNamespace(catalogue=default_catalogue()))
    old = ResidentGraph(graph, "generation", "collected", "/inventory")
    repository._resident = old
    entered, proceed = asyncio.Event(), asyncio.Event()
    original = asyncio.to_thread
    async def paused(*args, **kwargs):
        entered.set()
        await proceed.wait()
        return await original(*args, **kwargs)
    monkeypatch.setattr(asyncio, "to_thread", paused)
    pending = asyncio.create_task(repository.rebuild_indexes())
    await asyncio.wait_for(entered.wait(), timeout=10)
    assert repository.capture() is old
    proceed.set()
    new = await asyncio.wait_for(pending, timeout=10)
    assert repository.capture() is new
    assert new.snapshot is not graph
    assert new.snapshot.hosts is graph.hosts
    assert new.snapshot.indexes is not graph.indexes
    assert (new.generation, new.collected_at, new.inventory_path) == ("generation", "collected", "/inventory")
    assert repository.resolve_reference("NODE2") == ["asset:2"]
    assert len(repository.resolve_reference("shared")) == 40
    references = await repository.find_host_references("Проверь Alias2 и node3")
    assert [r["asset_ids"] for r in references["references"]] == [["asset:2"], ["asset:3"]]
    def fail(*args, **kwargs):
        raise ValueError("index build failed")
    monkeypatch.setattr("nerdush.topology2.repository.reindex", fail)
    with pytest.raises(ValueError, match="index build failed"):
        await repository.rebuild_indexes()
    assert repository.capture() is new

