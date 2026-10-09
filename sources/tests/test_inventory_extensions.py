"""Queryable, typed preservation is distinct from canonical normalization."""
from copy import copy, deepcopy

import pytest
from nerdush.topology2.extensions import capture, retain
from nerdush.topology2.merge import default_declaration, reindex
from nerdush.topology2.model import Snapshot
from nerdush.topology2.records import ExtensionSource, Host, from_mapping, to_mapping

OLD = "2026-10-07T00:00:00Z"
NEW = "2026-10-08T00:00:00Z"


def source(payload, *, complete=True, now=NEW):
    return capture("ansible_facts", payload, default_declaration(), now, complete=complete)


@pytest.mark.parametrize("value,kind,field", [(False, "bool", "boolean"), (0, "int", "integer"),
    (0.5, "float", "number"), ("  original  ", "str", "text"), (None, "null", None)])
def test_unmapped_device_leaf_keeps_original_type_and_value(value, kind, field):
    result = source({"ansible_devices": {"sda": {"new_vendor_field": value}}})
    leaf = result["objects"]["ansible_devices"]["fields"]["/sda/new_vendor_field"]
    assert leaf["value_type"] == kind
    assert leaf["observed_at"] == NEW
    if field:
        assert leaf[field] == value
    record = from_mapping(ExtensionSource, result)
    assert to_mapping(record)["objects"]["ansible_devices"]["fields"]["/sda/new_vendor_field"] == leaf


def test_sensitive_and_unadapted_values_are_explicit_gaps_without_values():
    result = source({"ansible_devices": {"sda": {"password": "never-save-me", "label": "x" * 20000}},
                     "ansible_env": {"SOME_SECRET": "never-save-me"}, "future_inventory_root": {"x": 1}})
    assert not result["complete"] and result["state"] == "partial"
    assert "never-save-me" not in str(result)
    assert "sensitive inventory root excluded: ansible_env" in result["issues"]
    assert "unsupported inventory root: future_inventory_root" in result["issues"]
    assert result["objects"]["ansible_devices"]["issues"]


def test_checkmk_native_networking_root_and_unknown_attributes_are_preserved():
    tree = {"Nodes": {"networking": {"Nodes": {"interfaces": {"Table": {"Rows": [
        {"index": 17, "new_inventory_flag": False}]}}}}}}
    result = capture("checkmk", tree, default_declaration(), NEW)
    obj = result["objects"]["networking/interfaces/rows/0"]
    assert obj["fields"]["/new_inventory_flag"]["boolean"] is False
    assert result["complete"]


def test_partial_refresh_preserves_missing_fields_in_same_object_and_leaf_times():
    old = source({"ansible_devices": {"sda": {"new_field": "old", "other": "keep"}}}, now=OLD)
    new = source({"ansible_devices": {"sda": {"new_field": "fresh"}}}, complete=False)
    result = retain(new, old)
    fields = result["objects"]["ansible_devices"]["fields"]
    assert fields["/sda/new_field"]["text"] == "fresh"
    assert fields["/sda/new_field"]["observed_at"] == NEW
    assert fields["/sda/other"]["text"] == "keep"
    assert fields["/sda/other"]["observed_at"] == OLD
    assert not result["complete"]
    assert old["objects"]["ansible_devices"]["fields"]["/sda/new_field"]["text"] == "old"


def test_complete_empty_refresh_clears_previous_extension_object_and_failed_preserves_time():
    old = source({"ansible_devices": {"sda": {"extra": "keep"}}}, now=OLD)
    empty = source({"ansible_devices": {}})
    result = retain(empty, old)
    assert "/sda/extra" not in result["objects"]["ansible_devices"]["fields"]
    failed = retain(None, old)
    assert failed["observed_at"] == OLD
    assert failed["objects"] == old["objects"]
    assert failed["state"] == "partial"


