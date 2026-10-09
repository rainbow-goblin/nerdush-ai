"""Exercise schema evolution and generation-scoped identity through real writes."""

from copy import deepcopy
from dataclasses import FrozenInstanceError, fields, is_dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import get_type_hints

import pytest
import yaml

from nerdush.topology2 import identity, repository as repositories
from nerdush.topology2.build import build
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.class_factory import default_declaration, factory_for
from nerdush.topology2.dump import as_tree
from nerdush.topology2.merge import merge
from nerdush.topology2.model import Fragment
from nerdush.topology2.records import Dataset, Host, Snapshot, from_mapping, to_mapping
from nerdush.topology2.schema import Declaration, SchemaError
from nerdush.topology2.sources import RawData

SCHEMA = Path(__file__).parents[1] / "YAML/schema.yml"
ASSET = "asset:sha256:" + "a" * 64


def header(**extra):
    """Build a valid registration header without infrastructure credentials."""
    return {"asset": ASSET, "name": "server", "identity_anchor": "serial",
            "platform": "linux", "machine_type": "physical", "criticality": "test", **extra}


def raw_hosts(anchor="uuid"):
    """Use two distinct names that report identical hardware evidence."""
    system = {"manufacturer": "Vendor", "product": "Model", "serial": "shared-serial"}
    if anchor == "uuid":
        system["uuid"] = "00000000-0000-0000-0000-000000000001"
    if anchor == "mac":
        system.pop("serial")
    inventory = {"Nodes": {
        "hardware": {"Nodes": {"system": {"Attributes": {"Pairs": system}}}},
        "networking": {"Nodes": {"interfaces": {"Table": {"Rows": [
            {"name": "eno1", "index": 1, "phys_address": "aa:bb:cc:dd:ee:ff"},
        ]}}}},
    }}
    return RawData(hosts={name: {"name": name, "address": f"192.0.2.{index}"}
                          for index, name in enumerate(("first", "second"), 1)},
                   inventory={name: deepcopy(inventory) for name in ("first", "second")})


def test_nested_type_and_field_can_be_added_only_in_yaml(tmp_path):
    """A new nested shape passes the actual merge without a Python class edit."""
    document = yaml.safe_load(SCHEMA.read_text())
    document["kinds"]["RackSlot"] = {"fields": {
        "label": {"type": "str", "required": True},
        "slots": {"type": "map[str -> RackSlot]"},
    }}
    document["kinds"]["Hardware"]["fields"]["rack"] = {"type": "RackSlot"}
    path = tmp_path / "schema.yml"
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    from nerdush.topology2.schema import load_declaration
    declaration = load_declaration(path)
    factory = factory_for(declaration)
    snapshot = factory.classes["Snapshot"]()
    merge(snapshot, Fragment(asset=ASSET, path="", state="ok", function="register",
                             observed_at="t0", value=header()), declaration)
    value = {"label": "rack1", "slots": {"child": {"label": "rack2"}}}
    from types import SimpleNamespace
    from nerdush.topology2.enrichment import EnrichmentPass
    from nerdush.topology2.enrichment_collectors import load_standard
    from nerdush.topology2.source_views import seal
    standard = load_standard(str(SCHEMA.with_name("enrichment.yml")), declaration)
    enrichment = EnrichmentPass(standard, SimpleNamespace(source_priority=["check_mk"]), declaration=declaration)
    fragment = Fragment(asset=ASSET, path="hardware.rack", state="ok", function="rack",
                        observed_at="t1", value=value)
    merge(snapshot, enrichment.compose("server", fragment), declaration)
    rack = snapshot.hosts[ASSET].hardware.rack
    assert isinstance(rack, factory.classes["RackSlot"])
    assert isinstance(rack.slots["child"], type(rack))
    assert to_mapping(rack, declaration) == value
    assert is_dataclass(type(snapshot)) and is_dataclass(type(snapshot.hosts[ASSET]))
    enrichment.finish(snapshot)
    seal(snapshot, declaration, standard)
    assert to_mapping(snapshot.hosts[ASSET].sources["check_mk"].patch.hardware.rack, declaration) == value
    assert snapshot.inventory_observations[("server", "check_mk", "hardware.rack")].value == value
    assert snapshot.hosts[ASSET].resolution.branches["hardware.rack"].origins["label"].source == "check_mk"


def test_generated_defaults_are_owned_by_each_graph():
    """Mutable roots, branch containers and posting maps never share storage."""
    first, second = Snapshot(), Snapshot()
    a, b = Host(**header()), Host(**header())
    a.hardware.disks["disk"] = object()
    first.component_report.gaps.append(object())
    first.by_reference["a"] = {ASSET}
    assert b.hardware.disks == {} and second.component_report.gaps == []
    assert second.by_reference == {} and first.hosts is not second.hosts


def test_nested_merge_replaces_a_frozen_parent_without_losing_its_fields():
    """A schema-derived deep path works without a manual branch/owner entry."""
    snapshot = Snapshot(hosts={ASSET: from_mapping(Host, header(
        hardware={"server": {"model": "Server", "serial": "machine"}}))})
    before = snapshot.hosts[ASSET].hardware.server
    merge(snapshot, Fragment(asset=ASSET, path="hardware.server.board", state="ok",
                             function="board", observed_at="t0", value={"serial": "board"}))
    server = snapshot.hosts[ASSET].hardware.server
    assert server.board.serial == "board" and server.serial == "machine"
    assert before.board is None and server is not before


