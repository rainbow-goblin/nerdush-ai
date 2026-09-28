from __future__ import annotations

from nerdush.topology.context_audit import (
    audit_fleet_context,
    deduplicate_passports,
    restore_deduplicated_passports,
)


# Set up the test scenario for passport.
def _passport(host: str) -> dict:
    return {
        "schema": "host-card/v1",
        "host": host,
        "identity": {"canonical_name": {"state": "value", "value": host}},
        "capabilities": {
            "inspection": {
                "state": "fetch",
                "data_path": "diagnostics.pressure",
                "description": "x" * 200,
            }
        },
    }


# Regression case: passport subtree deduplication is lossless.
def test_passport_subtree_deduplication_is_lossless() -> None:
    passports = [_passport("node1"), _passport("node2")]
    bundle = deduplicate_passports(passports)
    assert restore_deduplicated_passports(bundle) == passports
    assert bundle["pool"]


# Regression case: context audit compares configured model windows.
def test_context_audit_compares_configured_model_windows() -> None:
    graph = {
        "generation": "topology-test",
        "nodes": [
            {
                "id": "host:node1",
                "type": "host",
                "name": "node1",
                "aliases": [],
                "attributes": {},
                "sources": ["checkmk_livestatus"],
                "evidence": [],
            }
        ],
        "edges": [],
    }
    report = audit_fleet_context(
        graph,
        [_passport("node1")],
        model_context_windows={"small": 128, "modern": 1_000_000},
    )
    assert report["schema"] == "fleet-context-audit/v1"
    assert report["deduplication"]["lossless_round_trip_verified"] is True
    full = report["variants"]["full"]
    assert full["model_windows"]["modern"]["fits"] is True
    assert full["model_windows"]["small"]["fits"] is False
    assert full["prompt_cache"]["placement"] == "stable_prefix"
