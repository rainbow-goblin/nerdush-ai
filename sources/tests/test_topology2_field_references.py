"""Exercise compatibility reads against real merge, query and dump boundaries."""
from copy import copy, deepcopy
from dataclasses import asdict, replace
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml

from nerdush.config import Topology2QuerySettings
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.class_factory import default_declaration
from nerdush.topology2.cypher_graph import GraphSchema, GraphView
from nerdush.topology2.cypher_parser import parse
from nerdush.topology2.cypher_runtime import Executor, Validator
from nerdush.topology2.dump import as_tree, write_graph2_dump
from nerdush.topology2.field_references import compact_storage, same_value
from nerdush.topology2.indexes import IndexBuildCancelled
from nerdush.topology2.merge import read_path, reindex
from nerdush.topology2.query_common import WorkBudget, plain
from nerdush.topology2.query_schema import QuerySchema
from nerdush.topology2.records import Host, Snapshot, RecordError, from_mapping, to_mapping
from nerdush.topology2.schema import Declaration, SchemaError


def graph(*, key="eno2", port=None, interface=None, index=1):
    common = {"name": "eno2", "kind": "physical", "snmp_index": 3,
              "mac": "00:11:22:33:44:55", "mtu": 9000, "speed_mbps": 10000,
              "lldp_neighbors": [{"system": "switch", "port": "xe-0/0/12"}]}
    owner = from_mapping(Host, {
        "asset": f"asset:sha256:{index:064x}", "name": f"node{index}",
        "platform": "linux", "identity_anchor": "serial", "machine_type": "physical",
        "criticality": "normal", "hardware": {
            "cpu": {"model": "CPU", "vcpus": 32},
            "memory": {"usable_bytes": 64, "installed_bytes": 128},
            "gpus": {"0000:01:00.0": {"model": "GPU", "vendor": "NVIDIA", "pci_address": "0000:01:00.0"}},
            "ports": {key: {**common, "driver": "mlx5_core", **(port or {})}},
        },
        "network": {"interfaces": {key: {**common, "addresses": {}, **(interface or {})}}},
        "sources": {"ansible_facts": {"patch": {
            "hardware": {"ports": {key: common}}, "network": {"interfaces": {key: {**common, "addresses": {}}}},
        }}},
    })
    return Snapshot(hosts={owner.asset: owner}), owner.asset


def query(snapshot, text):
    schema = GraphSchema(QuerySchema(default_catalogue()))
    budget = WorkBudget(Topology2QuerySettings())
    view = GraphView(snapshot, schema, budget)
    statement = parse(text, budget.limits)
    Validator(schema, {}, {}).validate(statement)
    executor = Executor(view)
    return executor.result(executor.run(statement))["rows"]


def test_one_value_remains_readable_through_both_old_paths_and_queries():
    snapshot, asset = graph()
    before = as_tree(snapshot)
    old_owner = snapshot.hosts[asset]
    reindex(snapshot)
    owner = snapshot.hosts[asset]
    port = owner.hardware.ports["eno2"]
    interface = owner.network.interfaces["eno2"]
    assert as_tree(snapshot)["root"] == before["root"]
    assert port.mtu == read_path(snapshot, asset, "hardware.ports.eno2.mtu") == interface.mtu == 9000
    assert object.__getattribute__(port, "mtu") is None
    assert port.lldp_neighbors is interface.lldp_neighbors
    assert object.__getattribute__(port, "lldp_neighbors") is None
    assert port.driver == "mlx5_core"
    assert old_owner.hardware.ports["eno2"]._storage_mask == 0
    assert owner.sources["ansible_facts"].patch.hardware.ports["eno2"]._storage_mask == 0
    assert query(snapshot, "MATCH (p:Port) WHERE p.mtu=9000 RETURN p.name AS name,p.mtu AS mtu ORDER BY mtu") == [
        {"name": "eno2", "mtu": 9000}]
    assert query(snapshot, "MATCH (p:Port) RETURN count(p) AS count,sum(p.mtu) AS mtu") == [{"count": 1, "mtu": 9000}]
    assert plain(port)["mtu"] == asdict(port)["mtu"] == 9000
    assert not any(k.startswith("_") for k in plain(port))


@pytest.mark.parametrize("field,value", [("mtu", 1500), ("speed_mbps", 1000),
                                        ("mac", "00:11:22:33:44:66"), ("description", "port-only")])
