"""selector must actually filter the status/problems sections it is paired with.

Regression for the 2026-09-07 defect where `inspect_infrastructure(sections=
"status,problems", selector="Memory")` silently ignored `selector` for exactly
those two sections. The model asked for a named service and received every
service on the host (status) or nothing at all when that service happened to
be in OK state (problems), then reported the metric as unavailable even though
it was present, unfiltered, in the payload it already held.
"""

from __future__ import annotations

from nerdush.agent.infrastructure_inspection_tool import _apply_selector_to_outcome


# Set up the test scenario for status outcome.
def _status_outcome(rows: list[list[object]]) -> dict[str, object]:
    return {
        "source_tool": "get_host_context",
        "result": {
            "found": True,
            "host": {"name": "worker10-hpc", "state_name": "UP"},
            "services": {
                "format": "table-v1",
                "columns": ["host_name", "description", "state", "plugin_output"],
                "rows": rows,
            },
        },
    }


# Regression case: status filters to matching service by description.
def test_status_filters_to_matching_service_by_description() -> None:
    outcome = _status_outcome(
        [
            ["worker10-hpc", "Uptime", 0, "Up since ..."],
            ["worker10-hpc", "Memory", 0, "Total virtual memory: 6.22% - 31.3 GiB of 504 GiB"],
            ["worker10-hpc", "Temperature Zone 1", 0, "Temperature: 40 C"],
        ]
    )

    filtered = _apply_selector_to_outcome("status", outcome, "Memory")

    rows = filtered["result"]["services"]["rows"]
    assert len(rows) == 1
    assert "31.3 GiB" in rows[0][3]
    assert filtered["selector_filter"] == {
        "selector": "Memory",
        "matched": 1,
        "total": 3,
    }


# Regression case: status selector match is case insensitive substring.
def test_status_selector_match_is_case_insensitive_substring() -> None:
    outcome = _status_outcome(
        [["worker4-hpc", "Filesystem /var/lib/containerd", 0, "31.72% used"]]
    )

    filtered = _apply_selector_to_outcome("status", outcome, "filesystem")

    assert filtered["selector_filter"]["matched"] == 1


# Regression case: status no match reports zero not an error.
def test_status_no_match_reports_zero_not_an_error() -> None:
    outcome = _status_outcome([["worker4-hpc", "Uptime", 0, "..."]])

    filtered = _apply_selector_to_outcome("status", outcome, "Memory")

    assert filtered["result"]["services"]["rows"] == []
    assert filtered["selector_filter"] == {
        "selector": "Memory",
        "matched": 0,
        "total": 1,
    }


# Regression case: status cache pointer gets an actionable hint instead of data.
def test_status_cache_pointer_gets_an_actionable_hint_instead_of_data() -> None:
    outcome = {
        "source_tool": "get_host_context",
        "result": {
            "cache_hit": True,
            "evidence_id": "E6",
            "message": (
                "Exact fresh tool result already supplied earlier in this "
                "request; reuse that evidence instead of requesting it again."
            ),
        },
    }

    filtered = _apply_selector_to_outcome("status", outcome, "Memory")

    assert filtered["result"]["evidence_id"] == "E6"
    assert "'Memory'" in filtered["result"]["message"]
    assert "do not report it as unavailable" in filtered["result"]["message"]


# Regression case: problems filters list by description.
def test_problems_filters_list_by_description() -> None:
    outcome = {
        "source_tool": "get_problem_services",
        "result": [
            {
                "host_name": "worker4-hpc",
                "description": "Memory",
                "plugin_output": "Total virtual memory: 5.58% - 21.1 GiB of 378 GiB",
            }
        ],
    }

    filtered = _apply_selector_to_outcome("problems", outcome, "Memory")

    assert len(filtered["result"]) == 1
    assert filtered["selector_filter"] == {
        "selector": "Memory",
        "matched": 1,
        "total": 1,
    }


# Regression case: problems empty list gets ok state hint not silence.
def test_problems_empty_list_gets_ok_state_hint_not_silence() -> None:
    outcome = {"source_tool": "get_problem_services", "result": []}

    filtered = _apply_selector_to_outcome("problems", outcome, "Memory")

    assert filtered["result"] == []
    assert filtered["selector_filter"] == {
        "selector": "Memory",
        "matched": 0,
        "total": 0,
    }


# Regression case: sections without selector semantics pass through unchanged.
def test_sections_without_selector_semantics_pass_through_unchanged() -> None:
    outcome = {"source_tool": "get_topology_subgraph", "result": {"nodes": []}}

    filtered = _apply_selector_to_outcome("topology", outcome, "Memory")

    assert filtered == outcome


# Regression case: empty selector is a no op.
def test_empty_selector_is_a_no_op() -> None:
    outcome = _status_outcome([["worker4-hpc", "Memory", 0, "..."]])

    filtered = _apply_selector_to_outcome("status", outcome, "")

    assert filtered == outcome
