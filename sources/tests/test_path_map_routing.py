from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from nerdush.config import ShadowRoutingSettings
from nerdush.routing.path_map import PathMapRouter, PathRecord


def _router(**overrides) -> PathMapRouter:
    settings = ShadowRoutingSettings(**overrides)
    return PathMapRouter(None, None, settings)  # type: ignore[arg-type]


def _record(path_id: str, *, destination: str = "conversation") -> PathRecord:
    return PathRecord(
        path_id=path_id,
        description=f"{path_id} description",
        positive_examples=(f"{path_id} positive",),
        negative_examples=(f"{path_id} negative",),
        destination=destination,
        evidence_profile="none",
        tool_group="none",
        delegation_policy="disallowed",
        enabled=True,
    )


def test_path_map_is_versioned_and_has_required_routes() -> None:
    records = _router()._records_or_raise()

    assert set(records) == {
        "conversation",
        "tools",
        "infra_evidence",
        "explicit_escalation",
    }
    assert all(record.content_hash for record in records.values())


def test_routing_query_excludes_tool_and_system_payloads() -> None:
    query = PathMapRouter.build_query(
        "current request",
        [
            SystemMessage(content="secret dynamic prompt"),
            HumanMessage(content="earlier user context"),
            ToolMessage(content="secret evidence payload", tool_call_id="call-1"),
            AIMessage(content="earlier assistant context"),
        ],
        context_chars=80,
    )

    assert "earlier user context" in query
    assert "earlier assistant context" in query
    assert "current request" in query
    assert "secret dynamic prompt" not in query
    assert "secret evidence payload" not in query


def test_decision_threshold_and_ambiguity_are_explicit() -> None:
    router = _router(similarity_threshold=0.6, ambiguity_margin=0.1)
    conversation = _record("conversation")
    tools = _record("tools", destination="tool_agent")

    selected = router._decision_from_matches([(tools, 0.9), (conversation, 0.7)])
    ambiguous = router._decision_from_matches([(tools, 0.9), (conversation, 0.85)])
    no_match = router._decision_from_matches([(tools, 0.59)])

    assert (selected.path_id, selected.decision_status) == ("tools", "selected")
    assert ambiguous.decision_status == "ambiguous"
    assert ambiguous.reason == "decision_margin_below_threshold"
    assert no_match.decision_status == "no_match"
    assert no_match.reason == "similarity_below_threshold"


def test_explicit_escalation_is_deterministic_without_vector_store() -> None:
    router = _router()

    decision = asyncio.run(router.route("Проведи E3-анализ node3.", []))

    assert decision.path_id == "explicit_escalation"
    assert decision.hard_override == "E3"
    assert decision.decision_status == "selected"
    assert decision.reason == "explicit_delegation_level"
    assert decision.similarity is None


def test_router_unavailability_is_a_controlled_shadow_outcome() -> None:
    router = _router()
    router._records = {"conversation": _record("conversation")}
    router.initialize = AsyncMock(side_effect=RuntimeError("redis unavailable"))

    decision = asyncio.run(router.route("Explain L1 memory", []))

    assert decision.decision_status == "unavailable"
    assert decision.reason == "router_unavailable:RuntimeError"


def test_route_decision_is_content_free() -> None:
    decision = _router()._decision_from_matches([(_record("conversation"), 0.9)])

    serialized = str(decision.as_dict())
    assert "positive" not in serialized
    assert "negative" not in serialized