def test_recursive_types_aliases_and_immutable_records():
    """Forward references resolve to real classes; no eval/import path is used."""
    factory = factory_for(default_declaration())
    dataset = from_mapping(Dataset, {"filesystems": {"nested": {"nfs_export": True}}})
    assert isinstance(dataset.filesystems["nested"], Dataset)
    assert get_type_hints(Dataset)["filesystems"] == dict[str, Dataset]
    assert get_type_hints(Dataset.__init__)["filesystems"] == dict[str, Dataset]
    controller = from_mapping(factory.classes["Controller"], {"class": "SATA", "model": "Controller"})
    assert controller.cls == "SATA" and to_mapping(controller)["class"] == "SATA"
    with pytest.raises(FrozenInstanceError):
        dataset.nfs_export = False
    assert replace(dataset, nfs_export=True).nfs_export
    assert {f.name for f in fields(Host) if not f.name.startswith("_")} == set(default_declaration().kinds["Host"]["fields"])


def test_query_catalogue_uses_the_same_factory_for_live_shapes():
    """Every Live binding reuses the authoritative schema-generated class."""
    catalogue = default_catalogue()
    factory = factory_for(catalogue.declaration)
    for name, cls in catalogue.classes.items():
        assert cls is factory.classes[catalogue.live[name]["record"]]
    for name, cls in catalogue.component_classes.items():
        assert cls is factory.classes[catalogue.components[name]["record"]]


def test_yaml_cannot_select_executable_behavior():
    """Reject an import expression before any record or source is constructed."""
    document = yaml.safe_load(SCHEMA.read_text())
    document["kinds"]["Host"]["construction"]["behavior"] = "os.system"
    with pytest.raises(SchemaError, match="unknown construction behavior"):
        factory_for(Declaration(document))


@pytest.mark.parametrize("anchor", ["uuid", "serial", "mac"])
def test_all_hardware_anchor_collisions_preserve_both_hosts(anchor):
    """Real collection keeps both hosts and indexes shared evidence ambiguously."""
    snapshot = build(raw_hosts(anchor))
    assert len(snapshot.hosts) == 2
    assert {host.name for host in snapshot.hosts.values()} == {"first", "second"}
    assert not snapshot.skipped_hosts and not snapshot.monitoring_targets
    assert all(key == host.asset for key, host in snapshot.hosts.items())
    tree = as_tree(snapshot)
    assert set(tree["root"]["hosts"]) == set(snapshot.hosts)
    assert all(snapshot.by_name[host.name] == {asset} for asset, host in snapshot.hosts.items())
    if anchor == "mac":
        assert snapshot.by_mac["aa:bb:cc:dd:ee:ff"] == set(snapshot.hosts)


def test_salt_is_added_only_on_collision_and_retried(monkeypatch):
    """A salted digest collision also receives fresh random material."""
    salts = iter(("first", "second"))
    calls = []
    def salt(size):
        calls.append(size)
        return next(salts)
    monkeypatch.setattr(identity.secrets, "token_hex", salt)
    first = "asset:sha256:" + sha256((ASSET + ":salt=first").encode()).hexdigest()
    assert identity.unique_asset(ASSET, {}) == ASSET and not calls
    result = identity.unique_asset(ASSET, {ASSET, first})
    assert result == "asset:sha256:" + sha256((ASSET + ":salt=second").encode()).hexdigest()
    assert len(calls) == 2


def test_final_asset_check_detects_key_mismatch():
    """A corrupted key cannot reach published indexes as another host ID."""
    with pytest.raises(ValueError, match="unique and match"):
        identity.check_assets(Snapshot(hosts={"wrong": Host(**header())}))


async def test_restart_collects_fresh_graph_and_does_not_restore_assets(monkeypatch):
    """Two repository lifetimes collect separately and allocate separate salts."""
    collections = []
    salts = iter(("before-restart", "after-restart"))
    monkeypatch.setattr(identity.secrets, "token_hex", lambda _: next(salts))
    async def collect(reader):
        collections.append(reader)
        raw = raw_hosts()
        raw.hosts["first"]["alias"] = f"pass-{len(collections)}"
        return raw
    monkeypatch.setattr(repositories, "collect", collect)
    def repository():
        reader = repositories.build_reader("/unused", default_catalogue(), timeout_seconds=1)
        return repositories.Topology2Repository(reader)
    first, second = repository(), repository()
    before = await first.initialize()
    assert not second.ready
    after = await second.initialize()
    assert len(collections) == 2 and before.snapshot is not after.snapshot
    assert before.generation != after.generation
    before_assets = {host.name: asset for asset, host in before.snapshot.hosts.items()}
    after_assets = {host.name: asset for asset, host in after.snapshot.hosts.items()}
    assert before_assets["second"] != after_assets["second"]
    assert after.snapshot.hosts[after_assets["first"]].checkmk_alias == "pass-2"
    await second.initialize()
    assert len(collections) == 2  # concurrent/repeated startup within one lifetime is idempotent
