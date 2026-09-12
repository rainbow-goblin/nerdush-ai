import json
from dataclasses import dataclass

import pytest

from nerdush.agent.context_broker import (
    CollectorRegistry,
    ContextPacker,
    InformationRequest,
    RequestUnderstanding,
    context_window_notice,
    explicit_dynamic_data_paths,
    parse_understanding,
    understanding_destination,
    with_explicit_dynamic_requirements,
)
from nerdush.routing.linguistic_backend import AnalyzedToken


@dataclass
class _Entry:
    evidence_id: str
    evidence_ref: str
    name: str
    source: str
    target: str
    payload: str
    payload_hash: str = "hash"
    status: str = "ok"
    fetched_at: float = 1.0
    fresh_until: float = 2.0
    visible_to_model: bool = True


def test_model_understanding_accepts_plain_or_fenced_json() -> None:
    payload = {
        "request_type": "root_cause_analysis",
        "objective": "Find the common cause",
        "complexity": "deep",
        "confidence": 0.9,
        "information_needed": [
            {
                "subject": "app-api",
                "information_kind": "network_path",
                "reason": "Correlate the remote path with service latency",
            }
        ],
    }
    plain = parse_understanding(json.dumps(payload))
    fenced = parse_understanding(f"```json\n{json.dumps(payload)}\n```")
    assert plain == fenced
    assert plain.is_investigation
    assert understanding_destination(plain) == "tool_agent"


def test_prose_is_not_accepted_as_a_routing_decision() -> None:
    with pytest.raises(ValueError):
        parse_understanding("This looks like an incident investigation.")


def test_host_card_fetch_branch_drives_collector_selection() -> None:
    understanding = RequestUnderstanding(
        request_type="network_diagnostics",
        objective="Find packet loss",
        seed_entities=["sw-remote"],
        information_needed=[
            InformationRequest(
                subject="sw-remote",
                information_kind="interface_health",
                reason="Inspect link counters",
            )
        ],
    )
    card = {
        "volatile": {
            "interface_traffic": {
                "state": "fetch",
                "candidates": [
                    {
                        "tool": "get_junos_interfaces",
                        "arguments": {"device": "sw-remote"},
                    }
                ],
            }
        }
    }
    calls = CollectorRegistry().plan(understanding, host_card=card)
    assert [(item.name, item.arguments) for item in calls] == [
        ("get_junos_interfaces", {"device": "sw-remote"})
    ]


def test_information_need_fans_out_across_multiple_seed_entities() -> None:
    understanding = RequestUnderstanding(
        request_type="root_cause_analysis",
        objective="Correlate service latency with a remote network fault",
        seed_entities=["app-api", "sw-remote"],
        information_needed=[
            InformationRequest(
                subject="the end-to-end path",
                information_kind="network_path",
                reason="Compare both ends of the dependency path",
            )
        ],
    )
    calls = CollectorRegistry().plan(understanding)
    assert {
        (item.name, item.arguments.get("asset") or item.arguments.get("target"))
        for item in calls
    } == {
        ("get_topology_subgraph", "app-api"),
        ("run_network_probe", "app-api"),
        ("get_topology_subgraph", "sw-remote"),
        ("run_network_probe", "sw-remote"),
    }


def test_context_packer_keeps_multiple_targets_and_names_pending_parts() -> None:
    entries = [
        _Entry("E1", "req:E1", "get_host_context", "checkmk", "app", "A" * 900),
        _Entry(
            "E2",
            "req:E2",
            "get_junos_interfaces",
            "netconf",
            "sw-remote",
            "B" * 900,
        ),
    ]
    package = ContextPacker(chars_per_token=3.0, part_tokens=100).pack(
        entries, budget_tokens=500
    )
    assert {item.target for item in package.manifest.items} == {"app", "sw-remote"}
    assert package.loaded_refs
    assert package.pending_refs
    assert package.manifest.overflow is True
    assert "pending_parts=" in package.text
    assert "req:E2:part:" in package.text


def test_context_packer_never_exposes_runtime_only_evidence() -> None:
    hidden = _Entry(
        "E1", "req:E1", "get_pfsense_config", "pfsense", "pf01", "secret"
    )
    hidden.visible_to_model = False
    package = ContextPacker().pack([hidden], budget_tokens=2_000)
    assert package.manifest.items == []
    assert "secret" not in package.text


def test_context_metadata_cannot_overrun_a_tiny_budget() -> None:
    entry = _Entry(
        "E1", "req:E1", "get_host_context", "checkmk", "node1", "A" * 900
    )
    package = ContextPacker(chars_per_token=3.0, part_tokens=100).pack(
        [entry], budget_tokens=8
    )
    assert package.text == ""
    assert package.loaded_refs == ()
    assert package.pending_refs


def test_larger_window_notice_is_explicit_not_silent() -> None:
    entry = _Entry(
        "E1", "req:E1", "search_linux_log_anomalies", "linux", "node1", "X" * 6000
    )
    package = ContextPacker(chars_per_token=3.0, part_tokens=200).pack(
        [entry], budget_tokens=500
    )
    notice = context_window_notice(package, model_context_length=2_048)
    assert "cannot hold all relevant evidence" in notice
    assert "subsequent passes" in notice


