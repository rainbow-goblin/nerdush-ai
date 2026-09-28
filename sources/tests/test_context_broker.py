import asyncio
import hashlib
import json
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nerdush.agent.context_broker import (
    CollectorRegistry,
    ContextPacker,
    InformationRequest,
    RequestUnderstanding,
    context_window_notice,
    normalize_inventory_source_selection,
    normalize_service_discovery,
    parse_understanding,
    requires_complete_evidence,
    understanding_destination,
    understanding_prompt,
    understanding_prompt_context,
    understanding_prompt_history,
    understanding_prompt_prefix,
    understanding_prompt_request,
    with_route_evidence_requirements,
)
from nerdush.agent.service import AgentService
from nerdush.config import ResilienceSettings, TopologySettings
from nerdush.semantic_catalog import SemanticFieldCatalog
from nerdush.tool_runtime import remember_entry, tool_request_scope
from nerdush.topology.repository import TopologyRepository


# Regression case: unspecified filesystem capacity requests clarification before
# collection.
def test_unspecified_filesystem_capacity_requests_clarification_before_collection() -> None:
    state = {"user_text": "Show disk space", "route_decision": {"destination": "infra_evidence"},
             "request_understanding": {"information_needed": [{
                 "requested_fields": ["host.filesystem.capacity"], "parameters": {},
             }]}}
    assert AgentService._route_after_understanding(state) == "clarification"
    state["request_understanding"]["information_needed"][0]["parameters"] = {"mount": "/"}
    assert AgentService._route_after_understanding(state) == "clarification"
    state["user_text"] = "Show disk space for /"
    assert AgentService._route_after_understanding(state) == "infra"


# Regression case: model cannot invent all filesystems scope.
@pytest.mark.parametrize("text", [
    "Show all development machines with disk space",
    "Покажи все серверы и их дисковое пространство",
    "מה מצב של כל מכונות הפיתוח עם שטח דיסק",
])
def test_model_cannot_invent_all_filesystems_scope(text: str) -> None:
    state = {
        "user_text": text,
        "route_decision": {"destination": "infra_evidence"},
        "request_understanding": {"information_needed": [{
            "requested_fields": ["host.filesystem.capacity"],
            "parameters": {"all_filesystems": True},
        }]},
    }
    assert AgentService._route_after_understanding(state) == "clarification"


# Regression case: explicit itemized filesystem scope is accepted.
@pytest.mark.parametrize("text", [
    "List all filesystems separately",
    "Покажи все точки монтирования отдельно",
    "הצג את כל מערכות הקבצים בנפרד",
])
def test_explicit_itemized_filesystem_scope_is_accepted(text: str) -> None:
    state = {
        "user_text": text,
        "route_decision": {"destination": "infra_evidence"},
        "request_understanding": {"information_needed": [{
            "requested_fields": ["host.filesystem.capacity"],
            "parameters": {"all_filesystems": True},
        }]},
    }
    assert AgentService._route_after_understanding(state) == "infra"


# Regression case: complete evidence request detection remains a planning signal.
def test_complete_evidence_request_detection_remains_a_planning_signal() -> None:
    assert requires_complete_evidence(
        "Не делай вывод по неполным данным: read_evidence_parts для всех refs."
    )
    assert not requires_complete_evidence("Покажи состояние node3")


@dataclass
class _Entry:
    evidence_id: str
    evidence_ref: str
    name: str
    source: str
    target: str
    payload: str
    payload_hash: str = ""
    status: str = "ok"
    fetched_at: float = 1.0
    fresh_until: float = 2.0
    visible_to_model: bool = True
    evidence_kind: str = "model_view"

    # Finish initialization after dataclass fields have been assigned.
    def __post_init__(self) -> None:
        if not self.payload_hash:
            self.payload_hash = hashlib.sha256(self.payload.encode()).hexdigest()


# Regression case: model understanding accepts plain or fenced json.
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


# Regression case: prose is not accepted as a routing decision.
def test_prose_is_not_accepted_as_a_routing_decision() -> None:
    with pytest.raises(ValueError):
        parse_understanding("This looks like an incident investigation.")


# Regression case: unknown understanding requires clarification before evidence.
def test_unknown_understanding_requires_clarification_before_evidence() -> None:
    understanding = RequestUnderstanding(
        request_type="unknown",
        objective="Unresolved request",
        explanation="target or operation is missing",
    )

    assert understanding_destination(understanding) == "clarification"
    assert (
        understanding_destination(
            understanding,
            mandatory_data_paths=("system.summary",),
            requires_live_evidence=True,
        )
        == "clarification"
    )


# Regression case: resolved conversation cannot drop mandatory evidence.
def test_resolved_conversation_cannot_drop_mandatory_evidence() -> None:
    understanding = RequestUnderstanding(
        request_type="conversation",
        objective="Show the current state",
    )

    assert understanding_destination(understanding) == "conversation"
    assert (
        understanding_destination(
            understanding,
            mandatory_data_paths=("system.summary",),
        )
        == "tool_agent"
    )


# Regression case: host card fetch branch drives collector selection.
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


# Regression case: information need fans out across multiple seed entities.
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
    assert [(item.name, item.arguments) for item in calls] == [
        ("get_topology_subgraph", {"asset": "app-api", "depth": 2}),
        ("get_topology_subgraph", {"asset": "sw-remote", "depth": 2}),
        (
            "run_network_probe",
            {"source": "app-api", "target": "sw-remote", "probe": "mtr"},
        ),
    ]


# Regression case: configured network scope uses network collectors not host collectors.
def test_configured_network_scope_uses_network_collectors_not_host_collectors() -> None:
    understanding = RequestUnderstanding(
        request_type="network_diagnostics",
        objective="Inspect NET52",
        seed_entities=["NET52"],
        information_needed=[
            InformationRequest(
                subject="NET52",
                information_kind="comparison_group",
                reason="List current network observations",
                parameters={"network_id": "NET52"},
            )
        ],
    )

    calls = CollectorRegistry().plan(understanding)

    assert [(call.name, call.arguments) for call in calls] == [
        ("get_topology_subgraph", {"asset": "NET52"}),
        ("discover_network_hosts", {"network_id": "NET52"}),
    ]


