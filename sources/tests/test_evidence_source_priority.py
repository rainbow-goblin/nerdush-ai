"""Focused planner tests that do not require the full LangChain service runtime."""

from nerdush.agent.context_broker import (
    CollectorRegistry,
    InformationRequest,
    RequestUnderstanding,
    normalize_inventory_source_selection,
    understanding_prompt_prefix,
)


def _need(*fields: str) -> RequestUnderstanding:
    return RequestUnderstanding(
        request_type="infrastructure_query",
        seed_entities=["a-vm", "b-vm"],
        information_needed=[InformationRequest(
            information_kind="hardware", requested_fields=list(fields)
        )],
    )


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


def test_redis_covers_resource_fields_without_ssh() -> None:
    calls = CollectorRegistry().plan(
        _need("vcpu", "ram", "storage", "ip"),
        host_cards={"a-vm": _card(), "b-vm": _card()},
    )
    assert len(calls) == 8
    assert all(call.source_tier == "redis" for call in calls)
    assert {call.arguments["hosts"] for call in calls} == {"a-vm", "b-vm"}
    assert not any(call.name.startswith("get_linux_") for call in calls)
    assert any(
        [fallback.name for fallback in call.fallbacks]
        == ["get_snmp_inventory", "get_linux_hardware"]
        for call in calls
    )


def test_config_order_changes_selected_source_and_preserves_fallback() -> None:
    need = RequestUnderstanding(
        seed_entities=["a-vm"],
        information_needed=[InformationRequest(
            information_kind="hardware", requested_fields=["vcpu"]
        )],
    )
    card = {"a-vm": _card(complete=False)}
    selected = CollectorRegistry().plan(need, host_cards=card)
    assert selected[0].name == "get_snmp_inventory"
    assert [call.name for call in selected[0].fallbacks] == ["get_linux_hardware"]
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


def test_legacy_model_paths_are_removed_before_route_paths_are_merged() -> None:
    need = _need("ram")
    need.information_needed[0].data_paths = ["hardware.live"]
    cleaned = normalize_inventory_source_selection(need)
    assert cleaned.information_needed[0].data_paths == []
    assert "Do not choose collectors, protocols, or data_paths" in understanding_prompt_prefix()
