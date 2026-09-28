"""Focused planner tests that do not require the full LangChain service runtime."""

import json

from nerdush.agent.context_broker import (
    CollectorCall,
    CollectorRegistry,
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


# Regression case: redis covers resource fields without ssh.
def test_redis_covers_resource_fields_without_ssh() -> None:
    calls = CollectorRegistry().plan(
        _need("vcpu", "ram", "storage", "ip"),
        host_cards={"a-vm": _card(), "b-vm": _card()},
    )
    assert len(calls) == 2
    assert all(call.source_tier == "redis" for call in calls)
    assert {call.arguments["hosts"] for call in calls} == {"a-vm,b-vm"}
    assert all(call.targets == ("a-vm", "b-vm") for call in calls)
    assert not any(call.name.startswith("get_linux_") for call in calls)
    assert any(
        {fallback.name for fallback in call.fallbacks}
        == {"get_snmp_inventory", "get_linux_hardware"}
        for call in calls
    )
    network = next(call for call in calls if call.name == "get_network_inventory")
    assert network.semantic_fields == (
        "host.cpu.logical_count",
        "host.memory.total",
        "host.network.primary_ip",
    )
    assert network.arguments["fields"] == "processor_vcpus,memory_mb,primary_ip"


# Regression case: resolved fleet plan is bounded by collectors not host count.
def test_resolved_fleet_plan_is_bounded_by_collectors_not_host_count() -> None:
    targets = tuple(f"dev-{index}-vm" for index in range(14))
    need = RequestUnderstanding(
        request_type="infrastructure_query",
        seed_entities=list(targets),
        information_needed=[InformationRequest(
            information_kind="current_state",
            requested_fields=[
                "hostname", "status", "vcpu", "ram", "disk_space", "ip"
            ],
        )],
    )
    cards = {
        host: {
            "volatile": {
                "filesystem_usage": {
                    "state": "fetch",
                    "data_path": "host.volatile.filesystem_usage",
                    "candidates": [{
                        "source": "checkmk",
                        "tool": "get_host_context",
                        "arguments": {"host": host},
                    }],
                }
            },
            "storage": {
                "summary": {
                    "state": "fetch",
                    "data_path": "storage.summary",
                    "candidates": [{
                        "source": "linux_ssh",
                        "tool": "get_linux_storage",
                        "arguments": {"host": host},
                    }],
                }
            },
        }
        for host in targets
    }

    calls = CollectorRegistry().plan(
        need, host_cards=cards, resolved_targets=targets
    )

    assert [call.name for call in calls] == [
        "get_network_inventory",
        "query_hardware_inventory",
        "query_infrastructure",
    ]
    assert calls[0].arguments["hosts"] == ",".join(targets)
    assert calls[1].arguments["hosts"] == ",".join(targets)
    assert calls[2].targets == targets
    assert sum(
        fallback.source_tier == "ssh"
        for call in calls
        for fallback in call.fallbacks
    ) == 14


# Regression case: config order changes selected source and preserves fallback.
def test_config_order_changes_selected_source_and_preserves_fallback() -> None:
    need = RequestUnderstanding(
        seed_entities=["a-vm"],
        information_needed=[InformationRequest(
            information_kind="hardware", requested_fields=["vcpu"]
        )],
    )
    card = {"a-vm": _card(complete=False)}
    selected = CollectorRegistry().plan(need, host_cards=card)
    assert selected[0].name == "get_network_inventory"
    assert [call.name for call in selected[0].fallbacks] == [
        "get_snmp_inventory", "get_linux_hardware"
    ]
    ssh_first = CollectorRegistry(
        source_priority=("ssh", "redis", "checkmk", "snmp_netconf")
    ).plan(need, host_cards=card)
    assert ssh_first[0].name == "get_linux_hardware"
    assert not any(call.name == "get_linux_hardware" for call in CollectorRegistry().plan(
        need, host_cards={"a-vm": _card()}
    ))
    redis_first = CollectorRegistry().plan(
        need, host_cards={"a-vm": _card()}
    )
    assert redis_first[0].name == "get_network_inventory"
    assert [call.name for call in redis_first[0].fallbacks] == [
        "get_snmp_inventory", "get_linux_hardware"
    ]
    snmp_first = CollectorRegistry(
        source_priority=("snmp_netconf", "redis", "checkmk", "ssh")
    ).plan(need, host_cards={"a-vm": _card()})
    assert snmp_first[0].name == "get_snmp_inventory"
    assert [call.name for call in snmp_first[0].fallbacks] == [
        "get_network_inventory", "get_linux_hardware"
    ]


# Regression case: all available storage sources remain in priority chain.
def test_all_available_storage_sources_remain_in_priority_chain() -> None:
    card = {
        "volatile": {
            "filesystem_usage": {
                "state": "fetch",
                "data_path": "host.volatile.filesystem_usage",
                "candidates": [
                    {
                        "source": "checkmk",
                        "tool": "get_host_context",
                        "arguments": {"host": "a-vm"},
                    }
                ],
            }
        },
        "storage": {
            "snmp": {
                "state": "fetch",
                "data_path": "storage.snmp",
                "candidates": [
                    {
                        "source": "snmp",
                        "tool": "get_snmp_standard",
                        "arguments": {"host": "a-vm", "operation": "storage"},
                    }
                ],
            },
            "summary": {
                "state": "fetch",
                "data_path": "storage.summary",
                "candidates": [
                    {
                        "source": "linux_ssh",
                        "tool": "get_linux_storage",
                        "arguments": {"host": "a-vm"},
                    }
                ],
            },
        },
    }
    need = RequestUnderstanding(
        seed_entities=["a-vm"],
        information_needed=[
            InformationRequest(
                information_kind="hardware", requested_fields=["disk_space"]
            )
        ],
    )

    call = CollectorRegistry().plan(need, host_cards={"a-vm": card})[0]

    assert [call.name, *(item.name for item in call.fallbacks)] == [
        "query_hardware_inventory",
        "get_host_context",
        "get_snmp_standard",
        "get_linux_storage",
    ]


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


# Regression case: mixed legacy need plans status and all resource fields.
def test_mixed_legacy_need_plans_status_and_all_resource_fields() -> None:
    mixed = RequestUnderstanding(
        seed_entities=["a-vm"],
        information_needed=[InformationRequest(
            information_kind="current_state",
            requested_fields=["status", "vcpu", "ram", "storage"],
            parameters={"requires_live_evidence": True},
        )],
    )

    calls = CollectorRegistry().plan(mixed, host_cards={"a-vm": _card()})

    assert {field for call in calls for field in call.semantic_fields} == {
        "host.cpu.logical_count",
        "host.memory.total",
        "host.filesystem.capacity",
        "host.monitoring.status",
    }
    assert {call.data_path for call in calls} == {
        "inventory.semantic.batch",
        "inventory.semantic.host.filesystem.capacity",
        "inventory.semantic.host.monitoring.status",
    }
    assert any(call.name == "query_infrastructure" for call in calls)
    assert all(
        call.source_tier == "redis"
        for call in calls
        if call.expected_field != "host.monitoring.status"
    )


# Regression case: understand disk space alias is planned from retained inventory.
def test_understand_disk_space_alias_is_planned_from_retained_inventory() -> None:
    need = RequestUnderstanding(
        seed_entities=["a-vm"],
        information_needed=[InformationRequest(
            information_kind="hardware",
            requested_fields=["vcpu", "ram", "disk_space"],
        )],
    )

    calls = CollectorRegistry().plan(need, host_cards={"a-vm": _card()})

    assert {field for call in calls for field in call.semantic_fields} == {
        "host.cpu.logical_count",
        "host.filesystem.capacity",
        "host.memory.total",
    }
    storage = next(
        call
        for call in calls
        if call.expected_field == "host.filesystem.capacity"
    )
    assert storage.name == "query_hardware_inventory"
    assert storage.source_tier == "redis"
    assert "ansible_mounts.*.mount" in storage.arguments["paths"]
    assert not any(call.name == "get_hardware_inventory" for call in calls)


# Regression case: resource field aliases are configurable without changing understand.
def test_resource_field_aliases_are_configurable_without_changing_understand() -> None:
    catalog = SemanticFieldCatalog.load_default()
    document = catalog.document.model_copy(deep=True)
    document.fields["host.filesystem.capacity"].aliases.append(
        "volume_provisioned_size"
    )
    registry = CollectorRegistry(
        semantic_catalog=SemanticFieldCatalog(document)
    )
    need = _need("volume-provisioned-size")

    calls = registry.plan(need, host_cards={"a-vm": _card(), "b-vm": _card()})

    assert len(calls) == 1
    assert all(
        call.semantic_fields == ("host.filesystem.capacity",) for call in calls
    )
    assert all(call.name == "query_hardware_inventory" for call in calls)
    assert calls[0].arguments["hosts"] == "a-vm,b-vm"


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
def test_storage_field_accepts_flattened_inventory_paths() -> None:
    storage = CollectorCall(
        name="query_hardware_inventory",
        arguments={"hosts": "a-vm"},
        information_kind="hardware",
        reason="storage requested",
        expected_field="storage",
    )
    payload = json.dumps({
        "results": [{"values": {"ansible_mounts.0.size_total": 51_539_607_552}}]
    })

    assert collector_payload_covers_expected_field(storage, payload)
