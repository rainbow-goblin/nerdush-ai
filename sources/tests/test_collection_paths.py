"""A declared data path must lead to the collector that returns the evidence."""

from nerdush.agent.context_broker import (
    CollectorRegistry,
    InformationRequest,
    RequestUnderstanding,
)
from nerdush.topology.card import (
    build_host_passport,
    passport_fetch_contracts,
    passport_inspection_data_paths,
)


def _passport(platform: str, *, snmp: bool = False):
    return build_host_passport({
        "name": "audit-switch", "id": "host:audit-switch", "type": "host",
        "attributes": {
            "nerdush": {"platform": platform},
            "probes": {"snmp": {"available": snmp}},
        },
    })


def test_chassis_requested_as_diagnostic_reaches_existing_netconf_collector() -> None:
    card = _passport("junos", snmp=True)
    understanding = RequestUnderstanding(
        request_type="infrastructure_query", objective="inspect chassis",
        seed_entities=["audit-switch"],
        information_needed=[InformationRequest(
            target="audit-switch", information_kind="dynamic_data",
            data_paths=["junos.diagnostics.chassis"],
        )],
    )
    calls = CollectorRegistry().plan(understanding, host_card=card)
    assert [(call.name, call.data_path) for call in calls] == [
        ("get_junos_chassis", "junos.diagnostics.chassis")
    ]
    assert CollectorRegistry.unresolved_data_paths(understanding, calls) == []


def test_supermicro_switch_exposes_system_hardware_interfaces_health_storage_neighbors() -> None:
    card = _passport("snmp")
    contracts = passport_fetch_contracts(card)
    for path in (
        "system.snmp", "hardware.snmp", "network.snmp_interfaces",
        "storage.snmp", "diagnostics.snmp_sensors", "network.snmp_neighbors",
    ):
        assert path in contracts
    assert passport_inspection_data_paths(card, "topology") == ["network.snmp_neighbors"]
    assert passport_inspection_data_paths(card, "interfaces") == ["network.snmp_interfaces"]
