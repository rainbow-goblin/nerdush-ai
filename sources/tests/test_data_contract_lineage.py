"""Public schema roles, compatibility and source lineage across infrastructure domains."""
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from nerdush.presentation.answer import render_answer
from nerdush.prompts import load_prompt_file, render_prompt
from nerdush.telegram.paging import _compact_grid
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.cypher_graph import GraphSchema, GraphView
from nerdush.topology2.merge import reindex
from nerdush.topology2.query_common import WorkBudget
from nerdush.topology2.query_language import execute
from nerdush.topology2.query_schema import QuerySchema
from nerdush.topology2.records import Cpu
from nerdush.topology2.schema import Declaration, SchemaError

from test_graph_enrichment_provenance import (
    CAPTURED, engine, origins, settings as settings, snapshot as snapshot,
)
from test_topology2_semantic import semantic_graph

ROOT = Path(__file__).parents[1]


def test_every_published_field_has_a_description_and_catalogue_retains_it():
    schema = QuerySchema(default_catalogue())
    catalogue = GraphSchema(schema).catalogue()
    for kind, definition in schema.kinds.items():
        for name, spec in definition["fields"].items():
            assert spec.get("description"), (kind, name)
            assert spec["description"].strip().replace("\n", " ") in catalogue
    assert "Remote mounts keyed by local mount path" in catalogue
    assert "entry key=" in catalogue


@pytest.mark.parametrize("value", [{"instruction": "misparsed"}, 42, True, ["valid", {"bad": "mapping"}]])
def test_prompt_text_shape_is_checked_before_model_delivery(value):
    with pytest.raises(ValueError, match="Prompt text"):
        render_prompt({"title": "Example", "sections": [{"bullets": value}]})


def test_all_shipped_prompts_render_as_text():
    for path in (ROOT / "YAML/prompts").rglob("*.yml"):
        if "prompt" in yaml.safe_load(path.read_text()):
            assert load_prompt_file(path)


@pytest.mark.parametrize("target,kind", [("missing", "str"), ("source", "int"), (["source"], "str")])
def test_field_alias_cannot_invent_a_target_or_change_its_type(target, kind):
    document = yaml.safe_load((ROOT / "YAML/schema.yml").read_text())
    document["query_aliases"]["Mount"]["invalid_alias"] = {"type": kind, "alias_of": target}
    with pytest.raises(SchemaError):
        Declaration(document)


def test_all_populated_owner_scoped_aliases_return_the_original_value(settings):
    snapshot = semantic_graph()
    next(host for host in snapshot.hosts.values() if host.name == "pve1").hardware.cpu = Cpu(model="Measured CPU", vcpus=4)
    reindex(snapshot)
    budget = WorkBudget(settings.agent.topology2_query)
    schema = GraphSchema(QuerySchema(default_catalogue()))
    graph = GraphView(snapshot, schema, budget)
    tested = set()
    for kind, fields in default_catalogue().declaration.query_aliases.items():
        aliases = {name: spec["alias_of"] for name, spec in fields.items() if "alias_of" in spec}
        if not aliases:
            continue
        for node in graph.scan(kind):
            for alias, target in aliases.items():
                assert graph.property(node, alias) == graph.property(node, target)
                tested.add(kind)
    assert {"Mount", "Cpu", "SemanticHost", "SemanticNfsMount", "SemanticPlacement",
            "SemanticDependency", "SemanticLink", "SemanticGpu", "SemanticNfsExport"} <= tested
    # The private legacy executor compiles the same aliases, including virtual keys.
    result = execute(snapshot, "GET hosts.storage.mounts\nColumns: local_mount_path remote_path",
                     QuerySchema(default_catalogue()), settings.agent.topology2_query)
    assert {tuple(row.values()) for row in result["rows"]} == {
        ("/cpb", "/cpbclouds/cpb"),
    }


@pytest.mark.parametrize("label,field,path", [
    ("SemanticHost", "cpu_model", "hardware.cpu.model"),
    ("SemanticHost", "usable_memory_bytes", "hardware.memory.usable_bytes"),
    ("SemanticNfsMount", "remote_path", "storage.mounts./cpb.source_path"),
    ("SemanticNfsExport", "export_path", "services.NFS export /cpbclouds/agplenus.checkmk_description"),
    ("SemanticStorageFact", "storage_name", "services.Storage Pool rpool.checkmk_description"),
    ("SemanticGpu", "model", "hardware.gpus.0000:01:00.0.model"),
    ("SemanticPlacement", "hypervisor_host", "checkmk_parents"),
    ("SemanticDependency", "monitoring_hops", "checkmk_parents"),
    ("SemanticLink", "reported_remote_port", "hardware.ports.tap101i0.lldp_neighbors"),
    ("SemanticSubnetAttachment", "cidr", "checkmk_address"),
])
async def test_derived_cells_keep_original_observation_times(settings, label, field, path):
    snapshot = semantic_graph()
    pve = next(host for host in snapshot.hosts.values() if host.name == "pve1")
    pve.hardware.cpu = Cpu(model="Measured CPU", vcpus=4)
    # Inventory provenance is the existing canonical observation contract.
    snapshot.inventory_origins = {(host.name, ""): {path: {
        "source": "ansible_facts", "observed_at": CAPTURED,
        "attempted_at": CAPTURED, "state": "ok",
    }} for host in snapshot.hosts.values()}
    reindex(snapshot)
    service = engine(settings, snapshot)
    preview = await service.query(f"MATCH (n:{label}) RETURN n.{field} AS value", scope="provenance")
    result = service.result(preview["result_ref"], scope="provenance")
    measured = [origin for index in range(len(result["rows"])) for origin in origins(result, index, "value")
                if origin.source == "ansible_facts"]
    assert measured, (label, result)
    assert {origin.source_observed_at for origin in measured} == {CAPTURED}
    service.graph.release("provenance")