# Regression case: network path never uses concatenated prose as probe target.
def test_network_path_never_uses_concatenated_prose_as_probe_target() -> None:
    understanding = RequestUnderstanding(
        request_type="network_diagnostics",
        objective="Inspect the path",
        seed_entities=["worker4-hpc", "ex4550-01"],
        information_needed=[
            InformationRequest(
                subject="worker4-hpc to ex4550-01",
                target="worker4-hpc to ex4550-01",
                information_kind="network_path",
                reason="Trace both endpoints",
                parameters={
                    "source": "worker4-hpc",
                    "destination": "ex4550-01",
                    "probe": "tracepath",
                },
            )
        ],
    )

    calls = CollectorRegistry().plan(understanding)

    probe = next(call for call in calls if call.name == "run_network_probe")
    assert probe.arguments == {
        "source": "worker4-hpc",
        "target": "ex4550-01",
        "probe": "tracepath",
    }


# Regression case: fleet service state request does not turn subject into host.
def test_fleet_service_state_request_does_not_turn_subject_into_host() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="List current critical monitoring problems",
        information_needed=[
            InformationRequest(
                subject="Current monitored services in critical state across the fleet",
                information_kind="service_health",
                parameters={"scope": "fleet-wide", "states": ["CRIT"]},
            )
        ],
    )

    calls = CollectorRegistry().plan(understanding)

    assert [(call.name, call.arguments) for call in calls] == [
        ("get_problem_services", {"states": ["CRIT"]})
    ]


# Regression case: fleet hardware need uses paged inventory instead of a host tool.
def test_fleet_hardware_need_uses_paged_inventory_instead_of_a_host_tool() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="Compare hardware for all Linux servers",
        information_needed=[
            InformationRequest(
                information_kind="hardware",
                subject="fleet hardware",
                scope="fleet",
                parameters={"selector": "platform:linux"},
            )
        ],
    )
    assert [(item.name, item.arguments) for item in CollectorRegistry().plan(understanding)] == [
        (
            "get_network_inventory",
            {
                "fields": "vendor,model,memory_mb,processor_vcpus,storage_devices",
                "offset": 0,
                "limit": 500,
                "selector": "platform:linux",
            },
        )
    ]


# Regression case: host fleet is routed through target resolution.
def test_host_fleet_is_routed_through_target_resolution() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        primary_entity_kind="host",
        information_needed=[
            InformationRequest(
                information_kind="hardware",
                target_kind="host",
                scope="fleet",
                parameters={"name_patterns": ["*-vm*", "*-dm*"]},
            )
        ],
    )

    assert understanding_destination(understanding) == "infra_evidence"


# Regression case: resolved target set replaces the fleet placeholder.
def test_resolved_target_set_replaces_the_fleet_placeholder() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        primary_entity_kind="host",
        information_needed=[
            InformationRequest(
                information_kind="current_state",
                target_kind="host",
                scope="fleet",
                parameters={"name_patterns": ["*-vm*"]},
            )
        ],
    )

    calls = CollectorRegistry().plan(
        understanding,
        resolved_targets=["anatma-vm", "duduz-vm"],
    )

    assert [(call.name, call.arguments) for call in calls] == [
        ("get_host_context", {"host": "anatma-vm"}),
        ("get_host_context", {"host": "duduz-vm"}),
    ]


# Regression case: resolved network members are collected as hosts.
def test_resolved_network_members_are_collected_as_hosts() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        primary_entity_kind="host",
        information_needed=[
            InformationRequest(
                information_kind="hardware",
                target_kind="host",
                scope="set",
                parameters={"network_id": "NET52"},
                requested_fields=["vcpu"],
            )
        ],
    )

    calls = CollectorRegistry().plan(
        understanding,
        resolved_targets=["gpu-dm2", "gpu-dm3"],
    )

    assert [(call.name, call.arguments) for call in calls] == [
        ("get_network_inventory", {"fields": "processor_vcpus", "offset": 0,
                                   "limit": 500, "hosts": "gpu-dm2,gpu-dm3"}),
    ]
    assert calls[0].targets == ("gpu-dm2", "gpu-dm3")


# Regression case: service without a seed is discovered instead of filtered to problems.
def test_service_without_a_seed_is_discovered_instead_of_filtered_to_problems() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="Find NFS servers in our infrastructure",
        information_needed=[
            InformationRequest(
                information_kind="service_health",
                subject="Hosts with active NFS server services or NFS exports",
                parameters={"scope": "fleet-wide"},
            )
        ],
    )
    normalized = normalize_service_discovery(understanding)
    assert normalized.seed_entities == []
    assert [(item.name, item.arguments["query"]) for item in CollectorRegistry().plan(normalized)] == [
        ("find_monitored_objects", "NFS"),
        ("search_infrastructure_inventory", "NFS"),
    ]


# Regression case: service name seeds are discovered before host resolution.
def test_service_name_seeds_are_discovered_before_host_resolution() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="Find hosts running HAProxy",
        seed_entities=["HAProxy"],
        information_needed=[
            InformationRequest(
                information_kind="service_health",
                subject="HAProxy services across the monitored fleet",
                parameters={"scope": "fleet", "service_search_terms": ["HAProxy"]},
                data_paths=["system.summary"],
            )
        ],
    )

    normalized = normalize_service_discovery(understanding)

    assert normalized.seed_entities == []
    assert normalized.information_needed[0].target_kind == "service"
    assert normalized.information_needed[0].data_paths == []
    assert understanding_destination(normalized) == "tool_agent"
    assert [(call.name, call.arguments["query"]) for call in CollectorRegistry().plan(normalized)] == [
        ("find_monitored_objects", "HAProxy"),
        ("search_infrastructure_inventory", "HAProxy"),
    ]


