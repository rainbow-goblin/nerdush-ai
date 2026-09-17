from nerdush.agent.validation import validate_final_answer


def _evidence(*, fresh_until: float = 200.0) -> list[dict]:
    return [
        {
            "tool": tool,
            "status": "ok",
            "visibility": "model",
            "fresh_until": fresh_until,
        }
        for tool in (
            "get_host_context",
            "get_problem_services",
            "get_recent_state_changes",
            "get_downtime_problems",
        )
    ]


def test_infra_result_requires_complete_fresh_evidence() -> None:
    route = {"destination": "infra_evidence", "decision_status": "selected"}

    missing = validate_final_answer(
        answer="node3 is UP",
        user_text="Show node3",
        route_decision=route,
        evidence_records=_evidence()[:-1],
        now=100.0,
    )
    stale = validate_final_answer(
        answer="node3 is UP",
        user_text="Show node3",
        route_decision=route,
        evidence_records=_evidence(fresh_until=99.0),
        now=100.0,
    )
    valid = validate_final_answer(
        answer="node3 is UP",
        user_text="Show node3",
        route_decision=route,
        evidence_records=_evidence(),
        now=100.0,
    )

    assert missing.error.startswith("mandatory_evidence_missing:")
    assert stale.error == "mandatory_evidence_stale"
    assert valid.ok is True


def test_invalid_evidence_freshness_fails_closed() -> None:
    records = _evidence()
    records[0]["fresh_until"] = "not-a-timestamp"

    result = validate_final_answer(
        answer="node3 is UP",
        user_text="Show node3",
        route_decision={"destination": "infra_evidence", "decision_status": "selected"},
        evidence_records=records,
        now=100.0,
    )

    assert result.error == "mandatory_evidence_stale"
    assert result.repairable is False


def test_fresh_model_evidence_ignores_stale_runtime_duplicate() -> None:
    records = _evidence()
    records.append(
        {
            "tool": "get_host_context",
            "status": "ok",
            "visibility": "runtime",
            "fresh_until": 1.0,
        }
    )

    result = validate_final_answer(
        answer="node3 is UP",
        user_text="Show node3",
        route_decision={"path_id": "infra_evidence", "decision_status": "selected"},
        evidence_records=records,
        now=100.0,
    )

    assert result.ok is True


def test_explicit_delegation_requires_matching_final_envelope() -> None:
    result = validate_final_answer(
        answer="Analysis",
        user_text="Run E3 for node3",
        route_decision={
            "destination": "explicit_escalation",
            "policy": {"delegation_level": "E3", "requires_live_evidence": True},
            "decision_status": "selected",
        },
        evidence_records=_evidence(),
        final_metadata={"delegated_final": True, "delegation_level": "E2"},
        now=100.0,
    )

    assert result.error == "invalid_delegated_final_envelope"
    assert result.repairable is False


def test_unclosed_tool_envelope_is_hard_failure() -> None:
    result = validate_final_answer(
        answer="Partial answer",
        user_text="Check node3",
        tool_envelopes_closed=False,
    )

    assert result.error == "unclosed_tool_call_envelope"
    assert result.repairable is False


def test_no_match_route_candidate_does_not_activate_evidence_contract() -> None:
    result = validate_final_answer(
        answer="Я — инфраструктурный ассистент.",
        user_text="Кто ты?",
        route_decision={
            "path_id": "infra_evidence",
            "decision_status": "no_match",
            "reason": "similarity_below_threshold",
        },
        evidence_records=[],
    )

    assert result.ok is True


def test_mutation_request_cannot_create_unbacked_confirmation_flow() -> None:
    result = validate_final_answer(
        answer="Reply Confirm reboot node1 to continue.",
        user_text="Show node1 and reboot it.",
    )

    assert result.error == "unbacked_action_confirmation"
    assert result.repairable is True


def test_real_action_proposal_may_request_confirmation() -> None:
    result = validate_final_answer(
        answer="Reply Confirm reboot node1 to continue.",
        user_text="Show node1 and reboot it.",
        final_metadata={"action_proposal_id": "proposal-123"},
    )

    assert result.ok is True


def test_explicit_complete_evidence_contract_fails_closed_on_unread_parts() -> None:
    result = validate_final_answer(
        answer="Предварительный RCA",
        user_text=(
            "Не делай вывод по неполным данным: вызывай read_evidence_parts "
            "для всех pending references."
        ),
        complete_evidence_required=True,
        pending_evidence_refs=["request:E15:part:1", "request:E25:part:2"],
        loaded_evidence_refs=["request:E15:part:1"],
    )

    assert result.ok is False
    assert result.error == "mandatory_evidence_parts_unread:request:E25:part:2"
    assert result.unread_evidence_refs == ("request:E25:part:2",)


def test_complete_evidence_contract_accepts_all_loaded_parts() -> None:
    result = validate_final_answer(
        answer="RCA",
        user_text="read_evidence_parts for every pending reference",
        complete_evidence_required=True,
        pending_evidence_refs=["request:E15:part:1"],
        loaded_evidence_refs=["request:E15:part:1"],
    )

    assert result.ok is True


def test_tool_agent_is_not_held_to_the_single_target_evidence_contract() -> None:
    # Reproduces the live failure once understand_request started reaching
    # this path: "Now give me a review of infrastructure status" and "Ok,
    # but hardware?" both got destination="tool_agent" with
    # requires_live_evidence=True (a fleet-wide request has no single host to
    # scope get_recent_state_changes/get_downtime_problems to, so this
    # four-tool set can never be satisfied there) and both hard-failed with
    # mandatory_evidence_missing every time. The single-target contract
    # belongs to infra_evidence/explicit_escalation/delegation only.
    result = validate_final_answer(
        answer="92 hosts UP, 18 WARN, 5 CRIT.",
        user_text="Now give me a review of infrastructure status",
        route_decision={
            "destination": "tool_agent",
            "decision_status": "selected",
            "policy": {"requires_live_evidence": True},
        },
        evidence_records=[],
    )

    assert result.ok is True


def test_infra_evidence_still_requires_the_full_mandatory_set() -> None:
    # Narrowing the gate to destination must not weaken the one path it was
    # actually written for.
    result = validate_final_answer(
        answer="node3 is UP",
        user_text="Show node3",
        route_decision={
            "destination": "infra_evidence",
            "decision_status": "selected",
            "policy": {},
        },
        evidence_records=[],
    )

    assert result.ok is False
    assert result.error.startswith("mandatory_evidence_missing:")


def test_explicit_delegation_still_requires_the_full_mandatory_set() -> None:
    # requires_live_evidence remains meaningful for the destinations it was
    # always paired with -- only the destination-agnostic OR is gone.
    result = validate_final_answer(
        answer="Analysis",
        user_text="Run E3 for node3",
        route_decision={
            "destination": "explicit_escalation",
            "decision_status": "selected",
            "policy": {"requires_live_evidence": True},
        },
        evidence_records=[],
    )

    assert result.ok is False
    assert result.error.startswith("mandatory_evidence_missing:")
