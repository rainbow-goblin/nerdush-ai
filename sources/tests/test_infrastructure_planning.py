"""Typed dependency discovery and adapter projections keep one query meaning."""
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from nerdush.infrastructure_query.adapters import GraphAdapter, LiveAdapter
from nerdush.infrastructure_query.planning import (
    capability_paths,
    native_safe,
    parse,
    plan,
    unified_schema,
)
from nerdush.topology2.query_common import OwnerContext, QueryError
from nerdush.topology2.query_language import select_rows
from nerdush.topology2.query_schema import QuerySchema


def protocol():
    """Resolve shared enums just as the runtime standard loader does."""
    document = yaml.safe_load((Path(__file__).parents[1] / "standards/query.yml").read_text())
    document["enums"]["requested_freshness"] = ["auto", "snapshot", "live"]
    return document


def limits():
    """Supply explicit work settings for small deterministic source examples."""
    return SimpleNamespace(max_query_bytes=65536, max_depth=32, max_expression_nodes=256,
                           max_graph_objects=200000, max_rows=10000, timeout_seconds=45,
                           regex_timeout_seconds=.05)


def graph_schema():
    """Keep types static even when the eventual data selection is empty."""
    kinds = {
        "Snapshot": {"fields": {"hosts": {"type": "map[str -> Host]"}}},
        "Host": {"fields": {"asset": {"type": "str"}, "name": {"type": "str"},
                             "hardware": {"type": "Hardware"}, "pools": {"type": "list[Pool]"}}},
        "Hardware": {"fields": {"ram": {"type": "int"}}},
        "Pool": {"fields": {"name": {"type": "str"}, "health": {"type": "str"},
                             "size": {"type": "int"}}},
    }
    return QuerySchema(SimpleNamespace(declaration=SimpleNamespace(kinds=kinds)))


def test_extensions_are_yaml_framing_and_native_stack_is_preserved():
    request = parse("GET hosts\nColumns: name\nFilter: name = node2\nFilter: name = node3\n"
                    "Or: 2\nNegate:\nFreshness: live\nHost: node2\nTimeRange: today", 65536,
                    protocol(), "auto")
    assert request.host == "node2" and request.time_range == "today"
    assert request.query.endswith("Or: 2\nNegate:")
    assert request.freshness == "live"
    with pytest.raises(QueryError, match="duplicate_header"):
        parse("GET hosts\nFreshness: auto\nFreshness: live", 65536, protocol(), "auto")


def test_result_combination_and_schema_scope_parse_without_native_header_pollution():
    request = parse("GET result\nResultRef: previous\nCombine: inner result:other\n"
                    "On: name=hostname, asset=asset_id\nColumns: left.name", 65536, protocol(), "auto")
    assert request.combine == {"how": "inner", "result_ref": "result:other",
                               "on": [{"left": "name", "right": "hostname"},
                                      {"left": "asset", "right": "asset_id"}]}
    assert request.query == "GET result\nColumns: left.name"
    assert parse("GET schema hosts.pools", 65536, protocol(), "auto").schema_scope == "hosts.pools"
    with pytest.raises(QueryError, match="scalar_field_paths"):
        parse("GET result\nResultRef: a\nCombine: inner b\nOn: len(name)=name", 65536, protocol(), "auto")


def test_compiler_extracts_actual_paths_from_aliases_and_quoted_function_arguments():
    schema, kind = unified_schema(graph_schema(), "hosts", [{"state": {"type": "int"}}])
    compiled = plan("GET hosts\nColumns: name, hardware.ram / 1024 AS ram, "
                    'perf("literal.state", "ram,state") AS quoted\n'
                    "Filter: ram > 1\nFilter: state = 2\nAnd: 2", schema, kind, limits())
    assert set(compiled.dependencies) == {"name", "hardware.ram", "state"}


def test_collection_predicates_fetch_parent_branch_and_preserve_correlations():
    schema, kind = unified_schema(graph_schema(), "hosts", [])
    compiled = plan('GET hosts\nColumns: count_where(pools, "health = ONLINE") AS online',
                    schema, kind, limits())
    assert compiled.dependencies == ("pools",)
    row = {"name": "node2", "pools": [{"name": "dpool", "health": "ONLINE"},
                                       {"name": "old", "health": "FAULTED"}]}
    output = select_rows([(row, OwnerContext(row, record=row))], [], compiled.schema, kind,
                         compiled.budget, plan=compiled.compiled)
    assert output["rows"] == [{"online": 1}]


def test_collection_owner_predicates_project_root_fields_in_the_correct_scope():
    schema, kind = unified_schema(graph_schema(), "hosts", [])
    compiled = plan('GET hosts\nColumns: count_where(pools, "parent.name = node2") AS owned',
                    schema, kind, limits())
    assert compiled.dependencies == ("name", "pools")
    row = {"name": "node2", "pools": [{"name": "tank", "health": "ONLINE"}]}
    output = select_rows([(row, OwnerContext(row, record=row))], [], compiled.schema, kind,
                         compiled.budget, plan=compiled.compiled)
    assert output["rows"] == [{"owned": 1}]


