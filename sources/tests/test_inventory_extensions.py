"""Queryable, bounded preservation is distinct from canonical normalization."""
from copy import copy, deepcopy

import pytest

from nerdush.topology2.extensions import _limits, capture, retain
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


def test_sensitive_unadapted_and_oversized_values_are_explicit_gaps_without_values():
    result = source({"ansible_devices": {"sda": {"password": "never-save-me", "label": "x" * (_limits()["text"] + 1)}},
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
    assert set(result["extensions"]) == {"ansible_facts", "snmp"}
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