async def test_source_contribution_alias_preserves_source_specific_lineage(settings, snapshot):
    service = engine(settings, snapshot)
    preview = await service.query("MATCH (h:Host)-[:HAS_SOURCE]->(s:SourceEvidence) "
        "WHERE s.key='ansible_facts' RETURN s.contribution.hardware.memory.usable_bytes AS ram", scope="provenance")
    result = service.result(preview["result_ref"], scope="provenance")
    assert result["rows"][0]["ram"] == 1073741824
    assert {origin.source for origin in origins(result, 0, "ram")} == {"ansible_facts"}


def test_legacy_collection_traversal_alias_preserves_rows_and_lineage(settings, snapshot):
    schema = QuerySchema(default_catalogue())
    limits = settings.agent.topology2_query
    original = execute(snapshot, "GET hosts.sources.patch.hardware.memory\nColumns: usable_bytes", schema, limits)
    aliased = execute(snapshot, "GET hosts.sources.contribution.hardware.memory\nColumns: usable_bytes", schema, limits)
    assert original["rows"]
    assert aliased == original


async def test_derived_dimensions_do_not_borrow_sibling_measurement_origins(settings):
    snapshot = semantic_graph()
    pve = next(host for host in snapshot.hosts.values() if host.name == "pve1")
    pve.hardware.cpu = Cpu(model="Measured CPU", vcpus=4)
    snapshot.inventory_origins = {("pve1", ""): {
        "hardware.cpu.model": {"source": "ansible_facts", "observed_at": CAPTURED,
            "attempted_at": CAPTURED, "state": "ok"},
        "hardware.memory.usable_bytes": {"source": "snmp", "observed_at": CAPTURED,
            "attempted_at": CAPTURED, "state": "ok"},
    }}
    reindex(snapshot)
    service = engine(settings, snapshot)
    preview = await service.query("MATCH (n:SemanticHost) WHERE n.host='pve1' "
        "RETURN n.cpu_model AS cpu, n.usable_memory_bytes AS ram", scope="provenance")
    assert "result_ref" in preview, repr(preview)
    result = service.result(preview["result_ref"], scope="provenance")
    assert {origin.source for origin in origins(result, 0, "cpu")} == {"ansible_facts"}
    assert {origin.source for origin in origins(result, 0, "ram")} == {"snmp"}


def test_hidden_details_cannot_add_visible_missing_value_notices(settings):
    service = engine(settings, semantic_graph())
    payload = service.graph.retain_report({"rows": [{"host": "client", "value": 7, "hidden": None}],
        "query_complete": True, "coverage": {"objects": "complete", "predicates": "complete", "fields": "partial",
            "field_counts": {"hidden": {"known": 0, "unknown": 1, "missing": 1}}}}, scope="provenance")
    draft = settings.agent.interface_standard.normalize_answer({"presentation": {
        "kind": "table", "include_rows": True, "result_refs": [payload["result_ref"]],
        "result_profiles": {payload["result_ref"]: {"profile": "custom", "reason": "Explicit disclosure visibility check",
            "columns": [{"key": "host", "label": "Host"}, {"key": "value", "label": "Value"}],
            "details": [{"key": "hidden", "label": "Hidden"}]}}}})
    rendered = render_answer(draft, service, scope="provenance", settings=settings.agent.e0.presentation,
        declaration=settings.agent.e0_declaration)
    assert "value not reported" not in rendered and "not reported in" not in rendered
    assert rendered.tables[0].detail_headers
    assert "hidden" in service.result(payload["result_ref"], scope="provenance")["rows"][0]


@pytest.mark.parametrize("values", [
    ["server:/exports/shared", "server:/exports/shared/software"],
    ["physical-rack-west-switch-uplink-port-001", "physical-rack-west-switch-uplink-port-002"],
    ["2026-10-16T00:01:02.000001+00:00", "2026-10-16T00:01:02.000002+00:00"],
])
def test_grid_compression_preserves_distinguishable_identifiers(values):
    rows = [["host", value, "/local/path"] for value in values]
    before = deepcopy(rows)
    fitted = _compact_grid(["Host", "Reference", "Local path"], rows, 24)
    assert rows == before
    assert fitted is None or len({row[1] for row in fitted[1]}) == len(set(values))
