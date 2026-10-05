"""Query bindings belong to queries.yml; response types and validity belong to schema.yml."""

import ast
import asyncio
import re
from copy import deepcopy
from pathlib import Path

import pytest
import yaml
from nerdush.topology2.build import build, collect
from nerdush.topology2.catalogue import compile_catalogue, default_catalogue
from nerdush.topology2.dump import as_tree
from nerdush.topology2.live import HostLive, LiveUnavailable
from nerdush.topology2.livestatus import build_reader
from nerdush.topology2.model import Snapshot
from nerdush.topology2.records import Host, Service
from nerdush.topology2.schema import Declaration, SchemaError

CONFIG = Path(__file__).parents[1] / "topology_spec"
ASSET = "asset:sha256:" + "0" * 64


@pytest.fixture
def documents():
    """Provide independently editable declarations, exactly as configuration authors see them."""
    return (yaml.safe_load((CONFIG / "queries.yml").read_text()),
            yaml.safe_load((CONFIG / "schema.yml").read_text()))


def snapshot():
    """Build regular static records without triggering a source collection."""
    return Snapshot(hosts={ASSET: Host(
        asset=ASSET, name="node", identity_anchor="product_uuid", platform="linux",
        machine_type="physical", criticality="unknown", services={"Memory": Service(
            kind="check_mk-memory", source="livestatus:services:node:Memory",
            checkmk_host_name="node", checkmk_description="Memory",
        )},
    )})


def responding(monkeypatch, reader, extra=None, duplicate=False):
    """Replace only the transport, leaving compiled query selection and response validation intact."""
    calls = []

    async def query(self, lines):
        calls.append(lines)
        columns = next(v[9:].split() for v in lines if v.startswith("Columns: "))
        row = {"name": "node", "host_name": "node", "description": "Memory", "state": 1,
               "plugin_output": "fresh", "long_plugin_output": "", "perf_data": "",
               "hard_state": 1, "last_check": 100, "next_check": 200, "last_state_change": 50,
               "acknowledged": 0, "scheduled_downtime_depth": 0, **(extra or {})}
        result = [[row[c] for c in columns]]
        return result * 2 if duplicate else result

    monkeypatch.setattr(type(reader), "_request", query)
    return calls


def test_new_live_field_requires_only_query_and_schema_declarations(documents, monkeypatch):
    query_doc, schema_doc = documents
    query_doc["queries"]["service_live"]["columns"].append("execution_time")
    query_doc["live"]["service"]["fields"]["check_latency"] = {"column": "execution_time"}
    schema_doc["kinds"]["ServiceLive"]["fields"]["check_latency"] = {"type": "float", "range": [0, None]}
    reader = build_reader("/unused", query_doc, declaration=Declaration(schema_doc))
    calls = responding(monkeypatch, reader, {"execution_time": 0.125})
    graph = snapshot()
    before = as_tree(graph)

    def consumer(current):
        service = current.hosts[ASSET].services["Memory"]
        return service.check_latency, service.plugin_output, service.live.check_latency

    assert asyncio.run(graph.request(reader, consumer)) == (0.125, "fresh", 0.125)
    assert len(calls) == 3
    assert as_tree(graph) == before


def test_live_query_names_and_binding_names_are_not_hardcoded(documents, monkeypatch):
    query_doc, schema_doc = documents
    query_doc["queries"]["latest_service_result"] = query_doc["queries"].pop("service_live")
    query_doc["live"]["latest_check"] = query_doc["live"].pop("service")
    query_doc["live"]["latest_check"]["query"] = "latest_service_result"
    reader = build_reader("/unused", query_doc, declaration=Declaration(schema_doc))
    calls = responding(monkeypatch, reader)
    assert asyncio.run(snapshot().request(reader, lambda g: g.hosts[ASSET].services["Memory"].plugin_output)) == "fresh"
    assert len(calls) == 1


@pytest.mark.parametrize("binding", ["host", "service"])
def test_live_declarations_cannot_enable_cached_reads(documents, binding):
    document = deepcopy(documents[0])
    document["live"][binding]["fresh"] = False
    with pytest.raises(ValueError, match="freshness"):
        compile_catalogue(document)


def test_response_ranges_are_enforced_from_schema_not_python(documents, monkeypatch):
    query_doc, schema_doc = documents
    schema_doc["kinds"]["HostLive"]["fields"]["state"]["range"] = [0, 0]
    reader = build_reader("/unused", query_doc, declaration=Declaration(schema_doc))
    responding(monkeypatch, reader)
    with pytest.raises(LiveUnavailable, match="outside"):
        asyncio.run(snapshot().request(reader, lambda g: g.hosts[ASSET].state))


def test_response_class_identity_is_stable_across_readers(documents, monkeypatch):
    query_doc, _ = documents
    reader = build_reader("/unused", query_doc)
    responding(monkeypatch, reader)
    assert isinstance(asyncio.run(snapshot().request(reader, lambda g: g.hosts[ASSET].live)), HostLive)


