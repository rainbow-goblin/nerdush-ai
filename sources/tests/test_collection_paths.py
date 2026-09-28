"""A declared data path must lead to the collector that returns the evidence."""

from nerdush.agent.context_broker import (
    CollectorRegistry,
    InformationRequest,
    RequestUnderstanding,
)
from nerdush.agent.infrastructure_inspection_tool import _diagnostic_choice
from nerdush.topology.card import (
    build_host_passport,
    passport_fetch_contracts,
    passport_inspection_data_paths,
)


# Set up the test scenario for passport.
def _passport(platform: str, *, snmp: bool = False):
    return build_host_passport({
        "name": "audit-switch", "id": "host:audit-switch", "type": "host",
        "attributes": {
            "nerdush": {"platform": platform},
            "probes": {"snmp": {"available": snmp}},
        },
    })


# Regression case: chassis requested as diagnostic reaches existing netconf collector.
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


# Regression case: supermicro switch exposes system hardware interfaces health storage
# neighbors.
def test_supermicro_switch_exposes_system_hardware_interfaces_health_storage_neighbors() -> None:
    card = _passport("snmp")
    contracts = passport_fetch_contracts(card)
    for path in (
        "system.summary", "hardware.live", "network.interfaces", "storage.summary",
        "system.snmp", "hardware.snmp", "network.snmp_interfaces",
        "storage.snmp", "diagnostics.snmp_sensors", "network.snmp_neighbors",
        "diagnostics.vlan_names", "diagnostics.mac_table",
        "diagnostics.snmp_vlan_names", "diagnostics.snmp_mac_table",
    ):
        assert path in contracts
    assert passport_inspection_data_paths(card, "topology") == ["network.snmp_neighbors"]
    assert passport_inspection_data_paths(card, "interfaces") == ["network.interfaces"]
    assert contracts["hardware.live"]["candidates"][0]["tool"] == "get_snmp_inventory"


# Regression case: diagnostic selector reaches exact netconf resource.
def test_diagnostic_selector_reaches_exact_netconf_resource() -> None:
    chosen, parameters = _diagnostic_choice(
        '{"diagnostic":"interface_optics","selector":"xe-0/0/1"}'
    )
    assert chosen == "interface_optics"
    card = _passport("junos")
    assert passport_inspection_data_paths(card, "diagnostics", selector=chosen) == [
        "junos.diagnostics.interface_optics"
    ]
    understanding = RequestUnderstanding(
        request_type="infrastructure_query", objective="check optics",
        seed_entities=["audit-switch"],
        information_needed=[InformationRequest(
            target="audit-switch", information_kind="dynamic_data",
            data_paths=["junos.diagnostics.interface_optics"],
            parameters=parameters,
        )],
    )
    calls = CollectorRegistry().plan(understanding, host_card=card)
    assert len(calls) == 1
    assert calls[0].arguments["selector"] == "xe-0/0/1"
