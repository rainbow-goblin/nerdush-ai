"""Regression contracts for exact, scoped identities in the canonical graph."""
from copy import deepcopy
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
import yaml

from nerdush.topology2.class_factory import default_declaration, factory_for, from_mapping
from nerdush.topology2.identity import EntityReference
from nerdush.topology2.indexes import IndexBuildCancelled
from nerdush.topology2.merge import reindex
from nerdush.topology2.records import Snapshot
from nerdush.topology2.repository import ResidentGraph, Topology2Repository
from nerdush.topology2.schema import Declaration, SchemaError

SCHEMA = Path(__file__).parents[1] / "YAML/schema.yml"


def declaration_document():
    document = yaml.safe_load(SCHEMA.read_text())
    document["identity"].pop("context", None)
    # API types exist only in this explicit offline fixture, not production.
    document["kinds"]["FixtureObject"] = {"fields": {
        name: {"type": "str"} for name in
        ("cluster", "uid", "name", "namespace", "host_ref", "placement", "observed_at",
         "project", "organization", "domain", "ip")}}
    document["kinds"]["Snapshot"]["fields"]["objects"] = {"type": "map[str -> FixtureObject]", "default": {}}
    document["indexing"]["scopes"].append("objects")
    document["identity"]["entities"]["objects"] = {
        "key": ["uid"], "scope": {"cluster": "cluster"}, "stability": "native",
        "locators": {"name": {"fields": ["name"], "normalize": "exact"},
                     "namespace": {"fields": ["namespace"], "normalize": "exact"}}}
    return document


def graph(objects, *, generation="g1", document=None):
    declaration = Declaration(document or declaration_document())
    factory = factory_for(declaration)
    snapshot = from_mapping(factory.classes["Snapshot"], {"objects": objects})
    reindex(snapshot, declaration, generation=generation)
    return snapshot, declaration


def repository(snapshot, declaration, generation="g1"):
    result = Topology2Repository(SimpleNamespace(catalogue=SimpleNamespace(declaration=declaration)))
    result._resident = ResidentGraph(snapshot, generation, "observed")
    return result


def test_component_types_boundaries_unicode_and_versioned_round_trip():
    values = ["7", 7, True, "a:b|c.d", "кластер/א", "a\u0000b"]
    references = [EntityReference("FixtureObject", (("cluster", "prod"),), (("uid", value),)) for value in values]
    assert len(set(references)) == len(values)
    assert all(EntityReference.parse(ref.token) == ref for ref in references)
    assert references[0] != EntityReference("FixtureObject", (("cluster", "other"),), (("uid", "7"),))
    assert EntityReference("FixtureObject", (("b", 2), ("a", 1)), (("uid", "x"),)) == EntityReference(
        "FixtureObject", (("a", 1), ("b", 2)), (("uid", "x"),))


@pytest.mark.parametrize("change", [
    {"version": 2}, {"version": True}, {"extra": "ignored?"}, {"key": {}},
    {"key": {"uid": None}}, {"scope": []}, {"generation": ""}, {"kind": ""},
])
def test_malformed_exact_references_are_rejected(change):
    value = {"version": 1, "kind": "FixtureObject", "scope": {}, "key": {"uid": "x"}}
    with pytest.raises(ValueError):
        EntityReference.from_dict({**value, **change})


def test_same_names_are_scoped_and_namespace_filters_intersect():
    snapshot, _ = graph({
        "a": {"cluster": "one", "uid": "A", "name": "worker", "namespace": "ns1"},
        "b": {"cluster": "two", "uid": "B", "name": "worker", "namespace": "ns1"},
        "c": {"cluster": "one", "uid": "C", "name": "worker", "namespace": "ns2"},
    })
    index = snapshot.indexes.entities
    assert len(index.lookup("worker", kind="FixtureObject")) == 3
    assert len(index.lookup("worker", kind="FixtureObject", scope={"cluster": "one"})) == 2
    assert index.lookup({"name": "worker", "namespace": "ns2"}, kind="FixtureObject", scope={"cluster": "one"}) == [("objects", 2)]
    assert index.lookup("WORKER", kind="FixtureObject") == []
    assert index.lookup("worker", kind="Host", namespace="reference") == []
    assert "worker" not in snapshot.by_reference