def test_static_collection_query_names_are_declarative(documents, monkeypatch):
    query_doc, _ = documents
    renames = {"all_hosts": "bulk_host_rows", "all_inventory": "bulk_inventory_rows", "all_services": "bulk_service_rows"}
    for old, new in renames.items():
        query_doc["queries"][new] = query_doc["queries"].pop(old)
    for spec in [*query_doc["collection"].values(), *query_doc["paths"].values()]:
        spec["query"] = renames.get(spec["query"], spec["query"])
    reader = build_reader("/unused", query_doc)
    calls = []

    async def run(self, name, **kwargs):
        calls.append(name)
        role = next(role for role, spec in reader.catalogue.collection.items() if spec["query"] == name)
        if role == "hosts":
            return [{"name": "node", "labels": {"cmk/os_family": "linux"}}]
        if role == "services":
            return [{"host_name": "node", "description": "Memory", "check_command": "check_mk-memory"}]
        return [{"name": "node", "mk_inventory": {"Nodes": {"hardware": {"Nodes": {"system": {
            "Attributes": {"Pairs": {"uuid": "00000000-0000-0000-0000-000000000001"}},
        }}}}}}]

    monkeypatch.setattr(type(reader), "run", run)
    raw = asyncio.run(collect(reader))
    assert set(calls) == set(renames.values())
    assert not raw.failures
    graph = build(raw, paths=query_doc["paths"])
    assert next(iter(graph.hosts.values())).services["Memory"].kind == "check_mk-memory"
    assert not any(r.state == "failed" for r in graph.runs.values())


def test_duplicate_live_rows_are_rejected_without_discarding_one(documents, monkeypatch):
    reader = build_reader("/unused", documents[0])
    responding(monkeypatch, reader, duplicate=True)
    with pytest.raises(LiveUnavailable, match="number"):
        asyncio.run(snapshot().request(reader, lambda g: g.hosts[ASSET].state))


@pytest.mark.parametrize("mutation", [
    lambda d: d["live"]["host"].update(query="missing_query"),
    lambda d: d["collection"]["inventory"].update(payload="missing_column"),
    lambda d: d["live"]["host"]["fields"]["state"].update(type="int"),
    lambda d: d["live"]["host"]["fields"]["state"].update(min=0),
    lambda d: d["live"]["host"]["fields"].pop("state"),
    lambda d: d["live"]["host"]["owners"]["Host"].update(name="missing_static_field"),
    lambda d: d["protocol"]["headers"].update(ResponseHeader="invalid"),
    lambda d: d["queries"]["host_live"].update(filters=["name = $name\nGET services"]),
    lambda d: d["paths"]["os"].update(query="missing_query"),
])
def test_malformed_query_or_schema_links_fail_before_transport(documents, mutation):
    document = deepcopy(documents[0])
    mutation(document)
    with pytest.raises(ValueError):
        compile_catalogue(document)


@pytest.mark.parametrize("bounds", [[3, 0], [None, None], [0, "text"], [0, float("inf")]])
def test_invalid_response_ranges_are_schema_errors(documents, bounds):
    schema_doc = deepcopy(documents[1])
    schema_doc["kinds"]["HostLive"]["fields"]["state"]["range"] = bounds
    with pytest.raises(SchemaError):
        Declaration(schema_doc)


def test_request_names_and_property_lists_are_absent_from_execution_code():
    package = Path(__file__).parents[1] / "nerdush/topology2"
    declarations = default_catalogue()
    query_names = set(declarations.queries)
    for name in ("live.py", "sources.py", "build.py", "livestatus.py"):
        tree = ast.parse((package / name).read_text())
        strings = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert not query_names.intersection(strings), name
    live_tree = ast.parse((package / "live.py").read_text())
    assert not {"state", "plugin_output", "perf_data", "last_check"}.intersection(
        n.value for n in ast.walk(live_tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    )


@pytest.mark.parametrize("change", ["unknown_field", "unknown_group", "wrong_record", "bad_regex"])
def test_description_projection_rejects_invalid_declarations_before_collection(documents, change):
    query_doc, schema_doc = documents
    spec = query_doc["paths"]["os"]["description"]
    if change == "unknown_field":
        spec["rules"][0]["fields"]["undocumented_extension"] = "value"
    elif change == "unknown_group":
        spec["rules"][0]["fields"]["version"] = "$missing_group"
    elif change == "wrong_record":
        spec["record"] = "Chassis"
    else:
        spec["rules"][0]["pattern"] = "["
    with pytest.raises((ValueError, re.error)):
        compile_catalogue(query_doc, Declaration(schema_doc))


def test_description_rules_can_be_changed_without_python_changes(documents):
    from nerdush.topology2.build import build
    from nerdush.topology2.sources import RawData

    query_doc, schema_doc = documents
    query_doc["paths"]["os"]["description"]["rules"] = [{
        "pattern": r"^VendorOS (?P<release>\d+)$", "fields": {"product": "VendorOS", "version": "$release"},
    }]
    inventory = {"Nodes": {"hardware": {"Nodes": {"system": {"Attributes": {"Pairs": {
        "uuid": "00000000-0000-0000-0000-000000000001", "product": "VendorOS 7",
    }}}}}}}
    catalogue = compile_catalogue(query_doc, Declaration(schema_doc))
    snapshot = build(RawData(hosts={"node": {"labels": {"cmk/os_family": "linux"}}},
                             inventory={"node": inventory}), catalogue=catalogue)
    host = next(iter(snapshot.hosts.values()))
    assert host.os.product == "VendorOS" and host.os.version == "7"
    assert host.os.description == "VendorOS 7"