# Regression case: explicit service role does not become an exact host target.
def test_explicit_service_role_does_not_become_an_exact_host_target() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="Identify the HAProxy provider",
        seed_entities=["haproxy"],
        assumptions=["HAProxy is a service role rather than a host named haproxy."],
        information_needed=[
            InformationRequest(
                information_kind="topology_neighborhood",
                target="haproxy",
                subject="Service-to-host placement for HAProxy",
                data_paths=["topology.subgraph"],
            )
        ],
    )
    normalized = normalize_service_discovery(understanding)

    assert normalized.seed_entities == []
    assert normalized.information_needed[0].target == ""
    assert normalized.information_needed[0].search_query == "haproxy"
    assert CollectorRegistry().plan(normalized)[0].name == "find_monitored_objects"


# Regression case: explicit host still uses host resolution.
def test_explicit_host_still_uses_host_resolution() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        seed_entities=["pf01"],
        primary_entity_kind="host",
        information_needed=[
            InformationRequest(information_kind="current_state", target="pf01", target_kind="host")
        ],
    )

    assert understanding_destination(normalize_service_discovery(understanding)) == "infra_evidence"


# Regression case: fleet current state uses monitoring summary without prose arguments.
def test_fleet_current_state_uses_monitoring_summary_without_prose_arguments() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="Check the monitoring system",
        information_needed=[
            InformationRequest(
                subject="All monitored infrastructure",
                information_kind="current_state",
                parameters={"scope": "all monitored hosts", "include_counts": True},
            )
        ],
    )

    calls = CollectorRegistry().plan(understanding)

    assert [(call.name, call.arguments) for call in calls] == [
        ("get_monitoring_summary", {})
    ]


# Regression case: state history converts window and drops unsupported parameters.
def test_state_history_converts_window_and_drops_unsupported_parameters() -> None:
    understanding = RequestUnderstanding(
        request_type="incident_investigation",
        objective="Recent changes",
        seed_entities=["node3"],
        information_needed=[
            InformationRequest(
                subject="node3 changes",
                target="node3",
                information_kind="state_history",
                parameters={"window": "7d", "focus": ["reboot"]},
            )
        ],
    )

    calls = CollectorRegistry().plan(understanding)

    assert [(call.name, call.arguments) for call in calls] == [
        ("get_recent_state_changes", {"minutes": 10080, "host": "node3"})
    ]


# Regression case: explicit syslog request uses log lines and not anomaly only mode.
def test_explicit_syslog_request_uses_log_lines_and_not_anomaly_only_mode() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="Show today's syslog",
        seed_entities=["worker4-hpc"],
        information_needed=[
            InformationRequest(
                subject="System log entries",
                target="worker4-hpc",
                information_kind="logs",
                parameters={"time_window": "today", "log_type": "syslog"},
                data_paths=["logs.system.syslog"],
            )
        ],
    )
    card = {
        "volatile": {
            "logs_system_lines": {
                "state": "fetch",
                "data_path": "logs.system.lines",
                "collection_policy": "mandatory_when_requested",
                "candidates": [
                    {
                        "tool": "search_linux_log_anomalies",
                        "arguments": {
                            "host": "worker4-hpc",
                            "since_minutes": 360,
                            "include_all": True,
                            "max_events": 100,
                        },
                    }
                ],
            }
        }
    }

    calls = CollectorRegistry().plan(understanding, host_card=card)

    assert len(calls) == 1
    assert calls[0].name == "search_linux_log_anomalies"
    assert calls[0].data_path == "logs.system.lines"
    assert calls[0].arguments["host"] == "worker4-hpc"
    assert 1 <= calls[0].arguments["since_minutes"] <= 1_440
    assert calls[0].arguments["include_all"] is True
    assert calls[0].arguments["max_events"] == 100
    assert CollectorRegistry.unresolved_data_paths(understanding, calls) == []


# Regression case: context packer keeps multiple targets and names pending parts.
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


# Regression case: large graph does not crowd out fresh observation.
def test_large_graph_does_not_crowd_out_fresh_observation() -> None:
    entries = [
        _Entry("E1", "req:E1", "get_topology_subgraph", "topology", "node1", "A" * 60_000),
        _Entry("E2", "req:E2", "get_host_context", "checkmk", "node1", "live:UP"),
    ]
    package = ContextPacker(chars_per_token=3.0, part_tokens=200).pack(
        entries, budget_tokens=1_200
    )
    assert package.loaded_refs[0] == "req:E2:part:1"
    assert "live:UP" in package.text
    assert "req:E1:part:" in package.text
    assert package.pending_refs
    assert len(package.text) < 3_600


# Regression case: context packer never exposes runtime only evidence.
def test_context_packer_never_exposes_runtime_only_evidence() -> None:
    hidden = _Entry("E1", "req:E1", "get_pfsense_config", "pfsense", "pf01", "secret")
    hidden.visible_to_model = False
    package = ContextPacker().pack([hidden], budget_tokens=2_000)
    assert package.manifest.items == []
    assert "secret" not in package.text


# Regression case: context metadata cannot overrun a tiny budget.
def test_context_metadata_cannot_overrun_a_tiny_budget() -> None:
    entry = _Entry("E1", "req:E1", "get_host_context", "checkmk", "node1", "A" * 900)
    package = ContextPacker(chars_per_token=3.0, part_tokens=100).pack(
        [entry], budget_tokens=8
    )
    assert package.text == ""
    assert package.loaded_refs == ()
    assert package.pending_refs


# Regression case: larger window notice is explicit not silent.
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