def test_declared_dynamic_nested_fields_validate_even_on_empty_sources():
    schema, kind = unified_schema(graph_schema(), "services", [{"name": {"type": "str"},
                                    "hardware.cpu.model": {"type": "str"}}])
    compiled = plan("GET services\nColumns: hardware.cpu.model AS model", schema, kind, limits())
    assert compiled.dependencies == ("hardware.cpu.model",)
    with pytest.raises(QueryError, match="unknown_static_field"):
        plan("GET services\nColumns: hardware.cpu.unknown", schema, kind, limits())


def test_empty_sources_do_not_hide_invalid_typed_functions_or_arithmetic():
    schema, kind = unified_schema(graph_schema(), "hosts", [])
    for clause, diagnostic in (("Columns: len(hardware.ram)", "len_requires_collection"),
                                ("Columns: name + 1", "arithmetic_requires_numbers"),
                                ("Stats: sum name", "statistic_requires_numbers"),
                                ('Columns: sum_where(pools, "health = ONLINE", "name")',
                                 "collection_sum_requires_numbers")):
        with pytest.raises(QueryError, match=diagnostic):
            plan("GET hosts\n" + clause, schema, kind, limits())


def test_static_collection_key_is_data_not_final_row_lineage_index():
    schema, kind = unified_schema(graph_schema(), "hosts", [])
    compiled = plan("GET hosts\nColumns: key", schema, kind, limits())
    row = {"key": "asset:2", "name": "node2"}
    output = select_rows([(row, OwnerContext(row, 7, record=row))], [], compiled.schema, kind,
                         compiled.budget, plan=compiled.compiled)
    assert output["rows"] == [{"key": "asset:2"}]


def test_flat_source_descendants_reconstruct_requested_declared_branch():
    description = {"hardware.cpu.model": {"type": "str"}, "hardware.memory.usable_bytes": {"type": "int"},
                   "storage.zfs.name": {"type": "str"}}
    assert capability_paths(description, ("hardware",)) == ("hardware.cpu.model", "hardware.memory.usable_bytes")
    assert capability_paths(description, ("hardware.cpu.unknown",)) == ()


def test_native_delegation_keeps_filter_stats_but_rejects_extended_semantics():
    declarations = {"state": {"type": "int"}, "name": {"type": "str"}}
    text = "GET services\nFilter: state = 2\nStats: state = 2"
    assert native_safe(parse(text, 65536, protocol(), "auto"), declarations, protocol())
    for extra in ("Columns: name AS node", "StatsGroupBy: state", "Limit: 1", 'Filter: name = "node2"'):
        assert not native_safe(parse("GET services\n" + extra, 65536, protocol(), "auto"),
                               declarations, protocol())


@pytest.mark.asyncio
async def test_graph_adapter_restores_nested_paths_and_owning_host_after_materializing():
    class Graph:
        schema = graph_schema()

        async def query(self, request, **kwargs):
            self.query_text = request["query"]
            return {"result_ref": "resident:1", "rows": []}

        def result(self, ref, *, scope):
            assert ref == "resident:1" and scope == "turn"
            return {"rows": [{"source_field_0": "dpool", "source_field_1": 512,
                               "source_field_2": 0, "source_field_3": "node2",
                               "source_field_4": "asset:2"}], "source": "topology",
                    "query_complete": True}

    graph = Graph()
    adapter = GraphAdapter(graph)
    assert (await adapter.describe("hosts.pools"))["host.hardware.ram"]["type"] == "int"
    output = await adapter.read("hosts.pools", ("name", "host.hardware.ram"), scope="turn")
    assert output["rows"][0]["host"]["hardware"]["ram"] == 512
    assert output["_contexts"][0].host["name"] == "node2"
    assert output["_contexts"][0].key == 0
    assert "Columns: name AS source_field_0" in graph.query_text


@pytest.mark.asyncio
async def test_live_adapter_discovers_types_narrows_identity_and_keeps_last_check():
    class Live:
        def __init__(self):
            self.calls = []

        async def query(self, query):
            self.calls.append(query)
            if query.startswith("GET columns"):
                return {"rows": [{"name": "name", "type": "string"},
                                 {"name": "state", "type": "int"},
                                 {"name": "last_check", "type": "time"}]}
            return {"rows": [{"name": "node.2", "state": 2, "last_check": 123}],
                    "source": "livestatus", "query_complete": True}

    live = Live()
    adapter = LiveAdapter(live, protocol())
    assert (await adapter.describe("hosts"))["name"]["type"] == "str"
    output = await adapter.read("hosts", ("state",), identities=[{"name": "node.2"}], scope="turn")
    assert "Columns: state last_check name" in live.calls[-1]
    assert live.calls[-1].endswith(r"Filter: name ~ ^(?:node\.2)$")
    assert output["rows"][0]["last_check"] == 123
    assert len([call for call in live.calls if call.startswith("GET columns")]) == 1