def test_source_collisions_are_nested_and_queryable_without_flattening_host():
    evidence = source({"ansible_devices": {"sda": {"vendor_extra": "one"}}})
    another = deepcopy(evidence)
    another["source"] = "snmp"
    host = Host(asset="asset:sha256:" + "a" * 64, name="host", identity_anchor="serial",
        platform="linux", machine_type="unknown", criticality="test", extensions={
            "ansible_facts": from_mapping(ExtensionSource, evidence),
            "snmp": from_mapping(ExtensionSource, another)})
    snapshot = Snapshot(hosts={host.asset: host})
    reindex(snapshot)
    result = to_mapping(host)
    assert set(result["sources"]) == {"ansible_facts", "snmp"}
    assert default_declaration().check_record("Host", result) == []
    from nerdush.config import Topology2QuerySettings
    from nerdush.topology2.catalogue import default_catalogue
    from nerdush.topology2.query_language import execute
    from nerdush.topology2.query_schema import QuerySchema
    query = "GET hosts.extensions.objects.fields\nColumns: host.name key value_type text\nFilter: text = one"
    fallback = copy(snapshot)
    fallback.indexes = None
    indexed = execute(snapshot, query, QuerySchema(default_catalogue()), Topology2QuerySettings())
    assert indexed == execute(fallback, query, QuerySchema(default_catalogue()), Topology2QuerySettings())
    assert len(indexed["rows"]) == 2


def test_json_pointer_escaping_preserves_colliding_field_names():
    result = source({"ansible_devices": {"a/b": {"~label": 1}, "a": {"b": 2}}})
    fields = result["objects"]["ansible_devices"]["fields"]
    assert fields["/a~1b/~0label"]["integer"] == 1
    assert fields["/a/b"]["integer"] == 2


def test_partial_capture_does_not_attach_old_children_to_changed_scalar():
    old = source({"ansible_devices": {"sda": {"extra": {"child": "old"}}}}, now=OLD)
    new = source({"ansible_devices": {"sda": {"extra": "fresh"}}}, complete=False)
    result = retain(new, old)
    fields = result["objects"]["ansible_devices"]["fields"]
    assert fields["/sda/extra"]["text"] == "fresh"
    assert "/sda/extra/child" not in fields
    assert any("changed object type" in issue for issue in result["objects"]["ansible_devices"]["issues"])


def test_checkmk_unknown_capture_time_is_not_replaced_by_fetch_time():
    payload = {"Nodes": {"hardware": {"Attributes": {"Pairs": {"extra": "value"}}}}}
    result = capture("checkmk", payload, default_declaration(), NEW)
    assert result["observed_at"] is None
    assert result["attempted_at"] == NEW
    assert result["objects"]["hardware/attributes"]["fields"]["/extra"]["observed_at"] is None


@pytest.mark.parametrize("name", ["api_key", "access_key", "auth_key", "authentication_key", "authorization", "cookie"])
def test_common_credential_fields_never_enter_extensions(name):
    result = source({"ansible_net_metadata": {name: "never-save-me", "inventory_label": "safe"}})
    assert "never-save-me" not in str(result)
    assert result["state"] == "partial"


def test_embedded_url_credentials_never_enter_extensions():
    result = source({"ansible_devices": {"sda": {"endpoint": "https://user:never-save-me@example.test"}}})
    assert "never-save-me" not in str(result)
    assert not result["complete"]


def test_complete_empty_object_is_authoritative_despite_unrelated_source_gap():
    old = source({"ansible_devices": {"sda": {"extra": "old"}}, "ansible_mounts": ["old"]}, now=OLD)
    new = source({"ansible_devices": {}, "ansible_mounts": [], "unsupported_root": "excluded"})
    assert not new["complete"] and new["capture_complete"]
    result = retain(new, old)
    assert result["observed_at"] == NEW
    assert result["objects"]["ansible_mounts"]["fields"] == new["objects"]["ansible_mounts"]["fields"]
    assert result["objects"]["ansible_devices"]["fields"] == new["objects"]["ansible_devices"]["fields"]


def test_partial_checkmk_reordered_rows_do_not_mix_interface_evidence():
    def tree(row):
        return {"Nodes": {"networking": {"Nodes": {"interfaces": {"Table": {"Rows": [row]}}}}}}
    old = capture("checkmk", tree({"index": 17, "extra": "port17"}), default_declaration(), OLD)
    new = capture("checkmk", tree({"index": 18}), default_declaration(), NEW, complete=False)
    result = retain(new, old)
    obj = result["objects"]["networking/interfaces/rows/0"]
    assert "/extra" not in obj["fields"]
    assert any("changed object type or identity" in issue for issue in obj["issues"])