# Regression case: already loaded parts are not repeated.
def test_already_loaded_parts_are_not_repeated() -> None:
    entry = _Entry("E1", "req:E1", "get_host_context", "checkmk", "node1", "A" * 900)
    packer = ContextPacker(chars_per_token=3.0, part_tokens=100)
    first = packer.pack([entry], budget_tokens=1_000)
    second = packer.pack([entry], budget_tokens=1_000, already_loaded=first.loaded_refs)
    assert second.loaded_refs == first.loaded_refs
    assert "result=\n" not in second.text


# Regression case: paged json reconstructs exact source and preserves all numbers.
def test_paged_json_reconstructs_exact_source_and_preserves_all_numbers() -> None:
    from nerdush.agent.context_broker import split_evidence_payload

    payload = json.dumps({"hosts": [{"host": f"sw{i}", "count": i} for i in range(50)]})
    parts = split_evidence_payload(payload, 40, 3.0)
    assert len(parts) > 1
    assert "".join(parts) == payload
    assert json.loads("".join(parts))["hosts"][-1]["count"] == 49


# Regression case: context packer rejects corrupted retained evidence.
def test_context_packer_rejects_corrupted_retained_evidence() -> None:
    entry = _Entry("E1", "req:E1", "get_host_context", "checkmk", "node1", '{"count":43}')
    entry.payload = '{"count":42}'
    with pytest.raises(ValueError, match="hash mismatch"):
        ContextPacker().pack([entry], budget_tokens=1_000)


# Set up the test scenario for dynamic passport.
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


# Regression case: route evidence requirements cannot be omitted by model understanding.
def test_route_evidence_requirements_cannot_be_omitted_by_model_understanding() -> None:
    original = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="Show datasets",
        seed_entities=["node2"],
        information_needed=[],
    )
    merged = with_route_evidence_requirements(
        original,
        ("zfs.datasets",),
        target="node2",
    )
    assert original.information_needed == []
    assert merged.information_needed[0].information_kind == "dynamic_data"
    assert merged.information_needed[0].data_paths == ["zfs.datasets"]
    assert merged.information_needed[0].priority == 100


# Regression case: named dynamic paths drive mandatory collectors.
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


# Regression case: wildcard paths expand and unresolved paths are reported.
def test_wildcard_paths_expand_and_unresolved_paths_are_reported() -> None:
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


# Regression case: explicit passport path never falls back to another platform.
def test_explicit_passport_path_never_falls_back_to_another_platform() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="Read FreeBSD logs",
        seed_entities=["freebsd-node"],
        information_needed=[
            InformationRequest(
                target="freebsd-node",
                information_kind="logs",
                data_paths=["logs.system.lines"],
            )
        ],
    )
    passport = {
        "volatile": {
            "logs": {
                "state": "not_implemented",
                "reason": "no FreeBSD journal collector",
            }
        }
    }

    calls = CollectorRegistry().plan(understanding, host_card=passport)

    assert calls == []
    assert CollectorRegistry.unresolved_data_paths(understanding, calls) == [
        "logs.system.lines"
    ]


# Regression case: understanding prompt tells the model to ignore an unrelated tail.
def test_understanding_prompt_tells_the_model_to_ignore_an_unrelated_tail() -> None:
    # Reproduces the live incident: five unrelated follow-ups ("Chery chery
    # lady", "Oy wey!", "OMG", ...) after a 17-host problem table each got
    # classified as an infrastructure_query carrying all 17 stale hosts as
    # seed_entities, which blew plan_context's 30s node deadline five times in
    # a row. The old prompt handed the model a "Recent conversation tail" and
    # a "Current user request" with no instruction distinguishing them.
    prompt = understanding_prompt(
        "Chery chery lady",
        conversation_tail=[
            "Host          Current problem services\nevobmc        Check_MK"
        ],
    )

    assert "do not treat it as what the current request is about" in prompt
    assert "seed_entities and information_needed must be empty" in prompt
    assert 'request_type must be "conversation"' in prompt
    assert "regardless of which entities or hosts appear in the tail" in prompt
    assert "unknown only when essential intent, target, operation" in prompt
    assert "clarification before any evidence collection" in prompt


# Regression case: understanding prompt no longer demands every path.
def test_understanding_prompt_no_longer_demands_every_path() -> None:
    # "Request every relevant path" actively encouraged dumping the full
    # data_path catalog regardless of relevance -- observed live as identical
    # exhaustive data_paths lists (including junos.*/pfsense.* for Linux
    # hosts) attached to unrelated requests.
    prompt = understanding_prompt("How are you doing today?")

    assert "request every relevant path" not in prompt.lower()
    assert "Do not select or mention evidence sources" in prompt
    assert "Leave data_paths empty" in prompt
    assert "requested_fields" in prompt
    assert "junos.* or pfsense.*" not in prompt.lower()


# Set up the test scenario for resource card.
def _resource_card(*, facts=True, family="linux", snmp=False):
    branches = (
        {
            "processor_vcpus": {"state": "value", "value": 8},
            "memtotal_mb": {"state": "value", "value": 24031},
            "devices": {"state": "value", "value": {"sda": {"size": "100 GB"}}},
        } if facts else {"state": "not_implemented"}
    )
    live = {
        "state": "fetch", "data_path": "hardware.live",
        "candidates": [{"source": "linux_ssh", "tool": "get_linux_hardware", "arguments": {"host": "a-vm"}}],
    }
    if snmp:
        live["candidates"].append(
            {"source": "snmp", "tool": "get_snmp_inventory", "arguments": {"host": "a-vm"}}
        )
    return {"platform_family": family, "facts": branches, "volatile": {"hardware_live": live}}