def test_already_loaded_parts_are_not_repeated() -> None:
    entry = _Entry("E1", "req:E1", "get_host_context", "checkmk", "node1", "A" * 900)
    packer = ContextPacker(chars_per_token=3.0, part_tokens=100)
    first = packer.pack([entry], budget_tokens=1_000)
    second = packer.pack(
        [entry], budget_tokens=1_000, already_loaded=first.loaded_refs
    )
    assert second.loaded_refs == first.loaded_refs
    assert "result=\n" not in second.text



def _dynamic_passport() -> dict:
    return {
        "volatile": {
            "zfs_datasets": {
                "state": "fetch",
                "data_path": "zfs.datasets",
                "collection_policy": "mandatory_when_requested",
                "candidates": [
                    {
                        "tool": "get_linux_zfs",
                        "arguments": {"host": "node2", "view": "datasets"},
                    }
                ],
            },
            "zfs_snapshots": {
                "state": "fetch",
                "data_path": "zfs.snapshots",
                "collection_policy": "mandatory_when_requested",
                "candidates": [
                    {
                        "tool": "get_linux_zfs",
                        "arguments": {"host": "node2", "view": "snapshots"},
                    }
                ],
            },
            "pressure": {
                "state": "fetch",
                "data_path": "diagnostics.pressure",
                "collection_policy": "mandatory_when_requested",
                "candidates": [
                    {
                        "tool": "get_linux_diagnostics",
                        "arguments": {
                            "host": "node2",
                            "diagnostic": "pressure",
                        },
                    }
                ],
            },
        }
    }


class _StubRouter:
    """Stands in for NlpRouter, returning pre-lemmatized synthetic tokens."""

    def __init__(self, rows: list[tuple[str, str, str]]) -> None:
        self._rows = rows

    async def analyze(self, language: str, text: str):
        class _Doc:
            tokens = tuple(
                AnalyzedToken(text_, lemma, upos, head=0, deprel="root")
                for text_, lemma, upos in self._rows
            )

        return _Doc()


@pytest.mark.asyncio
async def test_explicit_dynamic_wording_becomes_runtime_requirement() -> None:
    datasets = _StubRouter(
        [("Show", "show", "VERB"), ("datasets", "dataset", "NOUN")]
    )
    assert await explicit_dynamic_data_paths(
        datasets, "en", "Show datasets on node2"
    ) == ("zfs.datasets",)

    pool = _StubRouter(
        [("zpool", "zpool", "NOUN"), ("options", "pool", "NOUN")]
    )
    assert await explicit_dynamic_data_paths(pool, "en", "Show zpool options") == (
        "zfs.pool_properties",
    )

    lines = _StubRouter(
        [("lines", "line", "NOUN"), ("syslog", "syslog", "NOUN")]
    )
    assert await explicit_dynamic_data_paths(
        lines, "en", "Show all info lines from syslog"
    ) == ("logs.system.lines",)


@pytest.mark.asyncio
async def test_code_requirements_cannot_be_omitted_by_model_understanding() -> None:
    original = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="Show datasets",
        seed_entities=["node2"],
        information_needed=[],
    )
    merged = await with_explicit_dynamic_requirements(
        original,
        "Show datasets on node2",
        router=_StubRouter(
            [("Show", "show", "VERB"), ("datasets", "dataset", "NOUN")]
        ),
        language="en",
        target="node2",
    )
    assert original.information_needed == []
    assert merged.information_needed[0].information_kind == "dynamic_data"
    assert merged.information_needed[0].data_paths == ["zfs.datasets"]
    assert merged.information_needed[0].priority == 100


def test_named_dynamic_paths_drive_mandatory_collectors() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="Show ZFS datasets and snapshots",
        seed_entities=["node2"],
        information_needed=[
            InformationRequest(
                subject="node2",
                target="node2",
                information_kind="dynamic_data",
                data_paths=["zfs.datasets", "zfs.snapshots"],
                priority=100,
            )
        ],
    )
    calls = CollectorRegistry().plan(
        understanding,
        host_card=_dynamic_passport(),
    )
    assert [(call.name, call.data_path, call.required) for call in calls] == [
        ("get_linux_zfs", "zfs.datasets", True),
        ("get_linux_zfs", "zfs.snapshots", True),
    ]
    assert CollectorRegistry.unresolved_data_paths(understanding, calls) == []


def test_wildcard_paths_expand_and_unresolved_paths_fail_closed() -> None:
    understanding = RequestUnderstanding(
        request_type="incident_investigation",
        objective="Inspect diagnostics",
        seed_entities=["node2"],
        information_needed=[
            InformationRequest(
                subject="node2",
                information_kind="dynamic_data",
                data_paths=["diagnostics.*", "zfs.performance"],
            )
        ],
    )
    calls = CollectorRegistry().plan(
        understanding,
        host_card=_dynamic_passport(),
    )
    assert [(call.name, call.data_path) for call in calls] == [
        ("get_linux_diagnostics", "diagnostics.pressure")
    ]
    assert CollectorRegistry.unresolved_data_paths(understanding, calls) == [
        "zfs.performance"
    ]