@pytest.mark.parametrize("name,value,pointer,field,expected", [
    ("ansible_iscsi_iqn", "iqn.2026-01.example:node", "/", "text", "iqn.2026-01.example:node"),
    ("ansible_hostnqn", "nqn.2014-08.org.nvmexpress:node", "/", "text", "nqn.2014-08.org.nvmexpress:node"),
    ("ansible_fibre_channel_wwn", ["00001234"], "/0", "text", "00001234"),
    ("ansible_userspace_bits", "64", "/", "text", "64"),
    ("ansible_userspace_architecture", "x86_64", "/", "text", "x86_64"),
    ("ansible_lsb", {"id": "Debian", "release": "13"}, "/release", "text", "13"),
    ("ansible_lvm", {"vgs": {"vg0": {"free_g": "0.00"}}}, "/vgs/vg0/free_g", "text", "0.00"),
])
def test_supported_ordinary_ansible_roots_keep_exact_values(name, value, pointer, field, expected):
    result = source({name: value})
    assert result["complete"]
    assert result["objects"][name]["fields"][pointer][field] == expected
    assert result["objects"][name]["fields"][pointer]["observed_at"] == NEW
    assert not default_declaration().check_record("ExtensionSource", to_mapping(from_mapping(ExtensionSource, result)))


def test_snmp_system_keeps_original_fields_without_inventing_chassis():
    payload = {"system": {"sys_description": "Switch OS", "sys_object_id": "1.3.6.1.4.1.1", "uptime": 0}}
    result = capture("snmp", payload, default_declaration(), NEW)
    assert result["complete"]
    fields = result["objects"]["system"]["fields"]
    assert fields["/sys_description"]["text"] == "Switch OS"
    assert fields["/uptime"]["integer"] == 0
    assert not any("model" in path or "chassis" in path for path in fields)


def test_checkmk_source_fields_are_not_dropped_by_premerge_normalization():
    payload = {"Nodes": {"hardware": {"Nodes": {"system": {"Attributes": {"Pairs": {
        "manufacturer": "Source vendor", "model": "Source model", "serial": "Source serial"}}}}}}}
    result = capture("checkmk", payload, default_declaration(), NEW)
    fields = result["objects"]["hardware/system/attributes"]["fields"]
    assert fields["/manufacturer"]["text"] == "Source vendor"
    assert fields["/model"]["text"] == "Source model"
    assert fields["/serial"]["text"] == "Source serial"
    assert all(field["observed_at"] is None for field in fields.values())


def test_new_root_coverage_does_not_allow_auth_env_or_custom_fact_values():
    private = "do-not-retain-this-value"
    result = source({"ansible_env": {"arbitrary": private}, "ansible_local": {"script": private},
                     "ansible_lvm": {"vgs": {}, "password": private}})
    assert private not in str(result)
    assert not result["complete"]
    assert result["objects"]["ansible_lvm"]["fields"]["/vgs"]["size"] == 0
    assert "unsupported inventory root: ansible_local" in result["issues"]


def test_existing_fields_query_still_reads_newly_supported_source_roots():
    from nerdush.config import Topology2QuerySettings
    from nerdush.topology2.catalogue import default_catalogue
    from nerdush.topology2.query_language import execute
    from nerdush.topology2.query_schema import QuerySchema
    evidence = source({"ansible_iscsi_iqn": "iqn.2026-01.example:node"})
    host = Host(asset="asset:sha256:" + "c" * 64, name="node", identity_anchor="serial",
                platform="linux", machine_type="unknown", criticality="test",
                extensions={"ansible_facts": from_mapping(ExtensionSource, evidence)})
    snapshot = Snapshot(hosts={host.asset: host})
    reindex(snapshot)
    query = "GET hosts.extensions.objects.fields\nColumns: host.name key value_type text observed_at\nFilter: text = iqn.2026-01.example:node"
    fallback = copy(snapshot)
    fallback.indexes = None
    result = execute(snapshot, query, QuerySchema(default_catalogue()), Topology2QuerySettings())
    assert result == execute(fallback, query, QuerySchema(default_catalogue()), Topology2QuerySettings())
    assert len(result["rows"]) == 1