# Regression case: resource planning uses stored fields without ssh fanout.
def test_resource_planning_uses_stored_fields_without_ssh_fanout() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query", seed_entities=["a-vm", "b-vm"],
        information_needed=[
            InformationRequest(information_kind="hardware", requested_fields=["vcpu", "ram", "storage", "ip"]),
        ],
    )
    cards = {host: _resource_card() for host in understanding.seed_entities}
    calls = CollectorRegistry().plan(understanding, host_cards=cards)
    assert len(calls) == 2
    assert all(call.source_tier == "redis" for call in calls)
    assert {call.arguments["hosts"] for call in calls} == {"a-vm,b-vm"}
    assert all(call.targets == ("a-vm", "b-vm") for call in calls)
    assert not any(call.name.startswith("get_linux_") for call in calls)
    assert any(
        fallback.name == "get_linux_hardware"
        for call in calls
        for fallback in call.fallbacks
    )


# Regression case: plan context exhausts retained evidence before expensive tiers.
def test_plan_context_exhausts_retained_evidence_before_expensive_tiers() -> None:
    targets = ("a-vm", "b-vm")

    # Set up the test scenario for tool.
    def tool(name: str, payload_factory):
        # Invoke the requested value.
        async def invoke(arguments):
            payload = json.dumps(payload_factory(arguments))
            remember_entry(
                name=name,
                arguments=arguments,
                payload=payload,
                payload_chars=len(payload),
                baseline_chars=len(payload),
                encoding="json",
                visible_to_model=False,
            )
            return payload

        return SimpleNamespace(name=name, ainvoke=AsyncMock(side_effect=invoke))

    network = tool(
        "get_network_inventory",
        lambda _arguments: {
            "hosts": [
                {
                    "canonical_host": host,
                    "primary_ip": f"192.0.2.{index}",
                    "processor_vcpus": 8,
                    "memory_mb": 24031,
                }
                for index, host in enumerate(targets, start=10)
            ]
        },
    )
    hardware = tool(
        "query_hardware_inventory",
        lambda _arguments: {
            "results": [
                {"host": host, "values": {
                    "ansible_mounts.0.mount": "/",
                    "ansible_mounts.0.device": "/dev/sda1",
                    "ansible_mounts.0.fstype": "ext4",
                    "ansible_mounts.0.size_total": 1024,
                }}
                for host in targets
            ]
        },
    )
    monitoring = tool(
        "query_infrastructure",
        lambda _arguments: {"groups": [{"value": "UP", "hosts": list(targets)}]},
    )
    checkmk_fallback = tool(
        "get_host_context", lambda arguments: {"host": arguments["host"], "state": "UP"}
    )
    ssh = tool(
        "get_linux_storage",
        lambda arguments: {"host": arguments["host"], "size_total": 1024},
    )

    service = AgentService.__new__(AgentService)
    service.semantic_catalog = SemanticFieldCatalog.load_default()
    service.collector_registry = CollectorRegistry(
        semantic_catalog=service.semantic_catalog
    )
    service.context_broker = SimpleNamespace(max_concurrent_collectors=16)
    service.resilience = ResilienceSettings()
    service._tools_by_name = {
        item.name: item
        for item in (network, hardware, monitoring, checkmk_fallback, ssh)
    }

    # Set up the test scenario for host card.
    async def host_card(host):
        return {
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

    service.topology_repository = SimpleNamespace(
        host_card=AsyncMock(side_effect=host_card)
    )
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        seed_entities=list(targets),
        information_needed=[InformationRequest(
            information_kind="current_state",
            requested_fields=[
                "hostname", "status", "vcpu", "ram", "disk_space", "ip"
            ],
        )],
    )
    state = {
        "request_id": "coverage-request",
        "request_understanding": understanding.model_dump(mode="json"),
        "route_decision": {
            "decision_status": "selected",
            "evidence_requirements": {"data_paths": [], "sections": []},
        },
        "resolved_target": {
            "status": "verified",
            "targets": [
                {"canonical_name": host} for host in targets
            ],
        },
    }

    with tool_request_scope("coverage-request"):
        result = asyncio.run(service._plan_context_node(state))

    plan = result["context_plan"]
    assert plan["status"] == "completed"
    assert plan["coverage"]["requested"] == 12
    assert plan["coverage"]["covered"] == 12
    assert plan["coverage"]["unresolved"] == 0
    assert plan["coverage"]["covered_by_source"] == {
        "redis": 10,
        "checkmk": 2,
        "snmp_netconf": 0,
        "ssh": 0,
    }
    network.ainvoke.assert_awaited_once()
    hardware.ainvoke.assert_awaited_once()
    monitoring.ainvoke.assert_awaited_once()
    checkmk_fallback.ainvoke.assert_not_awaited()
    ssh.ainvoke.assert_not_awaited()
    service.topology_repository.host_card.assert_not_awaited()


# Regression case: fleet semantic collection does not load passports before redis.
def test_fleet_semantic_collection_does_not_load_passports_before_redis() -> None:
    hosts = [f"host-{index:03d}" for index in range(87)]

    # Set up the test scenario for inventory.
    async def inventory(arguments):
        payload = json.dumps({"hosts": [{"canonical_host": host} for host in hosts]})
        remember_entry(
            name="get_network_inventory",
            arguments=arguments,
            payload=payload,
            payload_chars=len(payload),
            baseline_chars=len(payload),
            encoding="json",
            visible_to_model=False,
        )
        return payload

    service = AgentService.__new__(AgentService)
    service.semantic_catalog = SemanticFieldCatalog.load_default()
    service.collector_registry = CollectorRegistry(semantic_catalog=service.semantic_catalog)
    service.context_broker = SimpleNamespace(max_concurrent_collectors=16)
    service.resilience = ResilienceSettings()
    service._tools_by_name = {
        "get_network_inventory": SimpleNamespace(
            name="get_network_inventory", ainvoke=AsyncMock(side_effect=inventory)
        )
    }
    service.topology_repository = SimpleNamespace(
        host_card=AsyncMock(side_effect=AssertionError("eager passport fetch")),
        planning_host_cards=AsyncMock(side_effect=AssertionError("unnecessary fallback")),
    )
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        information_needed=[InformationRequest(
            information_kind="hardware", requested_fields=["host.identity.hostname"]
        )],
    )
    state = {
        "request_id": "fleet-host-list",
        "request_understanding": understanding.model_dump(mode="json"),
        "route_decision": {"evidence_requirements": {"data_paths": [], "sections": []}},
        "resolved_target": {
            "status": "verified",
            "targets": [{"canonical_name": host} for host in hosts],
        },
    }

    with tool_request_scope("fleet-host-list"):
        result = asyncio.run(service._plan_context_node(state))

    assert result["context_plan"]["status"] == "completed"
    assert result["context_plan"]["coverage"]["covered"] == len(hosts)
    service.topology_repository.host_card.assert_not_awaited()
    service.topology_repository.planning_host_cards.assert_not_awaited()
    service._tools_by_name["get_network_inventory"].ainvoke.assert_awaited_once()


