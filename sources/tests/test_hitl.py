import asyncio
import time
from dataclasses import replace

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from nerdush.config import HitlSettings
from nerdush.hitl import (
    ActionAuditEvent,
    ActionDecisionRejected,
    ActionDefinition,
    ActionGateway,
    ActionPolicyDenied,
    ActionProposal,
)


class MemoryActionStore:
    # Initialize MemoryActionStore from the supplied settings and collaborators.
    def __init__(self) -> None:
        self.proposals: dict[str, ActionProposal] = {}
        self.events: dict[str, list[ActionAuditEvent]] = {}

    # Create the requested value.
    async def create(self, proposal: ActionProposal) -> None:
        if proposal.proposal_id in self.proposals:
            raise ActionPolicyDenied("duplicate_action_proposal")
        self.proposals[proposal.proposal_id] = proposal
        self.events[proposal.proposal_id] = [
            ActionAuditEvent(
                proposal_id=proposal.proposal_id,
                status="pending",
                occurred_at=proposal.created_at,
                actor_user_id=proposal.requested_by_user_id,
                code="approval_required",
            )
        ]

    # Retrieve the requested value.
    async def get(self, proposal_id: str) -> ActionProposal | None:
        return self.proposals.get(proposal_id)

    # Set up the test scenario for transition.
    async def transition(
        self,
        proposal_id: str,
        *,
        expected,
        status,
        actor_user_id: int = 0,
        code: str = "",
    ) -> ActionProposal:
        current = self.proposals[proposal_id]
        if current.status not in expected:
            raise ActionDecisionRejected(f"action_status_is_{current.status}")
        now = time.time()
        updated = replace(
            current,
            status=status,
            decision_by_user_id=(
                actor_user_id
                if status in {"approved", "rejected", "expired"}
                else current.decision_by_user_id
            ),
            decision_at=(
                now
                if status in {"approved", "rejected", "expired"}
                else current.decision_at
            ),
            completed_at=(now if status in {"completed", "failed"} else 0.0),
            result_code=code,
        )
        self.proposals[proposal_id] = updated
        self.events[proposal_id].append(
            ActionAuditEvent(
                proposal_id=proposal_id,
                status=status,
                occurred_at=now,
                actor_user_id=actor_user_id,
                code=code,
            )
        )
        return updated

    # Set up the test scenario for audit.
    async def audit(self, proposal_id: str) -> tuple[ActionAuditEvent, ...]:
        return tuple(self.events.get(proposal_id, []))


# Set up the test scenario for gateway.
def _gateway(
    *,
    requires_fresh_evidence: bool = True,
    executor_error: bool = False,
):
    store = MemoryActionStore()
    executions: list[tuple[str, str]] = []
    validations: list[str] = []

    # Validate the requested value.
    async def validate(proposal: ActionProposal) -> None:
        validations.append(proposal.proposal_id)
        if proposal.target != "node2":
            raise ActionPolicyDenied("target_not_allowed")

    # Execute the requested value.
    async def execute(proposal: ActionProposal, idempotency_key: str):
        executions.append((proposal.proposal_id, idempotency_key))
        if executor_error:
            raise ConnectionError("ambiguous write outcome")
        return {"code": "change_applied"}

    gateway = ActionGateway(
        settings=HitlSettings(allowed_user_ids={11, 12}),
        store=store,
        checkpointer=InMemorySaver(),
        definitions=(
            ActionDefinition(
                name="test_change",
                title="Test state change",
                risk="medium",
                allowed_parameters=frozenset({"mode"}),
                validator=validate,
                executor=execute,
                requires_fresh_evidence=requires_fresh_evidence,
            ),
        ),
    )
    return gateway, store, executions, validations


# Set up the test scenario for propose.
def _propose(gateway: ActionGateway, *, evidence_expires_at: float):
    return asyncio.run(
        gateway.propose(
            action="test_change",
            description="Apply the reviewed test change",
            target="node2",
            parameters={"mode": "safe"},
            requested_by_user_id=11,
            chat_id=-1001,
            thread_id="telegram:-1001:0:11:session",
            request_id="request-1",
            evidence_expires_at=evidence_expires_at,
        )
    )


# Regression case: action interrupts then executes once after matching human approval.
def test_action_interrupts_then_executes_once_after_matching_human_approval() -> None:
    gateway, store, executions, validations = _gateway()
    proposal = _propose(gateway, evidence_expires_at=time.time() + 60)

    assert proposal.status == "pending"
    assert executions == []
    assert proposal.public_payload()["schema"] == "nerdush.hitl.v1"

    completed = asyncio.run(
        gateway.decide(
            proposal.proposal_id,
            user_id=11,
            chat_id=-1001,
            approved=True,
        )
    )
    duplicate = asyncio.run(
        gateway.decide(
            proposal.proposal_id,
            user_id=11,
            chat_id=-1001,
            approved=True,
        )
    )

    assert completed.status == "completed"
    assert completed.result_code == "change_applied"
    assert duplicate.status == "completed"
    assert len(executions) == 1
    assert executions[0][1] == proposal.idempotency_key
    assert len(validations) == 2
    assert [event.status for event in asyncio.run(store.audit(proposal.proposal_id))] == [
        "pending",
        "approved",
        "executing",
        "completed",
    ]