def test_checkmk_preserves_every_source_row_above_former_object_quota():
    """Retain later objects rather than silently stopping after 256 rows."""
    rows = [{"index": index, "label": f"device-{index}"} for index in range(600)]
    payload = {"Nodes": {"hardware": {"Nodes": {"devices": {"Table": {"Rows": rows}}}}}}
    result = capture("checkmk", payload, default_declaration(), NEW)
    assert result["complete"] and result["state"] == "ok"
    assert len(result["objects"]) == len(rows)
    assert result["objects"]["hardware/devices/rows/599"]["fields"]["/label"]["text"] == "device-599"


def test_preservation_keeps_large_objects_and_long_text_in_full():
    """Fields and strings past the former thresholds retain their exact values."""
    label = "original inventory label " * 1000
    devices = {f"disk{i}": {"index": i, "label": label if i == 1999 else f"disk{i}"} for i in range(2000)}
    result = source({"ansible_devices": devices})
    fields = result["objects"]["ansible_devices"]["fields"]
    assert result["complete"]
    assert len(fields) == 6001
    assert fields["/disk1999/label"]["text"] == label
    assert fields["/disk1999/index"]["integer"] == 1999


def test_source_and_checkmk_trees_are_not_limited_by_python_recursion():
    """Traverse source nesting beyond both the removed cap and recursion depth."""
    depth = 1100
    value = 7
    for _ in range(depth):
        value = {"layer": value}
    result = source({"ansible_devices": value})
    fields = result["objects"]["ansible_devices"]["fields"]
    assert result["complete"]
    assert fields["/" + "/".join(["layer"] * depth)]["integer"] == 7
    tree = {"Attributes": {"Pairs": {"extra": "deep leaf"}}}
    for _ in range(depth):
        tree = {"Nodes": {"layer": tree}}
    result = capture("checkmk", {"Nodes": {"hardware": tree}}, default_declaration(), NEW)
    assert result["complete"]
    key = "hardware/" + "/".join(["layer"] * depth) + "/attributes"
    assert result["objects"][key]["fields"]["/extra"]["text"] == "deep leaf"


def test_large_extensions_query_keeps_full_scope_coverage_with_explicit_limit():
    """An addressed query may visit more than the former object-work quota."""
    from nerdush.config import Topology2QuerySettings
    from nerdush.topology2.catalogue import default_catalogue
    from nerdush.topology2.query_language import execute
    from nerdush.topology2.query_schema import QuerySchema
    evidence = source({"ansible_devices": {f"disk{i}": {"sectors": i, "sector_size": 512} for i in range(6000)}})
    assert evidence["complete"]
    host = Host(asset="asset:sha256:" + "d" * 64, name="node", identity_anchor="serial",
                platform="linux", machine_type="unknown", criticality="test",
                extensions={"ansible_facts": from_mapping(ExtensionSource, evidence)})
    snapshot = Snapshot(hosts={host.asset: host})
    reindex(snapshot)
    query = "GET hosts.extensions.objects.fields\nColumns: host.name key value_type integer\nFilter: host.name = node\nLimit: 2"
    result = execute(snapshot, query, QuerySchema(default_catalogue()), Topology2QuerySettings())
    assert len(result["rows"]) == 2
    assert result["selection_limited"]
    assert result["coverage"]["inputs"] == result["coverage"]["matched"] == 18001
    assert result["coverage"]["fields"]["integer"] == {"known": 12000, "unknown": 6001}


def test_query_budget_still_observes_its_deadline_without_a_visit_counter(monkeypatch):
    """Time bounds remain independent of the removed object-work quota."""
    from types import SimpleNamespace

    from nerdush.topology2.query_common import QueryError, WorkBudget
    monkeypatch.setattr("nerdush.topology2.query_common.time.monotonic", lambda: 0)
    budget = WorkBudget(SimpleNamespace(timeout_seconds=1))
    for _ in range(210000):
        budget.check()
    monkeypatch.setattr("nerdush.topology2.query_common.time.monotonic", lambda: 2)
    with pytest.raises(QueryError, match="query_timeout"):
        budget.check()


