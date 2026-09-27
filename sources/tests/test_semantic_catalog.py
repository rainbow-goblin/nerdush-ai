import json
import shutil

import nerdush.semantic_catalog as semantic_catalog_module
import pytest
from nerdush.semantic_catalog import (
    SemanticFieldCatalog,
    _bootstrap_matches,
    _merge_bootstrap_paths,
    _parser,
    _run,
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


def test_bootstrap_accepts_explicit_export_path() -> None:
    args = _parser().parse_args(
        ["bootstrap", "--write", "--output", "/tmp/semantic-fields.yml"]
    )

    assert args.write is True
    assert args.output == "/tmp/semantic-fields.yml"


@pytest.mark.asyncio
async def test_bootstrap_exports_without_modifying_configured_catalog(
    tmp_path, monkeypatch, capsys
) -> None:
    configured = tmp_path / "semantic-fields.yml"
    shutil.copy2(SemanticFieldCatalog.default_path(), configured)
    original = configured.read_bytes()
    config = tmp_path / "config.yml"
    config.write_text(
        "agent:\n"
        "  context_broker:\n"
        "    semantic_catalog:\n"
        "      file: semantic-fields.yml\n",
        encoding="utf-8",
    )
    exported = tmp_path / "export" / "semantic-fields.yml"

    async def census_environment(*args, **kwargs):
        return {
            "schema": "nerdush-semantic-census/v1",
            "sources": {"redis": {"status": "ok", "fields": []}},
        }

    monkeypatch.setattr(
        semantic_catalog_module, "census_environment", census_environment
    )
    args = _parser().parse_args(
        [
            "--config",
            str(config),
            "bootstrap",
            "--write",
            "--output",
            str(exported),
        ]
    )

    assert await _run(args) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "written"
    assert report["output_catalog"] == str(exported)
    assert configured.read_bytes() == original
    assert SemanticFieldCatalog.load(exported).sha256 == report["catalog_sha256"]


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("Disk space", "disk_space"),
        ("host.memory.total", "host_memory_total"),
    ],
)
def test_semantic_name_normalization(raw: str, normalized: str) -> None:
    assert normalize_semantic_name(raw) == normalized