# Regression case: rejection never executes action.
def test_rejection_never_executes_action() -> None:
    gateway, store, executions, _validations = _gateway()
    proposal = _propose(gateway, evidence_expires_at=time.time() + 60)

    rejected = asyncio.run(
        gateway.decide(
            proposal.proposal_id,
            user_id=11,
            chat_id=-1001,
            approved=False,
        )
    )

    assert rejected.status == "rejected"
    assert executions == []
    assert [event.status for event in asyncio.run(store.audit(proposal.proposal_id))] == [
        "pending",
        "rejected",
    ]


# Regression case: executor failure is recorded and never retried.
def test_executor_failure_is_recorded_and_never_retried() -> None:
    gateway, store, executions, _validations = _gateway(executor_error=True)
    proposal = _propose(gateway, evidence_expires_at=time.time() + 60)

    failed = asyncio.run(
        gateway.decide(
            proposal.proposal_id,
            user_id=11,
            chat_id=-1001,
            approved=True,
        )
    )
    duplicate = asyncio.run(
        gateway.decide(
            proposal.proposal_id,
            user_id=11,
            chat_id=-1001,
            approved=True,
        )
    )

    assert failed.status == "failed"
    assert failed.result_code == "ConnectionError"
    assert duplicate.status == "failed"
    assert len(executions) == 1
    assert [event.status for event in asyncio.run(store.audit(proposal.proposal_id))] == [
        "pending",
        "approved",
        "executing",
        "failed",
    ]


# Regression case: confirming identity and chat are rechecked before resume.
def test_confirming_identity_and_chat_are_rechecked_before_resume() -> None:
    gateway, _store, executions, _validations = _gateway()
    proposal = _propose(gateway, evidence_expires_at=time.time() + 60)

    with pytest.raises(ActionDecisionRejected, match="identity_mismatch"):
        asyncio.run(
            gateway.decide(
                proposal.proposal_id,
                user_id=12,
                chat_id=-1001,
                approved=True,
            )
        )
    with pytest.raises(ActionDecisionRejected, match="chat_mismatch"):
        asyncio.run(
            gateway.decide(
                proposal.proposal_id,
                user_id=11,
                chat_id=-2002,
                approved=True,
            )
        )

    assert executions == []


# Regression case: stale evidence fails closed before and after interrupt.
def test_stale_evidence_fails_closed_before_and_after_interrupt() -> None:
    gateway, store, executions, _validations = _gateway()
    with pytest.raises(ActionPolicyDenied, match="fresh_evidence_required"):
        _propose(gateway, evidence_expires_at=time.time() - 1)

    proposal = _propose(gateway, evidence_expires_at=time.time() + 0.02)
    time.sleep(0.03)
    expired = asyncio.run(
        gateway.decide(
            proposal.proposal_id,
            user_id=11,
            chat_id=-1001,
            approved=True,
        )
    )

    assert expired.status == "expired"
    assert expired.result_code == "evidence_expired"
    assert executions == []
    assert asyncio.run(store.get(proposal.proposal_id)).status == "expired"


# Regression case: unregistered actions and unsafe parameters are unavailable.
def test_unregistered_actions_and_unsafe_parameters_are_unavailable() -> None:
    gateway, _store, _executions, _validations = _gateway(
        requires_fresh_evidence=False
    )
    with pytest.raises(ActionPolicyDenied, match="not_registered"):
        asyncio.run(
            gateway.propose(
                action="unknown_change",
                description="unknown",
                target="node2",
                parameters={},
                requested_by_user_id=11,
                chat_id=-1001,
                thread_id="thread-1",
                request_id="request-1",
            )
        )
    with pytest.raises(ActionPolicyDenied, match="sensitive_action_parameter"):
        asyncio.run(
            gateway.propose(
                action="test_change",
                description="unsafe",
                target="node2",
                parameters={"credential": "must-not-enter-HITL"},
                requested_by_user_id=11,
                chat_id=-1001,
                thread_id="thread-1",
                request_id="request-1",
            )
        )


# Regression case: empty action permission allowlist is fail closed.
def test_empty_action_permission_allowlist_is_fail_closed() -> None:
    # Validate the requested value.
    async def validate(_proposal: ActionProposal) -> None:
        return None

    # Execute the requested value.
    async def execute(_proposal: ActionProposal, _idempotency_key: str):
        return {"code": "unexpected"}

    gateway = ActionGateway(
        settings=HitlSettings(),
        store=MemoryActionStore(),
        checkpointer=InMemorySaver(),
        definitions=(
            ActionDefinition(
                name="blocked_change",
                title="Blocked change",
                risk="low",
                allowed_parameters=frozenset(),
                validator=validate,
                executor=execute,
                requires_fresh_evidence=False,
            ),
        ),
    )

    with pytest.raises(ActionPolicyDenied, match="not_permitted"):
        asyncio.run(
            gateway.propose(
                action="blocked_change",
                description="blocked",
                target="node2",
                parameters={},
                requested_by_user_id=11,
                chat_id=-1001,
                thread_id="thread-1",
                request_id="request-1",
            )
        )