# Regression case: planning cards batch metadata without full hardware documents.
def test_planning_cards_batch_metadata_without_full_hardware_documents() -> None:
    repository = TopologyRepository.__new__(TopologyRepository)
    repository.settings = TopologySettings()
    repository.prefix = "test:topology"
    repository.get_graph = AsyncMock(return_value={
        "nodes": [
            {
                "id": f"host:{index}", "type": "host", "name": f"node-{index}",
                "attributes": {"facts": {"distribution": "Linux"}},
            }
            for index in range(87)
        ]
    })
    repository.redis = SimpleNamespace(mget=AsyncMock(return_value=[None] * 87))
    repository.get_hardware_inventory = AsyncMock(
        side_effect=AssertionError("full hardware read")
    )
    repository.get_host_services = AsyncMock(
        side_effect=AssertionError("per-host service read")
    )

    cards = asyncio.run(repository.planning_host_cards(
        [f"node-{index}" for index in range(87)]
    ))

    assert len(cards) == 87
    assert cards["node-0"]["platform_family"] == "linux"
    repository.redis.mget.assert_awaited_once()
    repository.get_graph.assert_awaited_once()
    repository.get_hardware_inventory.assert_not_awaited()
    repository.get_host_services.assert_not_awaited()


# Regression case: physical and virtual host sets use observed virtualization role.
def test_physical_and_virtual_host_sets_use_observed_virtualization_role() -> None:
    repository = TopologyRepository.__new__(TopologyRepository)
    repository.settings = TopologySettings()
    repository.get_graph = AsyncMock(return_value={
        "nodes": [
            {
                "id": f"host:{name}", "type": "host", "name": name,
                "attributes": {"facts": {
                    "virtualization_role": role, "distribution": "Linux",
                }},
            }
            for name, role in (("baremetal", "host"), ("vm", "guest"), ("unknown", ""))
        ],
        "edges": [],
    })
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        information_needed=[InformationRequest(
            information_kind="hardware", scope="fleet",
            requested_fields=["host.identity.hostname"],
            parameters={"form_factor": "physical"},
        )],
    )
    selector = AgentService._target_set_arguments(understanding)["selector"]
    assert selector == "virtualization:host;asset_kind:compute"

    page = asyncio.run(repository.get_network_inventory(selector=selector))
    assert [row["canonical_host"] for row in page["hosts"]] == ["baremetal"]


# Regression case: physical server selection compiles model platform and category
# exclusions.
def test_physical_server_selection_compiles_model_platform_and_category_exclusions() -> None:
    repository = TopologyRepository.__new__(TopologyRepository)
    repository.settings = TopologySettings()
    repository.get_graph = AsyncMock(return_value={
        "nodes": [
            {"id": "host:node1", "type": "host", "name": "node1",
             "attributes": {"facts": {"virtualization_role": "host", "distribution": "Linux"}}},
            {"id": "host:guest", "type": "host", "name": "guest",
             "attributes": {"facts": {"virtualization_role": "guest", "distribution": "Linux"}}},
            {"id": "host:switch", "type": "host", "name": "switch",
             "attributes": {"facts": {"virtualization_role": "host", "system": "Junos"}}},
            {"id": "host:unknown", "type": "host", "name": "unknown",
             "attributes": {"facts": {"virtualization_role": "host"}}},
        ],
        "edges": [],
    })
    for parameters in (
        {"platform": "physical", "exclude": ["virtual", "switch"]},
        {"selector": "platform:physical;exclude:switch,virtual"},
    ):
        understanding = RequestUnderstanding(
            request_type="infrastructure_query",
            information_needed=[InformationRequest(
                information_kind="hardware", scope="set",
                requested_fields=["host.identity.hostname", "host.hardware.model"],
                parameters=parameters,
            )],
        )
        selector = AgentService._target_set_arguments(understanding)["selector"]
        page = asyncio.run(repository.get_network_inventory(selector=selector))
        assert page.get("error") is None
        assert [row["canonical_host"] for row in page["hosts"]] == ["node1"]


# Regression case: hardware fleet query reads one redis page.
def test_hardware_fleet_query_reads_one_redis_page() -> None:
    repository = TopologyRepository.__new__(TopologyRepository)
    repository.prefix = "test:topology"
    repository._hardware_index = AsyncMock(return_value=[
        {"id": f"host:{index}", "name": f"node-{index}"}
        for index in range(87)
    ])
    repository.redis = SimpleNamespace(
        mget=AsyncMock(return_value=[
            json.dumps({
                "host": {"name": f"node-{index}"},
                "facts": {"ansible_devices": {"nvme0n1": {"model": "NVMe"}}},
            })
            for index in range(87)
        ]),
        get=AsyncMock(side_effect=AssertionError("individual Redis read")),
    )

    page = asyncio.run(repository.query_hardware_inventory(
        paths="ansible_devices.*.model", limit=500
    ))

    assert page["count"] == 87
    repository.redis.mget.assert_awaited_once()
    assert len(repository.redis.mget.await_args.args[0]) == 87
    repository.redis.get.assert_not_awaited()


