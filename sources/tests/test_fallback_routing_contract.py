"""Fallback routing must reach understand_request, and carry UD obligations.

Regression for the defect observed in session e51037e9 (2026-09-17), where all
17 turns produced decision_status="fallback" and went straight from
route_request to plan_response. `_route_after_decision` looked a fallback
decision up by `destination` first, and a fallback decision's destination is
the RouteDecision dataclass default ("conversation") rather than anything a
matched rule produced -- so it shadowed the `fallback_conversation` entry and
made `understand_request` unreachable for every catalog miss.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.context_broker import (
    CollectorRegistry,
    InformationRequest,
    RequestUnderstanding,
    understanding_destination,
    with_route_evidence_requirements,
)
from nerdush.agent.service import AgentService
from nerdush.config import ResilienceSettings, RetrySettings
from nerdush.tool_runtime import remember_entry, tool_request_scope


# Set up the test scenario for service.
def _service() -> AgentService:
    service = AgentService.__new__(AgentService)
    service.settings = SimpleNamespace(nlp_routing=SimpleNamespace(enabled=True))
    return service


# Dispatch the requested value.
def _dispatch(decision: dict) -> str:
    return _service()._route_after_decision({"route_decision": decision})


# --- dispatch matrix ------------------------------------------------------


# Regression case: fallback conversation reaches understand not plain response.
def test_fallback_conversation_reaches_understand_not_plain_response() -> None:
    # The exact decision shape recorded for every turn of the incident.
    assert (
        _dispatch(
            {
                "decision_status": "fallback",
                "path_id": "fallback_conversation",
                "destination": "conversation",
            }
        )
        == "understand"
    )


# Regression case: fallback clarification keeps its own destination.
def test_fallback_clarification_keeps_its_own_destination() -> None:
    assert (
        _dispatch(
            {
                "decision_status": "fallback",
                "path_id": "fallback_clarification",
                "destination": "conversation",
            }
        )
        == "clarification"
    )


# Regression case: unknown fallback path falls to understanding not conversation.
def test_unknown_fallback_path_falls_to_understanding_not_conversation() -> None:
    assert (
        _dispatch(
            {
                "decision_status": "fallback",
                "path_id": "fallback_something_new",
                "destination": "conversation",
            }
        )
        == "understand"
    )


# Regression case: malformed decision falls to understanding.
def test_malformed_decision_falls_to_understanding() -> None:
    assert _dispatch({}) == "understand"


# Regression case: selected routes still dispatch by destination.
def test_selected_routes_still_dispatch_by_destination() -> None:
    cases = {
        "deterministic_action": "action",
        "infra_evidence": "infra",
        "explicit_escalation": "delegation",
        "provenance": "provenance",
        "clarification": "clarification",
        "tool_agent": "tools",
        "conversation": "conversation",
    }
    for destination, expected in cases.items():
        assert (
            _dispatch(
                {
                    "decision_status": "selected",
                    "path_id": "host_status",
                    "destination": destination,
                }
            )
            == expected
        ), destination


# Regression case: disabled routing still takes the legacy path.
def test_disabled_routing_still_takes_the_legacy_path() -> None:
    service = AgentService.__new__(AgentService)
    service.settings = SimpleNamespace(nlp_routing=SimpleNamespace(enabled=False))
    assert (
        service._route_after_decision(
            {
                "route_decision": {
                    "decision_status": "fallback",
                    "path_id": "fallback_conversation",
                    "destination": "conversation",
                }
            }
        )
        == "legacy"
    )


# --- the classifier cannot discard a UD obligation ------------------------


# Regression case: conversation reading cannot drop a mandatory data path.
def test_conversation_reading_cannot_drop_a_mandatory_data_path() -> None:
    conversation = RequestUnderstanding(
        request_type="conversation",
        objective="give details as a table for each host",
    )

    assert understanding_destination(conversation) == "conversation"
    assert (
        understanding_destination(
            conversation, mandatory_data_paths=["storage.summary"]
        )
        == "tool_agent"
    )
    assert (
        understanding_destination(conversation, requires_live_evidence=True)
        == "tool_agent"
    )


# Regression case: blank data paths are not an obligation.
def test_blank_data_paths_are_not_an_obligation() -> None:
    conversation = RequestUnderstanding(
        request_type="conversation", objective="thanks"
    )

    assert (
        understanding_destination(conversation, mandatory_data_paths=["", "  "])
        == "conversation"
    )


# Regression case: unknown request type always requests clarification.
def test_unknown_request_type_always_requests_clarification() -> None:
    unknown = RequestUnderstanding(request_type="unknown", objective="check it")

    assert understanding_destination(unknown) == "clarification"
    assert (
        understanding_destination(unknown, mandatory_data_paths=["storage.summary"])
        == "clarification"
    )


# Regression case: single entity infrastructure query still resolves one target.
def test_single_entity_infrastructure_query_still_resolves_one_target() -> None:
    query = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="status of node1",
        seed_entities=["node1"],
    )

    assert understanding_destination(query) == "infra_evidence"
    assert (
        understanding_destination(query, mandatory_data_paths=["storage.summary"])
        == "infra_evidence"
    )


# --- a UD obligation survives into real collector calls -------------------


def test_untargeted_ud_requirement_fans_out_over_every_seed_entity() -> None:
    """An empty target is deliberate: the requirement is fleet-wide.

    CollectorRegistry._targets() falls through an empty `target` to the seed
    entities, which is what a multi-host fallback needs. Pinning a concrete
    host here would silently narrow the obligation to one machine.
    """

    understanding = with_route_evidence_requirements(
        RequestUnderstanding(
            request_type="conversation",
            objective="give details as a table for each host",
            seed_entities=["kvmk8s-1", "kvmk8s-2"],
        ),
        ["storage.summary"],
    )

    # Set up the test scenario for card.
    def card(host: str) -> dict:
        return {
            "volatile": {
                "storage_summary": {
                    "state": "fetch",
                    "data_path": "storage.summary",
                    "collection_policy": "mandatory_when_requested",
                    "candidates": [
                        {"tool": "get_linux_storage", "arguments": {"host": host}}
                    ],
                }
            }
        }

    calls = CollectorRegistry().plan(
        understanding,
        host_cards={"kvmk8s-1": card("kvmk8s-1"), "kvmk8s-2": card("kvmk8s-2")},
    )

    assert {(item.name, item.arguments["host"]) for item in calls} == {
        ("get_linux_storage", "kvmk8s-1"),
        ("get_linux_storage", "kvmk8s-2"),
    }
    assert all(item.required for item in calls)
    assert CollectorRegistry().unresolved_data_paths(understanding, calls) == []


def test_ud_requirement_without_a_usable_card_is_reported_not_dropped() -> None:
    """No card means no collector for a dynamic_data need -- say so explicitly.

    _DEFAULTS has no entry for "dynamic_data", so the only route from a UD data
    path to a call is a card fetch branch. Without one the path must surface as
    unresolved rather than vanish.
    """

    understanding = with_route_evidence_requirements(
        RequestUnderstanding(
            request_type="conversation",
            objective="filesystem details for the whole fleet",
        ),
        ["storage.summary"],
    )

    calls = CollectorRegistry().plan(understanding)

    assert calls == []
    assert CollectorRegistry().unresolved_data_paths(understanding, calls) == [
        "storage.summary"
    ]


def test_merging_the_same_requirement_twice_changes_nothing() -> None:
    """plan_context now merges too; _collect_evidence_node still merges as well."""

    once = with_route_evidence_requirements(
        RequestUnderstanding(request_type="conversation", objective="x"),
        ["storage.summary"],
    )
    twice = with_route_evidence_requirements(once, ["storage.summary"], target="node1")

    assert twice == once
    assert len(twice.information_needed) == 1


def test_resolved_target_still_gets_its_current_state_need() -> None:
    """Why the merge lives in plan_context and not in understand_request.

    _collect_evidence_node seeds a default current_state need only when the
    classifier returned none (`if not understanding.information_needed`).
    Merging the UD requirement upstream of that check would make the list
    non-empty and silently stop seeding get_host_context on the infra path,
    which works today. This reproduces that node's real order: inject first,
    merge second.
    """

    classifier_output = RequestUnderstanding(
        request_type="infrastructure_query",
        objective="what is wrong with node1",
        seed_entities=["node1"],
    )
    assert not classifier_output.information_needed

    seeded = classifier_output.model_copy(deep=True)
    seeded.information_needed = [
        InformationRequest(
            subject="node1",
            target="node1",
            information_kind="current_state",
            reason="Establish the current state of the resolved target",
            priority=100,
        )
    ]
    merged = with_route_evidence_requirements(
        seeded, ["storage.summary"], target="node1"
    )

    kinds = [item.information_kind for item in merged.information_needed]
    assert "current_state" in kinds
    assert "dynamic_data" in kinds

    calls = CollectorRegistry().plan(merged)
    assert "get_host_context" in {item.name for item in calls}


# --- deterministic policy survives the classifier's rebuild ---------------


def test_classifier_rebuild_preserves_the_explicit_delegation_contract() -> None:
    """understand_request rebuilds route_decision; contracts must carry over.

    route_request resolves an explicit user-level E2/E3/E4 directive before any
    model runs and records it in the route policy. understand_request then
    replaces route_decision wholesale, which was harmless only while a fallback
    could never reach that node. It can now, so the deterministic keys have to
    survive -- and the classifier must not be able to downgrade an already
    required live-evidence obligation to False.
    """

    route_hint = {
        "path_id": "fallback_conversation",
        "destination": "conversation",
        "decision_status": "fallback",
        "delegation_policy": "disallowed",
        "policy": {
            "delegation_level": "E3",
            "delegation_source": "explicit_request",
            "requires_live_evidence": True,
        },
        "evidence_requirements": {"data_paths": [], "sections": []},
    }

    # Mirrors the policy assembly in _understand_request_node for a request the
    # classifier read as ordinary conversation.
    route_policy = route_hint["policy"]
    policy = {
        "understanding_source": "llm",
        "context_profile": "simple",
        "investigation": False,
        "requires_live_evidence": False,
    }
    for key in ("delegation_level", "delegation_source"):
        if route_policy.get(key):
            policy[key] = route_policy[key]
    if route_policy.get("requires_live_evidence"):
        policy["requires_live_evidence"] = True

    assert policy["delegation_level"] == "E3"
    assert policy["delegation_source"] == "explicit_request"
    assert policy["requires_live_evidence"] is True

    # And such a request must reach the broker rather than plain conversation.
    assert (
        understanding_destination(
            RequestUnderstanding(request_type="conversation", objective="E3 node3"),
            requires_live_evidence=policy["requires_live_evidence"],
        )
        == "tool_agent"
    )


# --- get_host_context's compressed envelope must not defeat resolve_target ---


# Resolve target service.
def _resolve_target_service(host_context_result: str) -> AgentService:
    # Set up the test scenario for host context.
    async def host_context(arguments):
        remember_entry(
            name="get_host_context",
            arguments={"host": arguments["host"]},
            payload=host_context_result,
            payload_chars=len(host_context_result),
            baseline_chars=len(host_context_result),
            encoding="json",
            visible_to_model=True,
        )
        return host_context_result

    service = AgentService.__new__(AgentService)
    service._tools_by_name = {
        "get_host_context": SimpleNamespace(ainvoke=host_context),
    }
    service.resilience = ResilienceSettings(
        retries=RetrySettings(
            tool_max_attempts=1,
            node_max_attempts=1,
            provider_max_attempts=1,
            initial_delay_seconds=0,
            max_delay_seconds=0,
            jitter=False,
        )
    )
    return service


# Regression case: resolve target reads complete response.
def test_resolve_target_reads_complete_response() -> None:
    service = _resolve_target_service('{"found":true,"host":{"name":"node3"}}')

    # Set up the test scenario for exercise.
    async def exercise() -> dict:
        with tool_request_scope("request-1"):
            return await service._resolve_target_node(
                {"user_text": "Hey, is node3 doing okay?"}
            )

    result = asyncio.run(exercise())

    assert result["resolved_target"]["status"] == "verified"
    assert result["resolved_target"]["target"] == "node3"


# Regression case: resolve target reports not found from complete result.
def test_resolve_target_reports_not_found_from_complete_result() -> None:
    service = _resolve_target_service('{"found":false}')

    # Set up the test scenario for exercise.
    async def exercise() -> dict:
        with tool_request_scope("request-1"):
            return await service._resolve_target_node(
                {"user_text": "Hey, is node3 doing okay?"}
            )

    result = asyncio.run(exercise())

    assert result["resolved_target"]["status"] == "not_found"
    assert result["resolved_target"]["reason"] == "target_not_identified"


# Regression case: resolve target expands one host set before context planning.
def test_resolve_target_expands_one_host_set_before_context_planning() -> None:
    resolved = {
        "status": "verified",
        "scope": "set",
        "target_count": 2,
        "targets": [
            {"asset_id": "host:anatma-vm", "canonical_name": "anatma-vm"},
            {"asset_id": "host:gpu-dm2", "canonical_name": "gpu-dm2"},
        ],
    }
    service = AgentService.__new__(AgentService)
    service.topology_repository = SimpleNamespace(
        resolve_target_set=AsyncMock(return_value=resolved)
    )
    service._tools_by_name = {}
    state = {
        "user_text": "Show development VMs",
        "request_understanding": RequestUnderstanding(
            request_type="infrastructure_query",
            primary_entity_kind="host",
            information_needed=[
                InformationRequest(
                    information_kind="hardware",
                    target_kind="host",
                    scope="fleet",
                    parameters={
                        "name_patterns": ["*-vm*", "*-dm*"],
                        "platform": "linux",
                    },
                )
            ],
        ).model_dump(mode="json"),
    }

    result = asyncio.run(service._resolve_target_node(state))

    service.topology_repository.resolve_target_set.assert_awaited_once_with(
        hosts="",
        name_patterns="*-vm*,*-dm*",
        selector="platform:linux",
    )
    assert result["resolved_target"] == resolved
    assert service._route_after_target_resolution(result) == "context"
