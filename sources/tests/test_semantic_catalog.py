import json
import shutil

import nerdush.semantic_catalog as semantic_catalog_module
import pytest
from nerdush.semantic_catalog import (
    SemanticFieldCatalog,
    _atomic_yaml_write,
    _bootstrap_matches,
    _flatten_paths,
    _merge_bootstrap_paths,
    _parser,
    _run,
    _unmapped_candidates,
    normalize_semantic_name,
)


# Regression case: catalog resolves alias to one canonical contract.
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


# Regression case: catalog owns live status contract not target selection.
def test_catalog_owns_live_status_contract_not_target_selection() -> None:
    catalog = SemanticFieldCatalog.load_default()

    field_id, status = catalog.resolve("host_status")
    assert field_id == "host.monitoring.status"
    assert status.bindings["checkmk"].collector == "query_infrastructure"
    assert status.bindings["checkmk"].arguments == {
        "operation": "group",
        "query": "monitoring.host_state",
    }
    assert status.bindings["checkmk"].target_argument == ""
    assert status.bindings["checkmk"].target_mode == "global"


# Regression case: catalog declares batch collection as data not planner code.
def test_catalog_declares_batch_collection_as_data_not_planner_code() -> None:
    catalog = SemanticFieldCatalog.load_default()

    cpu = catalog.document.fields["host.cpu.logical_count"].bindings["redis"]
    storage = catalog.document.fields["host.filesystem.capacity"].bindings["redis"]

    assert (cpu.target_mode, cpu.batch_size, cpu.merge_arguments) == (
        "batch", 500, ["fields"]
    )
    assert (storage.target_mode, storage.batch_size, storage.merge_arguments) == (
        "batch", 500, ["paths"]
    )


# Regression case: coverage is target aware and decodes lossless tables.
def test_coverage_is_target_aware_and_decodes_lossless_tables() -> None:
    catalog = SemanticFieldCatalog.load_default()
    payload = {
        "hosts": {
            "format": "table-v1",
            "columns": ["canonical_host", "memory_mb", "field_status"],
            "rows": [
                ["a-vm", 24031, {"memory_mb": "present"}],
                ["b-vm", None, {"memory_mb": "unavailable"}],
            ],
        }
    }

    assert catalog.covered_targets(
        "host.memory.total", payload, ["a-vm", "b-vm"]
    ) == {"a-vm"}


# Regression case: grouped monitoring result covers each returned host.
def test_grouped_monitoring_result_covers_each_returned_host() -> None:
    catalog = SemanticFieldCatalog.load_default()
    payload = {
        "groups": [
            {"value": "UP", "hosts": ["a-vm", "b-vm"]},
            {"value": "DOWN", "hosts": ["c-vm"]},
        ]
    }

    assert catalog.covered_targets(
        "host.monitoring.status", payload, ["a-vm", "b-vm", "c-vm", "d-vm"]
    ) == {"a-vm", "b-vm", "c-vm"}


# Regression case: catalog hash changes when semantic contract changes.
def test_catalog_hash_changes_when_semantic_contract_changes() -> None:
    original = SemanticFieldCatalog.load_default()
    document = original.document.model_copy(deep=True)
    document.fields["host.cpu.logical_count"].aliases.append("virtual_processors")

    changed = SemanticFieldCatalog(document)

    assert changed.resolve("virtual processors")[0] == "host.cpu.logical_count"
    assert changed.sha256 != original.sha256


# Regression case: catalog rejects alias owned by two fields.
def test_catalog_rejects_alias_owned_by_two_fields() -> None:
    catalog = SemanticFieldCatalog.load_default()
    document = catalog.document.model_copy(deep=True)
    document.fields["host.cpu.logical_count"].aliases.append("capacity")
    document.fields["host.memory.total"].aliases.append("capacity")

    with pytest.raises(ValueError, match="ambiguous semantic alias"):
        SemanticFieldCatalog(document)