def test_fresh_conflicts_are_preserved_as_independent_values(field, value):
    snapshot, asset = graph(port={field: value})
    before = to_mapping(snapshot.hosts[asset])
    reindex(snapshot)
    owner = snapshot.hosts[asset]
    port = owner.hardware.ports["eno2"]
    assert getattr(port, field) == value
    assert object.__getattribute__(port, field) == value
    assert to_mapping(owner) == before


@pytest.mark.parametrize("field,value", [("source_context", "re1"), ("snmp_index", 99),
                                        ("name", "different"), ("kind", "vlan")])
def test_identity_context_disagreement_never_links_same_key(field, value):
    snapshot, asset = graph(interface={field: value})
    reindex(snapshot)
    assert snapshot.hosts[asset].hardware.ports["eno2"]._storage_mask == 0


def test_repeated_names_across_hosts_and_observation_keys_keep_their_owners():
    snapshot, asset = graph(key="eno2@re0", port={"source_context": "re0"}, interface={"source_context": "re0"})
    another, other_asset = graph(key="eno2@re0", interface={"mtu": 1500}, port={"mtu": 1500}, index=2)
    snapshot.hosts.update(another.hosts)
    reindex(snapshot)
    assert snapshot.hosts[asset].hardware.ports["eno2@re0"].mtu == 9000
    assert snapshot.hosts[other_asset].hardware.ports["eno2@re0"].mtu == 1500
    assert query(snapshot, "MATCH (p:Port) RETURN count(p) AS n") == [{"n": 2}]


def test_missing_fields_and_distinct_mac_or_mtu_levels_are_not_filled_from_other_objects():
    snapshot, asset = graph(port={"mtu": None, "permanent_mac": "00:11:22:33:44:99"},
                            interface={"mtu_by_family": {"inet": 1500}})
    reindex(snapshot)
    owner = snapshot.hosts[asset]
    assert owner.hardware.ports["eno2"].mtu is None
    assert owner.hardware.ports["eno2"].permanent_mac != owner.hardware.ports["eno2"].mac
    assert owner.network.interfaces["eno2"].mtu_by_family == {"inet": 1500}


def test_replacement_and_disappearance_preserve_pinned_records():
    snapshot, asset = graph()
    reindex(snapshot)
    pinned = copy(snapshot)
    old = pinned.hosts[asset]
    old_port = old.hardware.ports["eno2"]
    changed = replace(old.network.interfaces["eno2"], mtu=1500)
    snapshot.hosts = {asset: replace(old, network=replace(old.network, interfaces={"eno2": changed}))}
    reindex(snapshot)
    # Sharing storage must not replace the separately selected Port observation.
    assert snapshot.hosts[asset].hardware.ports["eno2"].mtu == 9000
    assert snapshot.hosts[asset].network.interfaces["eno2"].mtu == 1500
    assert pinned.hosts[asset].hardware.ports["eno2"] is old_port and old_port.mtu == 9000
    owner = snapshot.hosts[asset]
    snapshot.hosts = {asset: replace(owner, network=replace(owner.network, interfaces={}))}
    reindex(snapshot)
    detached = snapshot.hosts[asset].hardware.ports["eno2"]
    assert detached.mtu == 9000 and detached._storage_mask == 0


def test_replace_and_deepcopy_retain_regular_dataclass_behavior():
    snapshot, asset = graph()
    reindex(snapshot)
    port = snapshot.hosts[asset].hardware.ports["eno2"]
    updated = replace(port, mtu=1500)
    assert updated.mtu == 1500 and updated._storage_mask == 0 and port.mtu == 9000
    cloned = deepcopy(snapshot)
    copied_port = cloned.hosts[asset].hardware.ports["eno2"]
    assert to_mapping(copied_port) == to_mapping(port)
    assert copied_port._storage_target[0] is cloned.hosts[asset].network.interfaces["eno2"]


def test_changed_target_unknowns_do_not_erase_a_separately_selected_observation():
    snapshot, asset = graph()
    reindex(snapshot)
    owner = snapshot.hosts[asset]
    changed = replace(owner.network.interfaces["eno2"], mtu=None, lldp_neighbors=())
    snapshot.hosts = {asset: replace(owner, network=replace(owner.network, interfaces={"eno2": changed}))}
    reindex(snapshot)
    owner = snapshot.hosts[asset]
    assert owner.hardware.ports["eno2"].mtu == 9000
    assert owner.hardware.ports["eno2"].lldp_neighbors[0].system == "switch"
    assert owner.network.interfaces["eno2"].mtu is None
    assert owner.network.interfaces["eno2"].lldp_neighbors == ()
    restored = from_mapping(Host, to_mapping(owner, compact=True))
    assert to_mapping(restored) == to_mapping(owner)


