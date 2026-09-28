import json
from types import SimpleNamespace

from nerdush.agent.evidence_correlation import correlate_switch_ports


# Set up the test scenario for entry.
def _entry(name, evidence_id, arguments, payload):
    return SimpleNamespace(
        name=name,
        evidence_id=evidence_id,
        arguments=arguments,
        payload=json.dumps(payload),
        status="ok",
    )


# Set up the test scenario for table.
def _table(columns, rows):
    return {"format": "table-v1", "columns": columns, "rows": rows}


# Regression case: switch port correlation joins exact ifindex and vlan membership.
def test_switch_port_correlation_joins_exact_ifindex_and_vlan_membership() -> None:
    host = "ex4550-01"
    physical = [
        {
            "name": name,
            "oper-status": status,
            "logical-interface": {
                "name": f"{name}.0",
                "address-family": address_family,
            },
        }
        for name, status, address_family in (
            ("xe-0/0/6", "up", {"address-family-name": "eth-switch"}),
            ("xe-0/0/10", "up", {"address-family-name": "eth-switch"}),
            ("xe-0/0/18", "up", {"address-family-name": "eth-switch"}),
            ("xe-0/0/30", "up", {"ae-bundle-name": "ae0.0"}),
            ("xe-0/1/7", "up", {"address-family-name": "eth-switch"}),
            ("xe-0/0/4", "down", {"address-family-name": "eth-switch"}),
        )
    ]
    vlans = [
        {
            "vlan-name": "bb-vlan",
            "vlan-tag": "22",
            "vlan-detail": {
                "vlan-member-list": {
                    "vlan-member": _table(
                        ["vlan-member-interface"],
                        [["ae0.0*"], ["xe-0/1/7.0*"]],
                    )
                }
            },
        },
        {
            "vlan-name": "bioinf-vlan",
            "vlan-tag": "55",
            "vlan-detail": {
                "vlan-member-list": {
                    "vlan-member": _table(
                        ["vlan-member-interface"],
                        [["ae0.0*"], ["xe-0/0/6.0*"], ["xe-0/0/10.0*"]],
                    )
                }
            },
        },
        {
            "vlan-name": "k8s-vlan",
            "vlan-tag": "70",
            "vlan-detail": {
                "vlan-member-list": {
                    "vlan-member": _table(
                        ["vlan-member-interface"],
                        [["ae0.0*"], ["xe-0/0/18.0*"], ["xe-0/1/7.0*"]],
                    )
                }
            },
        },
        {
            "vlan-name": "back-vlan",
            "vlan-tag": "254",
            "vlan-detail": {
                "vlan-member-list": {
                    "vlan-member": {"vlan-member-interface": "ae0.0*"}
                }
            },
        },
    ]
    snmp_rows = [
        [550, "xe-0/0/6.0"],
        [639, "xe-0/0/10.0"],
        [650, "xe-0/0/18.0"],
        [562, "xe-0/0/30.0"],
        [522, "xe-0/1/7.0"],
        [584, "xe-0/0/4.0"],
    ]
    neighbors = [
        {"local_port_number": "550", "remote_system": "ceph-node3"},
        {"local_port_number": "639", "remote_system": "pve3"},
        {"local_port_number": "650", "remote_system": "pve2"},
        {"local_port_number": "562", "remote_system": "junos-314"},
        {"local_port_number": "522", "remote_system": "worker5-hpc"},
        {
            "local_port_number": "522",
            "remote_chassis": "0xa036bcce92b5",
        },
        {"local_port_number": "584", "remote_system": "must-be-excluded"},
    ]
    entries = [
        _entry(
            "get_junos_interfaces",
            "E3",
            {"host": host},
            {"data": {"interface-information": {"physical-interface": physical}}},
        ),
        _entry(
            "get_junos_diagnostics",
            "E5",
            {
                "host": host,
                "diagnostic": "operational_rpc",
                "selector": "get-vlan-information",
                "force_refresh": True,
            },
            {"data": {"vlan-information": {"vlan": vlans}}},
        ),
        _entry(
            "get_snmp_interfaces",
            "E6",
            {"host": host},
            {"interfaces": _table(["index", "name"], snmp_rows)},
        ),
        _entry(
            "get_snmp_standard",
            "E7",
            {"host": host, "operation": "neighbors"},
            {"data": neighbors},
        ),
    ]

    result = correlate_switch_ports(entries, host=host)
    rows = {row["port"]: row for row in result["rows"]}

    assert result["row_count"] == 5
    assert "xe-0/0/4" not in rows
    assert [item["id"] for item in rows["xe-0/0/6"]["vlans"]] == ["55"]
    assert [item["id"] for item in rows["xe-0/0/10"]["vlans"]] == ["55"]
    assert [item["id"] for item in rows["xe-0/0/18"]["vlans"]] == ["70"]
    assert [item["id"] for item in rows["xe-0/1/7"]["vlans"]] == ["22", "70"]
    assert rows["xe-0/1/7"]["connected_hosts"] == ["worker5-hpc"]
    assert rows["xe-0/1/7"]["unidentified_neighbor_count"] == 1
    assert [item["id"] for item in rows["xe-0/0/30"]["vlans"]] == [
        "22",
        "55",
        "70",
        "254",
    ]
    assert rows["xe-0/0/30"]["vlan_via_bundle"] == "ae0"
    assert result["source_evidence_ids"] == {
        "interfaces": "E3",
        "vlans": "E5",
        "snmp_interfaces": "E6",
        "lldp_neighbors": "E7",
    }


# Regression case: switch port correlation requires all four sources.
def test_switch_port_correlation_requires_all_four_sources() -> None:
    assert correlate_switch_ports([], host="ex4550-01") == {}