# Regression case: plan context escalates only uncovered target field pairs.
def test_plan_context_escalates_only_uncovered_target_field_pairs() -> None:
    targets = ("a-vm", "b-vm")

    # Set up the test scenario for tool.
    def tool(name: str, payload_factory):
        # Invoke the requested value.
        async def invoke(arguments):
            payload = json.dumps(payload_factory(arguments))
            remember_entry(
                name=name,
                arguments=arguments,
                payload=payload,
                payload_chars=len(payload),
                baseline_chars=len(payload),
                encoding="json",
                visible_to_model=False,
            )
            return payload

        return SimpleNamespace(name=name, ainvoke=AsyncMock(side_effect=invoke))

    retained = tool(
        "query_hardware_inventory",
        lambda _arguments: {
            "results": [{
                "host": "a-vm",
                "values": {
                    "ansible_mounts.0.mount": "/",
                    "ansible_mounts.0.device": "/dev/sda1",
                    "ansible_mounts.0.fstype": "ext4",
                    "ansible_mounts.0.size_total": 1024,
                },
            }]
        },
    )
    checkmk = tool(
        "get_host_context",
        lambda arguments: {"host": arguments["host"], "ansible_mounts": [{
            "mount": "/", "device": "/dev/sda1", "fstype": "ext4",
            "size_total": 2048,
        }]},
    )
    ssh = tool(
        "get_linux_storage",
        lambda arguments: {"host": arguments["host"], "size_total": 2048},
    )

    service = AgentService.__new__(AgentService)
    service.semantic_catalog = SemanticFieldCatalog.load_default()
    service.collector_registry = CollectorRegistry(
        semantic_catalog=service.semantic_catalog
    )
    service.context_broker = SimpleNamespace(max_concurrent_collectors=16)
    service.resilience = ResilienceSettings()
    service._tools_by_name = {
        item.name: item for item in (retained, checkmk, ssh)
    }

    # Set up the test scenario for host card.
    async def host_card(host):
        return {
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

    service.topology_repository = SimpleNamespace(
        host_card=AsyncMock(side_effect=host_card)
    )
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        seed_entities=list(targets),
        information_needed=[InformationRequest(
            information_kind="hardware",
            requested_fields=["disk_space"],
        )],
    )
    state = {
        "request_id": "partial-coverage-request",
        "request_understanding": understanding.model_dump(mode="json"),
        "route_decision": {
            "decision_status": "selected",
            "evidence_requirements": {"data_paths": [], "sections": []},
        },
        "resolved_target": {
            "status": "verified",
            "targets": [{"canonical_name": host} for host in targets],
        },
    }

    with tool_request_scope("partial-coverage-request"):
        result = asyncio.run(service._plan_context_node(state))

    coverage = result["context_plan"]["coverage"]
    assert result["context_plan"]["status"] == "completed"
    assert coverage["covered_by_source"] == {
        "redis": 1,
        "checkmk": 1,
        "snmp_netconf": 0,
        "ssh": 0,
    }
    retained.ainvoke.assert_awaited_once()
    checkmk.ainvoke.assert_awaited_once_with({"host": "b-vm"})
    ssh.ainvoke.assert_not_awaited()


# Regression case: resource source priority is configurable and platform bounded.
def test_resource_source_priority_is_configurable_and_platform_bounded() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query", seed_entities=["a-vm"],
        information_needed=[InformationRequest(information_kind="hardware", requested_fields=["vcpu"])],
    )
    card = _resource_card(facts=False, snmp=True)
    cards = {"a-vm": card}
    calls = CollectorRegistry().plan(understanding, host_cards=cards)
    assert [call.name for call in calls] == ["get_network_inventory"]
    assert [call.name for call in calls[0].fallbacks] == [
        "get_snmp_inventory", "get_linux_hardware"
    ]
    reverse = CollectorRegistry(source_priority=("ssh", "snmp_netconf", "checkmk", "redis"))
    assert [call.name for call in reverse.plan(understanding, host_cards=cards)] == ["get_linux_hardware"]
    assert [call.name for call in CollectorRegistry().plan(understanding, host_cards={})] == ["get_network_inventory"]


# Regression case: passport candidates use config order with next source as fallback.
def test_passport_candidates_use_config_order_with_next_source_as_fallback() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query", seed_entities=["a-vm"],
        information_needed=[InformationRequest(information_kind="current_state", data_paths=["host.volatile.cpu_load"])],
    )
    card = {"volatile": {"cpu_load": {
        "state": "fetch", "data_path": "host.volatile.cpu_load",
        "candidates": [
            {"source": "linux_ssh", "tool": "get_linux_diagnostics", "arguments": {"host": "a-vm", "diagnostic": "cpu"}},
            {"source": "checkmk", "tool": "get_host_context", "arguments": {"host": "a-vm"}},
        ],
    }}}
    calls = CollectorRegistry().plan(understanding, host_card=card)
    assert [(call.name, [fallback.name for fallback in call.fallbacks]) for call in calls] == [
        ("get_host_context", ["get_linux_diagnostics"])
    ]
    reversed_calls = CollectorRegistry(source_priority=("redis", "ssh", "snmp_netconf", "checkmk")).plan(
        understanding, host_card=card
    )
    assert reversed_calls[0].name == "get_linux_diagnostics"


# Regression case: legacy understand paths cannot force ssh for inventory.
def test_legacy_understand_paths_cannot_force_ssh_for_inventory() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query", seed_entities=["a-vm"],
        information_needed=[InformationRequest(
            information_kind="hardware", requested_fields=["ram"],
            data_paths=["hardware.live", "junos.diagnostics.alarms"],
        )],
    )
    normalized = normalize_inventory_source_selection(understanding)
    assert normalized.information_needed[0].data_paths == ["junos.diagnostics.alarms"]
    assert understanding.information_needed[0].data_paths == ["hardware.live", "junos.diagnostics.alarms"]