@pytest.mark.parametrize("left,right", [(True, 1), ([True], [1]), ({"x": True}, {"x": 1}),
                                        (0.0, -0.0), (Decimal('1.0'), Decimal('1.00'))])
def test_storage_sharing_preserves_numeric_types_precision_and_sign(left, right):
    assert not same_value(left, right)


def test_semantic_views_reference_immutable_leaves_and_keep_derived_values():
    snapshot, asset = graph()
    reindex(snapshot)
    owner = snapshot.hosts[asset]
    profile = snapshot.semantic.hosts[owner.name]
    gpu = next(iter(snapshot.semantic.gpus.values()))
    assert profile.cpu_model == "CPU" and object.__getattribute__(profile, "cpu_model") is None
    assert profile.usable_memory_bytes == 64 and object.__getattribute__(profile, "usable_memory_bytes") is None
    assert gpu.model == "GPU" and object.__getattribute__(gpu, "model") is None
    owner.hardware.cpu = replace(owner.hardware.cpu, model="new CPU")
    assert profile.cpu_model == "CPU"
    reindex(snapshot)
    assert snapshot.semantic.hosts[owner.name].cpu_model == "new CPU"
    assert profile.compute_gpus == 1


@pytest.mark.parametrize("key", ["eno2", "xe-0/0/0.0@re0"])
def test_compact_dump_and_expanded_compatibility_export_round_trip_exactly(key):
    snapshot, asset = graph(key=key)
    before = to_mapping(snapshot.hosts[asset])
    reindex(snapshot)
    compact = to_mapping(snapshot.hosts[asset], compact=True)
    metadata = compact["hardware"]["ports"][key]["$field_aliases"]
    assert metadata["target"] == ["network", "interfaces", key]
    assert "mtu" not in compact["hardware"]["ports"][key]
    original = deepcopy(compact)
    restored = from_mapping(Host, compact)
    assert compact == original
    assert to_mapping(restored) == before
    assert to_mapping(restored, compact=True) == compact
    assert restored.hardware.ports[key]._storage_target[0] is restored.network.interfaces[key]
    output = BytesIO()
    write_graph2_dump(snapshot, None, output)
    with ZipFile(output) as archive:
        assert json.loads(archive.read("manifest.json"))["format_version"] == 10
        assert json.loads(archive.read("graph2.json"))["root"]["hosts"][asset] == compact


@pytest.mark.parametrize("corruption", ["target", "missing", "field", "conflict", "context"])
def test_invalid_portable_references_are_rejected(corruption):
    snapshot, asset = graph()
    reindex(snapshot)
    compact = to_mapping(snapshot.hosts[asset], compact=True)
    port = compact["hardware"]["ports"]["eno2"]
    if corruption == "target":
        port["$field_aliases"]["target"][-1] = "foreign-interface"
    elif corruption == "missing":
        compact["network"]["interfaces"] = {}
    elif corruption == "field":
        port["$field_aliases"]["fields"].append("driver")
    elif corruption == "conflict":
        port["mtu"] = 1500
    else:
        port["source_context"] = "foreign-context"
    with pytest.raises(RecordError):
        from_mapping(Host, compact)


def test_storage_alias_schema_documents_paths_and_rejects_cycles_and_changed_units():
    spec = QuerySchema(default_catalogue()).document(["Port"])["kinds"]["Port"]["fields"]["mtu"]
    assert spec["type"] == "int" and spec["storage_alias_of"] == "Interface.mtu"
    document = yaml.safe_load((Path(__file__).parents[1] / "YAML/schema.yml").read_text())
    units = deepcopy(document)
    units["kinds"]["Port"]["fields"]["mtu"]["unit"] = "second"
    with pytest.raises(SchemaError, match="unit"):
        Declaration(units)
    document["kinds"]["Interface"]["storage_aliases"] = {"target": "Port", "fields": {"mtu": "mtu"}}
    with pytest.raises(SchemaError, match="cyclic"):
        Declaration(document)


def test_cancelled_compaction_does_not_change_existing_owner_objects():
    snapshot, _asset = graph()
    before = snapshot.hosts
    class Cancelled:
        calls = 0
        def is_set(self):
            self.calls += 1
            return self.calls > 1
    with pytest.raises(IndexBuildCancelled):
        compact_storage(snapshot, default_declaration(), cancel=Cancelled())
    assert snapshot.hosts is before