def test_native_uid_remains_exact_and_duplicate_ids_do_not_merge_records():
    snapshot, _ = graph({
        "a": {"cluster": "one", "uid": "UID", "name": "first"},
        "b": {"cluster": "one", "uid": "UID", "name": "second"},
        "c": {"cluster": "one", "uid": "uid", "name": "third"},
    })
    index = snapshot.indexes.entities
    reference = index.by_address[("objects", 0)]
    assert len(index.lookup(reference)) == 2
    assert len(snapshot.objects) == 3
    assert index.lookup(index.by_address[("objects", 2)]) == [("objects", 2)]
    assert index.lookup(reference, kind="Host") == []


def test_native_references_survive_rename_and_generation_but_recreated_objects_do_not():
    first, _ = graph({"slot": {"cluster": "one", "uid": "old", "name": "worker"}})
    reference = first.indexes.entities.by_address[("objects", 0)]
    renamed, _ = graph({"slot": {"cluster": "one", "uid": "old", "name": "renamed"}}, generation="g2")
    recreated, _ = graph({"slot": {"cluster": "one", "uid": "new", "name": "worker"}}, generation="g2")
    assert renamed.indexes.entities.lookup(reference) == [("objects", 0)]
    assert recreated.indexes.entities.lookup(reference) == []


def test_project_scopes_separate_overlapping_ips_and_org_domain_changes_are_not_identity():
    document = declaration_document()
    rule = document["identity"]["entities"]["objects"]
    rule["scope"] = {"project": "project"}
    rule["locators"]["ip"] = {"fields": ["ip"], "normalize": "ip"}
    objects = {str(i): {"project": project, "uid": "same-native-id", "name": "worker",
                       "ip": "10.0.0.1", "organization": "org-a", "domain": domain}
               for i, (project, domain) in enumerate([("project-a", "a.example"), ("project-b", "b.example")])}
    first, _ = graph(objects, document=document)
    index = first.indexes.entities
    assert len(index.lookup("10.0.0.1", kind="FixtureObject", namespace="ip")) == 2
    assert index.lookup("10.0.0.1", kind="FixtureObject", namespace="ip", scope={"project": "project-a"}) == [("objects", 0)]
    reference = index.by_address[("objects", 0)]
    objects["0"].update(organization="org-b", domain="renamed.example", name="renamed")
    second, _ = graph(objects, generation="g2", document=document)
    assert second.indexes.entities.lookup(reference) == [("objects", 0)]


def test_add_remove_and_replace_workers_drops_old_postings_without_changing_pinned_readers():
    first, _ = graph({"old-slot": {"cluster": "one", "uid": "old", "name": "worker"}})
    old = first.indexes.entities.by_address[("objects", 0)]
    second, _ = graph({"new-slot": {"cluster": "one", "uid": "new", "name": "worker"},
                       "added": {"cluster": "one", "uid": "added", "name": "extra"}}, generation="g2")
    assert second.indexes.entities.lookup(old) == []
    assert len(second.indexes.entities.lookup("worker", kind="FixtureObject")) == 1
    assert len(second.indexes.entities.lookup("extra", kind="FixtureObject")) == 1
    assert first.indexes.entities.lookup(old) == [("objects", 0)]


def test_missing_native_id_keeps_a_generation_bounded_record_and_reindex_preserves_it():
    snapshot, declaration = graph({"slot": {"cluster": "one", "name": "worker"}})
    reference = snapshot.indexes.entities.by_address[("objects", 0)]
    assert reference.generation == "g1"
    reindex(snapshot, declaration)
    assert snapshot.indexes.entities.lookup(reference) == [("objects", 0)]
    replacement, _ = graph({"slot": {"cluster": "one", "name": "worker"}}, generation="g2")
    assert replacement.indexes.entities.lookup(reference) == []


