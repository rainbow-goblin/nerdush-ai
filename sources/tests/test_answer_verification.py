"""Source-backed numeric checks, including the observed 43-vs-42 failure."""

from __future__ import annotations

import json
from types import SimpleNamespace

from nerdush.agent.answer_verification import verify_numeric_answer


# Set up the test scenario for chassis.
def _chassis() -> SimpleNamespace:
    modules = [
        {"name": f"Xcvr {port}", "description": "SFP+-10G-SR", "serial-number": f"SR{port}"}
        for port in (*range(14), *range(26, 48))
    ]
    modules += [
        {"name": f"Xcvr {port}", "description": "SFP+-10G-CU3M", "serial-number": f"CU{port}"}
        for port in (14, 15, 17, 19, 21, 23)
    ]
    modules.append(
        {"name": "Xcvr 51", "description": "100GBASE-SR4", "serial-number": "QS51"}
    )
    payload = {
        "host": "qfx5110-02",
        "collected_at": "2026-09-24T19:29:43Z",
        "data": {
            "chassis-inventory": {
                "chassis": {
                    "chassis-module": [
                        {"name": "FPC 0", "chassis-sub-module": [
                            {"name": "PIC 0", "chassis-sub-sub-module": modules}
                        ]}
                    ]
                }
            }
        },
    }
    return SimpleNamespace(
        name="get_junos_chassis", status="ok", arguments={"host": "qfx5110-02"},
        payload=json.dumps(payload),
    )


# Group the requested value.
def _group(*, complete: bool = True) -> SimpleNamespace:
    rows = [["sw1", "192.0.2.1"], ["sw2", "192.0.2.2"]]
    payload = {
        "view": "summary", "selector": "group:network_devices",
        "available_hosts": 2, "count": 2, "next_offset": None,
        "coverage": {"complete": complete},
        "hosts": {
            "format": "table-v1", "columns": ["canonical_host", "primary_ip"],
            "rows": rows,
        },
    }
    return SimpleNamespace(
        name="get_network_inventory", status="ok",
        arguments={"selector": "group:network_devices"}, payload=json.dumps(payload),
    )


# Regression case: transceiver wrong total and breakdown are replaced from all modules.
def test_transceiver_wrong_total_and_breakdown_are_replaced_from_all_modules() -> None:
    answer = (
        "qfx5110-02 has 42 installed transceivers.\n\n"
        "| Ports | Type | Quantity |\n|---|---|---:|\n"
        "| xe-0/0/0–14 | SFP+-10G-SR | 15 |\n"
        "| xe-0/0/17,19,21,23 | SFP+-10G-CU3M | 4 |\n"
        "| xe-0/0/26–47 | SFP+-10G-SR | 22 |\n"
        "| et-0/0/51 | 100GBASE-SR4 | 1 |\n"
        "Total: 37 × SFP+-10G-SR, 4 × SFP+-10G-CU3M, 1 × 100GBASE-SR4."
    )
    verified, changed = verify_numeric_answer("Show me GBIC's", answer, [_chassis()])
    assert changed is True
    assert "43 transceivers" in verified
    assert "| SFP+-10G-SR | 36 |" in verified
    assert "| SFP+-10G-CU3M | 6 |" in verified
    assert "| Xcvr 14 | SFP+-10G-CU3M | CU14 |" in verified
    assert "| Xcvr 15 | SFP+-10G-CU3M | CU15 |" in verified
    assert verified.count("| Xcvr ") == 43
    assert "2026-09-24T19:29:43Z" in verified


# Regression case: transceiver checks type totals even when overall total is correct.
def test_transceiver_checks_type_totals_even_when_overall_total_is_correct() -> None:
    answer = "43 installed transceivers. Total: 37 × SFP+-10G-SR, 5 × SFP+-10G-CU3M, 1 × 100GBASE-SR4."
    verified, changed = verify_numeric_answer("Show me GBIC's", answer, [_chassis()])
    assert changed is True
    assert "| SFP+-10G-SR | 36 |" in verified


# Regression case: correct grouped inventory and unrelated numbers remain untouched.
def test_correct_grouped_inventory_and_unrelated_numbers_remain_untouched() -> None:
    answer = (
        "43 installed transceivers.\n| Ports | Type | Quantity |\n"
        "| 0–13 | SFP+-10G-SR | 14 |\n"
        "| 26–47 | SFP+-10G-SR | 22 |\n"
        "| 14–15 | SFP+-10G-CU3M | 2 |\n"
        "| 17,19,21,23 | SFP+-10G-CU3M | 4 |\n"
        "| 51 | 100GBASE-SR4 | 1 |\n"
        "Total: 36 × SFP+-10G-SR, 6 × SFP+-10G-CU3M, 1 × 100GBASE-SR4."
    )
    assert verify_numeric_answer("Show me GBIC's", answer, [_chassis()]) == (answer, False)
    unrelated = "The switch uptime is 42 days."
    assert verify_numeric_answer("Show uptime", unrelated, [_chassis()]) == (unrelated, False)


# Regression case: complete group count is verified and partial data is not overstated.
def test_complete_group_count_is_verified_and_partial_data_is_not_overstated() -> None:
    answer = "All 92 hosts in group network_devices are UP."
    verified, changed = verify_numeric_answer(
        "Show all in Check_MK group network_devices", answer, [_group()]
    )
    assert changed is True
    assert "group:network_devices: 2 hosts" in verified
    assert "| sw1 | 192.0.2.1 |" in verified
    assert "All 92" not in verified
    assert verify_numeric_answer(
        "Show all in Check_MK group network_devices", answer, [_group(complete=False)]
    ) == (answer, False)


# Regression case: same count with missing and duplicate group member is corrected.
def test_same_count_with_missing_and_duplicate_group_member_is_corrected() -> None:
    answer = (
        "All 2 hosts in group network_devices.\n\n"
        "| Host | IP address |\n|---|---|\n"
        "| sw1 | 192.0.2.1 |\n| sw1 | 192.0.2.1 |"
    )
    verified, changed = verify_numeric_answer(
        "Show all in Check_MK group network_devices", answer, [_group()]
    )
    assert changed is True
    assert verified.count("| sw1 |") == 1
    assert "| sw2 | 192.0.2.2 |" in verified


# Regression case: exact group table passes and ambiguous group evidence does not
# correct.
def test_exact_group_table_passes_and_ambiguous_group_evidence_does_not_correct() -> None:
    answer = (
        "All 2 hosts in group network_devices.\n\n"
        "| Host | Host |\n|---|---|\n| sw1 | sw2 |"
    )
    assert verify_numeric_answer(
        "Show all in Check_MK group network_devices", answer, [_group()]
    ) == (answer, False)
    second = _group()
    second_payload = json.loads(second.payload)
    second_payload["hosts"]["rows"][1][0] = "sw3"
    second.payload = json.dumps(second_payload)
    assert verify_numeric_answer(
        "Show all in Check_MK group network_devices", answer, [_group(), second]
    ) == (answer, False)
