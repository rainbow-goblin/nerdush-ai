"""Focused planner tests that do not require the full LangChain service runtime."""

import json

from nerdush.agent.context_broker import (
    CollectorCall,
    InformationRequest,
    RequestUnderstanding,
    collector_payload_covers_expected_field,
    normalize_inventory_source_selection,
    understanding_prompt_prefix,
)
from nerdush.semantic_catalog import SemanticFieldCatalog


# Set up the test scenario for need.
def _need(*fields: str) -> RequestUnderstanding:
    return RequestUnderstanding(
        request_type="infrastructure_query",
        seed_entities=["a-vm", "b-vm"],
        information_needed=[InformationRequest(
            information_kind="hardware", requested_fields=list(fields)
        )],
    )


# Set up the test scenario for card.
def _card(*, complete: bool = True) -> dict:
    return {
        "facts": {
            "processor_vcpus": {"state": "value", "value": 8},
            "memtotal_mb": {"state": "value", "value": 24031},
            "devices": {"state": "value", "value": {"sda": {"size": "100 GB"}}},
        } if complete else {"state": "not_implemented"},
        "volatile": {"hardware_live": {
            "state": "fetch", "data_path": "hardware.live",
            "candidates": [
                {"source": "linux_ssh", "tool": "get_linux_hardware", "arguments": {}},
                {"source": "snmp", "tool": "get_snmp_inventory", "arguments": {}},
            ],
        }},
    }


# Regression case: legacy model paths are removed before route paths are merged.
def test_legacy_model_paths_are_removed_before_route_paths_are_merged() -> None:
    need = _need("ram")
    need.information_needed[0].data_paths = ["hardware.live"]
    cleaned = normalize_inventory_source_selection(need)
    assert cleaned.information_needed[0].data_paths == []
    assert "Leave data_paths empty" in understanding_prompt_prefix()


# Regression case: understanding keeps atomic fields and generic source policy.
def test_understanding_keeps_atomic_fields_and_generic_source_policy() -> None:
    mixed = RequestUnderstanding(
        request_type="infrastructure_query",
        seed_entities=["a-vm"],
        information_needed=[InformationRequest(
            information_kind="current_state",
            requested_fields=["status", "vcpu", "ram", "storage"],
            parameters={"requires_live_evidence": True},
        )],
    )

    normalized = normalize_inventory_source_selection(mixed)

    assert len(normalized.information_needed) == 1
    assert normalized.information_needed[0].requested_fields == [
        "status", "vcpu", "ram", "storage"
    ]
    assert normalized.information_needed[0].parameters["requires_live_evidence"] is True
    prompt = understanding_prompt_prefix(
        semantic_fields=SemanticFieldCatalog.load_default().prompt_contract()
    )
    assert "Describe only the semantic information contract" in prompt
    assert "planner owns all source selection and collection mechanics" in prompt
    assert "host.filesystem.capacity" in prompt
    assert "get_linux_storage" not in prompt
    for forbidden in ("Redis", "Check_MK", "SNMP", "NETCONF", "SSH"):
        assert forbidden not in prompt


# Regression case: successful but incomplete payload does not satisfy field.
def test_successful_but_incomplete_payload_does_not_satisfy_field() -> None:
    ram = CollectorCall(
        name="get_linux_hardware",
        arguments={"host": "a-vm"},
        information_kind="hardware",
        reason="RAM requested",
        expected_field="ram",
    )
    incomplete = json.dumps({
        "data": {"logical_cpu_count": 8, "cpu_model": "Xeon"}
    })
    complete = json.dumps({"results": [{"memory_mb": 24031}]})

    assert not collector_payload_covers_expected_field(ram, incomplete)
    assert collector_payload_covers_expected_field(ram, complete)


# Regression case: storage field accepts flattened inventory paths.