# Regression case: understanding prompt includes stable host identity catalog.
def test_understanding_prompt_includes_stable_host_identity_catalog() -> None:
    prompt = understanding_prompt(
        "Check status of host monitoring",
        known_hosts=[
            {
                "name": "node3",
                "aliases": ["ceph-node3"],
                "ips": ["192.168.22.167"],
            },
            {
                "name": "monitoring",
                "aliases": ["monitoring.evogene.secure", "monitoring"],
                "ips": ["192.168.52.22"],
            },
        ],
    )

    assert (
        '[{"name":"monitoring","aliases":["monitoring.evogene.secure"],'
        '"ips":["192.168.52.22"]},{"name":"node3","aliases":["ceph-node3"],'
        '"ips":["192.168.22.167"]}]' in prompt
    )
    assert prompt.index("Known infrastructure hosts") < prompt.index(
        "Detected language:"
    )
    assert "canonical name, alias, or IP address" in prompt
    assert "identity context, not live monitoring evidence" in prompt
    assert "leave target empty for fleet-wide requests" in prompt
    assert "'monitoring system' means the overall monitored environment" in prompt
    assert "not the host whose canonical name happens to be 'monitoring'" in prompt


# Regression case: understanding prompt distinguishes configured networks from hosts.
def test_understanding_prompt_distinguishes_configured_networks_from_hosts() -> None:
    prompt = understanding_prompt(
        "Show NET52",
        known_networks=[
            {
                "id": "NET52",
                "name": "NET52",
                "cidr": "192.168.52.0/22",
                "role_hint": None,
                "dns_servers": ["192.168.55.230"],
            }
        ],
    )

    assert (
        '[{"id":"NET52","name":"NET52","cidr":"192.168.52.0/22",'
        '"role_hint":null,"dns_servers":["192.168.55.230"]}]' in prompt
    )
    assert "never treat it as a host" in prompt
    assert "parameters.network_id" in prompt


# Regression case: monitoring system scope is not the host named monitoring.
def test_monitoring_system_scope_is_not_the_host_named_monitoring() -> None:
    understanding = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="Check whether monitoring is available",
        seed_entities=["monitoring"],
        information_needed=[
            InformationRequest(
                subject="Monitoring host state",
                target="monitoring",
                information_kind="current_state",
            )
        ],
    )

    normalized = AgentService._normalize_monitoring_system_scope(
        understanding, "Is the monitoring system available?"
    )

    assert normalized.seed_entities == []
    assert normalized.information_needed[0].target == ""
    assert normalized.information_needed[0].parameters == {
        "scope": "monitored_environment"
    }


# Regression case: understanding prompt still carries the required sections.
def test_understanding_prompt_still_carries_the_required_sections() -> None:
    # The fix must not drop anything the runtime depends on downstream.
    prompt = understanding_prompt(
        "node3 status",
        language="en",
        route_hint={"destination": "conversation"},
        conversation_tail=["previous turn"],
    )

    assert "Detected language: en" in prompt
    assert '"destination": "conversation"' in prompt
    assert '["previous turn"]' in prompt
    assert "Current user request:\nnode3 status" in prompt
    assert "JSON schema:" in prompt


# Regression case: understanding prompt prefix is byte stable for equivalent catalogs.
def test_understanding_prompt_prefix_is_byte_stable_for_equivalent_catalogs() -> None:
    first = understanding_prompt_prefix(
        known_hosts=[
            {
                "name": "node3",
                "aliases": ["ceph-node3", "node3", "ceph-node3"],
                "ips": ["192.168.75.167", "192.168.22.167"],
            },
            {"name": "node1", "aliases": [], "ips": ["192.168.22.165"]},
        ],
        known_networks=[
            {
                "id": "NET72",
                "name": "NET72",
                "cidr": "192.168.72.0/22",
                "dns_servers": ["192.168.75.231", "192.168.75.230"],
            }
        ],
    )
    reordered = understanding_prompt_prefix(
        known_hosts=[
            {"name": "node1", "aliases": [], "ips": ["192.168.22.165"]},
            {
                "name": "node3",
                "aliases": ["ceph-node3"],
                "ips": ["192.168.22.167", "192.168.75.167"],
            },
        ],
        known_networks=[
            {
                "id": "NET72",
                "name": "NET72",
                "cidr": "192.168.72.0/22",
                "dns_servers": ["192.168.75.230", "192.168.75.231"],
            }
        ],
    )

    assert first == reordered
    assert "Current user request:" not in first
    assert "Detected language:" not in first
    assert "JSON schema:" in first


# Regression case: understanding prompt request contains only request local context.
def test_understanding_prompt_request_contains_only_request_local_context() -> None:
    request = understanding_prompt_request(
        "Show node3",
        language="en",
        route_hint={"destination": "infra_evidence"},
    )

    assert "Detected language: en" in request
    assert '"destination": "infra_evidence"' in request
    assert "Previous request" not in request
    assert "Current user request:\nShow node3" in request
    assert "Known infrastructure hosts" not in request
    assert "JSON schema:" not in request


# Regression case: understanding prompt context is append only canonical jsonl.
def test_understanding_prompt_context_is_append_only_canonical_jsonl() -> None:
    first = understanding_prompt_context(
        [{"request_type": "conversation", "objective": "Hello"}]
    )
    second = understanding_prompt_context(
        [
            {"request_type": "conversation", "objective": "Hello"},
            {"request_type": "infrastructure_query", "objective": "Show node3"},
        ]
    )

    assert second.startswith(first)
    assert "evidence_payload" not in second.casefold()


# Regression case: understanding prompt history replays exact prior call.
def test_understanding_prompt_history_replays_exact_prior_call() -> None:
    request = understanding_prompt_request("Show node3", language="en")
    result = '{"request_type":"infrastructure_query"}'

    assert understanding_prompt_history(
        [{"request_prompt": request, "understanding_json": result}]
    ) == [
        {"role": "user", "content": request},
        {"role": "assistant", "content": result},
    ]
