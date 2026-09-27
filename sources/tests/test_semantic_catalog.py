import json

import pytest
from nerdush.semantic_catalog import (
    SemanticFieldCatalog,
    _bootstrap_matches,
    _merge_bootstrap_paths,
    normalize_semantic_name,
)


def test_catalog_resolves_alias_to_one_canonical_contract() -> None:
    catalog = SemanticFieldCatalog.load_default()

    field_id, definition = catalog.resolve("disk-space")

    assert field_id == "host.filesystem.capacity"
    assert definition.bindings["redis"].collector == "query_hardware_inventory"
    assert definition.bindings["checkmk"].data_paths == [
        "host.volatile.filesystem_usage"
    ]
    assert catalog.covers_payload(
        field_id,
        json.dumps({"values": {"ansible_mounts.0.size_total": 1024}}),
    )


def test_catalog_hash_changes_when_semantic_contract_changes() -> None:
    original = SemanticFieldCatalog.load_default()
    document = original.document.model_copy(deep=True)
    document.fields["host.cpu.logical_count"].aliases.append("virtual_processors")

    changed = SemanticFieldCatalog(document)

    assert changed.resolve("virtual processors")[0] == "host.cpu.logical_count"
    assert changed.sha256 != original.sha256


def test_catalog_rejects_alias_owned_by_two_fields() -> None:
    catalog = SemanticFieldCatalog.load_default()
    document = catalog.document.model_copy(deep=True)
    document.fields["host.cpu.logical_count"].aliases.append("capacity")
    document.fields["host.memory.total"].aliases.append("capacity")

    with pytest.raises(ValueError, match="ambiguous semantic alias"):
        SemanticFieldCatalog(document)


def test_bootstrap_only_merges_exact_high_confidence_raw_paths() -> None:
    catalog = SemanticFieldCatalog.load_default()
    census = {
        "sources": {
            "redis": {
                "fields": [
                    {"path": "facts.ansible_memtotal_mb"},
                    {"path": "facts.ansible_mounts.*.size_total"},
                    {"path": "facts.some_vendor_magic"},
                ]
            }
        }
    }

    matches = _bootstrap_matches(catalog, census)
    merged = _merge_bootstrap_paths(catalog, matches)

    assert matches["host.memory.total"] == ["facts.ansible_memtotal_mb"]
    assert matches["host.filesystem.capacity"] == [
        "facts.ansible_mounts.*.size_total"
    ]
    assert not any(
        "some_vendor_magic" in path
        for definition in merged.fields.values()
        for binding in definition.bindings.values()
        for path in binding.result_paths
    )


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("Disk space", "disk_space"),
        ("host.memory.total", "host_memory_total"),
    ],
)
def test_semantic_name_normalization(raw: str, normalized: str) -> None:
    assert normalize_semantic_name(raw) == normalized