@pytest.mark.parametrize("placement", ["physical", "virtual", "cloud", "mixed", "unknown"])
@pytest.mark.asyncio
async def test_node_identity_is_independent_of_host_binding_placement_and_roles(placement):
    first, declaration = graph({"slot": {"cluster": "one", "uid": "same", "name": "worker", "placement": placement}})
    result = await repository(first, declaration).resolve_entity_identity("worker", kind="FixtureObject")
    assert result["status"] == "verified"
    assert "locators" not in result  # No implicit SSH target for an API object.
    second, _ = graph({"slot": {"cluster": "one", "uid": "same", "name": "worker",
                                "host_ref": "replacement-machine", "placement": "virtual", "observed_at": "later"}}, generation="g2")
    assert second.indexes.entities.lookup(result["reference"]) == [("objects", 0)]
    assert first.objects["slot"].host_ref is None
    assert second.objects["slot"].host_ref == "replacement-machine"


@pytest.mark.asyncio
async def test_root_without_host_and_existing_host_interface_views_share_canonical_records():
    asset = "asset:sha256:" + "1" * 64
    snapshot = from_mapping(Snapshot, {"hosts": {asset: {
        "asset": asset, "name": "worker", "aliases": ["WORKER.example"], "identity_anchor": "serial",
        "platform": "linux", "machine_type": "virtual", "device_type": "server", "criticality": "normal",
        "network": {"interfaces": {"eth0": {"name": "eth0", "kind": "physical"}}}}},
        "subnets": {"lab": {"network_id": "lab", "name": "lab", "cidr": "192.0.2.0/24", "declaration": "configured"}}})
    reindex(snapshot, generation="g1")
    repo = repository(snapshot, default_declaration())
    assert repo.resolve_reference("WORKER.EXAMPLE.") == [asset]
    assert (await repo.resolve_host_identity("worker"))["asset_id"] == asset
    result = await repo.resolve_entity_identity("eth0", kind="Interface", scope={"host_asset": asset})
    assert result["status"] == "verified"
    refs = snapshot.indexes.entities.tokens_for(snapshot.hosts[asset].network.interfaces["eth0"])
    assert refs == [result["reference"]]
    assert (await repo.resolve_entity_identity("lab", kind="Subnet"))["status"] == "verified"


@pytest.mark.parametrize("mutation", ["field", "scope", "normalization", "collection", "host_context"])
def test_invalid_identity_declarations_fail_before_graph_publication(mutation):
    document = declaration_document()
    rule = document["identity"]["entities"]["objects"]
    if mutation == "field":
        rule["key"] = ["fabricated"]
    elif mutation == "scope":
        document["identity"]["entities"]["no_such_path"] = deepcopy(rule)
    elif mutation == "normalization":
        rule["locators"]["name"]["normalize"] = "guess"
    elif mutation == "collection":
        rule["key"] = ["cluster.fabricated"]
    else:
        rule["scope"] = {"host": "host.asset"}
    with pytest.raises(SchemaError):
        Declaration(document)


def test_cancellation_preserves_published_bundle_and_reference_postings():
    snapshot, declaration = graph({"slot": {"cluster": "one", "uid": "uid", "name": "worker"}})
    previous, references = snapshot.indexes, snapshot.by_reference
    cancel = Event()
    cancel.set()
    with pytest.raises(IndexBuildCancelled):
        reindex(snapshot, declaration, cancel=cancel)
    assert snapshot.indexes is previous and snapshot.by_reference is references


@pytest.mark.asyncio
async def test_repository_can_publish_and_resolve_a_real_root_without_hosts(monkeypatch):
    from unittest.mock import AsyncMock
    from nerdush.topology2.catalogue import default_catalogue
    from nerdush.topology2.livestatus import build_reader
    from nerdush.topology2 import discovery_enrichment
    monkeypatch.setattr(discovery_enrichment, "enrich_cached", AsyncMock())
    network = SimpleNamespace(id="lab", name="lab", cidr="192.0.2.0/24", dns_domains=[], dns_servers=[])
    discovery = SimpleNamespace(settings=SimpleNamespace(networks=[network], nmap_dns_servers=[]))
    reader = build_reader("/unused", default_catalogue(), timeout_seconds=1)
    repo = Topology2Repository(reader, check_mk_enabled=False, network_discovery=discovery)
    resident = await repo.initialize()
    assert repo.ready and not resident.snapshot.hosts
    result = await repo.resolve_entity_identity("lab", kind="Subnet")
    assert result["status"] == "verified"
    assert result["identity"]["generation"] == resident.generation