def test_checkmk_software_subtree_is_intentionally_omitted_without_a_gap():
    """Exclude software before traversing rows while retaining hardware evidence."""
    tree = {"Nodes": {
        "software": {"Nodes": {"packages": {"Table": {"Rows": [
            {"name": "unneeded-package", "version": "1"}]}}}},
        "hardware": {"Attributes": {"Pairs": {"serial": "device-serial"}}},
    }}
    original = deepcopy(tree)
    result = capture("checkmk", tree, default_declaration(), NEW)
    assert result["complete"] and not result["issues"]
    assert set(result["objects"]) == {"hardware/attributes"}
    assert "unneeded-package" not in str(result)
    assert tree == original


@pytest.mark.parametrize("name", ["software", "ansible_pkg_mgr", "ansible_packages"])
def test_ansible_software_roots_are_omitted_without_affecting_device_facts(name):
    """Package/software capture is outside scope even when its source succeeds."""
    result = source({name: {"unneeded-package": "1"}, "ansible_devices": {"sda": {"serial": "disk"}}})
    assert result["complete"] and not result["issues"]
    assert set(result["objects"]) == {"ansible_devices"}
    assert "unneeded-package" not in str(result)


@pytest.mark.parametrize("current_state", ["failed", "partial", "complete"])
def test_retired_software_objects_cannot_return_from_previous_snapshot(current_state):
    """Remove old captures on every refresh outcome without altering the old snapshot."""
    declaration = default_declaration()
    tree = {"Nodes": {"hardware": {"Attributes": {"Pairs": {"serial": "keep"}}}}}
    old = capture("checkmk", tree, declaration, OLD)
    software = deepcopy(old["objects"]["hardware/attributes"])
    software["source_path"] = "software/packages/rows/0"
    software["fields"] = {"/name": {"value_type": "str", "text": "unneeded-package", "observed_at": None}}
    old["objects"][software["source_path"]] = software
    original = deepcopy(old)
    current = None if current_state == "failed" else capture(
        "checkmk", tree, declaration, NEW, complete=current_state == "complete")
    result = retain(current, old, declaration)
    assert set(result["objects"]) == {"hardware/attributes"}
    assert "unneeded-package" not in str(result)
    assert old == original
    assert result["objects"]["hardware/attributes"]["fields"]["/serial"]["text"] == "keep"


def test_failed_ansible_refresh_drops_previous_package_capture_and_keeps_storage():
    """Source failure must not restore a package object excluded by the current contract."""
    old = source({"ansible_devices": {"sda": {"serial": "disk"}}}, now=OLD)
    package = {"source_path": "ansible_pkg_mgr", "fields": {
        "/": {"value_type": "str", "text": "apt", "observed_at": OLD}}, "complete": True, "issues": []}
    old["objects"]["ansible_pkg_mgr"] = package
    result = retain(None, old)
    assert set(result["objects"]) == {"ansible_devices"}
    assert result["observed_at"] == OLD
    assert result["objects"]["ansible_devices"] == old["objects"]["ansible_devices"]
    assert "ansible_pkg_mgr" in old["objects"]


def test_real_graph_build_and_dump_exclude_raw_software_but_keep_normalized_os():
    """Exercise the actual collection/build/serialization path with Checkmk inventory."""
    from nerdush.topology2.build import build
    from nerdush.topology2.dump import as_tree
    from nerdush.topology2.sources import RawData

    tree = {"Nodes": {
        "hardware": {"Nodes": {"system": {"Attributes": {"Pairs": {
            "uuid": "dba42892-7fe6-4fbe-8f26-24c5a8a2d966", "manufacturer": "Vendor", "model": "Server"}}}}},
        "software": {"Nodes": {
            "os": {"Attributes": {"Pairs": {"name": "Debian", "version": "13", "kernel_version": "6.12"}}},
            "packages": {"Table": {"Rows": [{"name": "unneeded-package"}]}},
        }},
    }}
    snapshot = build(RawData(hosts={"node": {"name": "node", "labels": {"cmk/os_family": "linux"}}},
                             inventory={"node": tree}))
    assert len(snapshot.hosts) == 1
    host = next(iter(as_tree(snapshot)["root"]["hosts"].values()))
    assert host["os"]["product"] == "Debian"
    assert host["os"]["version"] == "13"
    assert not any(path == "software" or path.startswith("software/")
                   for path in host["sources"]["check_mk"]["raw"]["objects"])
    assert "unneeded-package" not in str(host)