# Regression case: bootstrap matches reviewed structural paths without scope leaks.
def test_bootstrap_matches_reviewed_structural_paths_without_scope_leaks() -> None:
    catalog = SemanticFieldCatalog.load_default()
    census = {
        "sources": {
            "redis": {
                "fields": [
                    {"path": "facts.ansible_memtotal_mb"},
                    {"path": "facts.ansible_mounts.*.size_total"},
                    {"path": "facts.ansible_default_ipv4.address"},
                    {"path": "facts.ansible_*.ipv4.address"},
                    {"path": "facts.ansible_*.ipv6.*.address"},
                    {"path": "facts.ansible_devices.*.model"},
                    {"path": "facts.ansible_devices.*.vendor"},
                    {"path": "facts.ansible_net_chassis_inventory.*.name"},
                    {"path": "facts.ansible_nodename"},
                    {"path": "summary.product_name"},
                    {"path": "summary.system_vendor"},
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
    assert matches["host.network.primary_ip"] == [
        "facts.ansible_default_ipv4.address"
    ]
    assert matches["host.network.interface.address"] == [
        "facts.ansible_*.ipv4.address",
        "facts.ansible_*.ipv6.*.address",
    ]
    assert matches["host.hardware.model"] == ["summary.product_name"]
    assert matches["host.hardware.vendor"] == ["summary.system_vendor"]
    assert matches["host.identity.hostname"] == ["facts.ansible_nodename"]
    assert matches["host.storage.device.model"] == [
        "facts.ansible_devices.*.model"
    ]
    assert matches["host.storage.device.vendor"] == [
        "facts.ansible_devices.*.vendor"
    ]
    assert matches["host.hardware.component.name"] == [
        "facts.ansible_net_chassis_inventory.*.name"
    ]
    assert not any(
        "some_vendor_magic" in path
        for definition in merged.fields.values()
        for binding in definition.bindings.values()
        for path in binding.result_paths
    )


# Regression case: flatten paths keeps physical and virtual interfaces as dimensions.
def test_flatten_paths_keeps_physical_and_virtual_interfaces_as_dimensions() -> None:
    paths = {
        path
        for path, _ in _flatten_paths(
            {
                "facts": {
                    "ansible_eno1": {
                        "device": "eno1",
                        "ipv4": {"address": "192.0.2.10"},
                        "macaddress": "00:11:22:33:44:55",
                    },
                    "ansible_veth123": {
                        "device": "veth123",
                        "ipv6": [{"address": "fe80::1"}],
                    },
                    "ansible_default_ipv4": {
                        "address": "192.0.2.10",
                        "interface": "eno1",
                    },
                    "ansible_devices": {"sda": {"model": "Example Disk"}},
                }
            }
        )
    }

    assert "facts.ansible_*.ipv4.address" in paths
    assert "facts.ansible_*.ipv6.*.address" in paths
    assert "facts.ansible_*.macaddress" in paths
    assert "facts.ansible_default_ipv4.address" in paths
    assert "facts.ansible_devices.*.model" in paths
    assert not any("eno1" in path or "veth123" in path for path in paths)


# Regression case: unmapped ambiguous leaf is reported for review.
def test_unmapped_ambiguous_leaf_is_reported_for_review() -> None:
    catalog = SemanticFieldCatalog.load_default()
    census = {
        "sources": {
            "redis": {
                "fields": [
                    {
                        "path": "facts.vendor_component.address",
                        "host_count": 2,
                        "types": {"str": 2},
                    }
                ]
            }
        }
    }

    candidates = _unmapped_candidates(catalog, census, _bootstrap_matches(catalog, census))

    assert candidates == [
        {
            "raw_path": "facts.vendor_component.address",
            "suggested_field_id": "host.discovered.address",
            "observed_types": {"str": 2},
            "host_count": 2,
            "status": "needs_review",
        }
    ]


# Regression case: generated catalog omits schema defaults.
def test_generated_catalog_omits_schema_defaults(tmp_path) -> None:
    catalog = SemanticFieldCatalog.load_default()
    output = tmp_path / "semantic-fields.generated.yml"

    _atomic_yaml_write(output, catalog.document)

    text = output.read_text(encoding="utf-8")
    assert "collector: ''" not in text
    assert "reject_values:" not in text
    assert SemanticFieldCatalog.load(output).sha256 == catalog.sha256


# Regression case: bootstrap accepts explicit export path.
def test_bootstrap_accepts_explicit_export_path() -> None:
    args = _parser().parse_args(
        ["bootstrap", "--write", "--output", "/tmp/semantic-fields.yml"]
    )

    assert args.write is True
    assert args.output == "/tmp/semantic-fields.yml"


# Regression case: bootstrap exports without modifying configured catalog.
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

    # Set up the test scenario for census environment.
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


# Regression case: semantic name normalization.
@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("Disk space", "disk_space"),
        ("host.memory.total", "host_memory_total"),
    ],
)
def test_semantic_name_normalization(raw: str, normalized: str) -> None:
    assert normalize_semantic_name(raw) == normalized
