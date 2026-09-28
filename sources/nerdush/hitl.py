from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal, Protocol, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from redis.asyncio import Redis
from redis.exceptions import WatchError

from nerdush.config import HitlSettings

ActionStatus = Literal[
    "pending",
    "approved",
    "rejected",
    "expired",
    "executing",
    "completed",
    "failed",
]
RiskLevel = Literal["low", "medium", "high", "critical"]
JsonScalar = str | int | float | bool | None
_SENSITIVE_PARAMETER_MARKERS = (
    "credential",
    "password",
    "private_key",
    "secret",
    "token",
)


class ActionPolicyDenied(RuntimeError):
    """A code-level action policy rejected the request."""


class ActionDecisionRejected(RuntimeError):
    """A decision cannot be applied to the selected proposal."""


ActionValidator = Callable[["ActionProposal"], Awaitable[None]]
ActionExecutor = Callable[["ActionProposal", str], Awaitable[Mapping[str, Any]]]


@dataclass(frozen=True, slots=True)
class ActionDefinition:
    """A code-owned state-changing action, never synthesized by a model."""

    name: str
    title: str
    risk: RiskLevel
    allowed_parameters: frozenset[str]
    validator: ActionValidator
    executor: ActionExecutor
    requires_fresh_evidence: bool = True


@dataclass(frozen=True, slots=True)
class ActionProposal:
    proposal_id: str
    action: str
    title: str
    description: str
    risk: RiskLevel
    target: str
    parameters: dict[str, JsonScalar]
    requested_by_user_id: int
    chat_id: int
    thread_id: str
    request_id: str
    created_at: float
    expires_at: float
    evidence_expires_at: float
    idempotency_key: str
    status: ActionStatus = "pending"
    decision_by_user_id: int = 0
    decision_at: float = 0.0
    completed_at: float = 0.0
    result_code: str = ""

    # Produce public payload for this module's workflow.
    def public_payload(self) -> dict[str, object]:
        return {
            "schema": "nerdush.hitl.v1",
            "proposal_id": self.proposal_id,
            "action": self.action,
            "title": self.title,
            "description": self.description,
            "risk": self.risk,
            "target": self.target,
            "parameters": dict(self.parameters),
            "expires_at": self.expires_at,
        }

    # Produce as json for this module's workflow.
    def as_json(self) -> str:
        return json.dumps(
            asdict(self),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    # Produce from json for this module's workflow.
    @classmethod
    def from_json(cls, raw: str) -> ActionProposal:
        payload = json.loads(raw)
        payload["parameters"] = _safe_parameters(payload.get("parameters", {}))
        return cls(**payload)


@dataclass(frozen=True, slots=True)
class ActionAuditEvent:
    proposal_id: str
    status: ActionStatus
    occurred_at: float
    actor_user_id: int = 0
    code: str = ""

    # Produce as json for this module's workflow.
    def as_json(self) -> str:
        return json.dumps(
            asdict(self),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )


class ActionStore(Protocol):
    # Create the requested value.
    async def create(self, proposal: ActionProposal) -> None: ...

    # Retrieve the requested value.
    async def get(self, proposal_id: str) -> ActionProposal | None: ...

    # Produce transition for this module's workflow.
    async def transition(
        self,
        proposal_id: str,
        *,
        expected: frozenset[ActionStatus],
        status: ActionStatus,
        actor_user_id: int = 0,
        code: str = "",
    ) -> ActionProposal: ...

    # Produce audit for this module's workflow.
    async def audit(self, proposal_id: str) -> tuple[ActionAuditEvent, ...]: ...


class RedisActionStore:
    """Durable proposal state plus append-only audit events."""

    # Initialize RedisActionStore from the supplied settings and collaborators.
    def __init__(self, redis: Redis, *, audit_ttl_seconds: int) -> None:
        self.redis = redis
        self.audit_ttl_seconds = max(86_400, int(audit_ttl_seconds))

    # Build the proposal key from proposal_id.
    @staticmethod
    def _proposal_key(proposal_id: str) -> str:
        return f"nerdush:hitl:proposal:v1:{proposal_id}"

    # Build the audit key from proposal_id.
    @staticmethod
    def _audit_key(proposal_id: str) -> str:
        return f"nerdush:hitl:audit:v1:{proposal_id}"

    # Create the requested value.
    async def create(self, proposal: ActionProposal) -> None:
        key = self._proposal_key(proposal.proposal_id)
        created = await self.redis.set(
            key,
            proposal.as_json(),
            nx=True,
            ex=self.audit_ttl_seconds,
        )
        if not created:
            raise ActionPolicyDenied("duplicate_action_proposal")
        await self._append_audit(
            ActionAuditEvent(
                proposal_id=proposal.proposal_id,
                status="pending",
                occurred_at=proposal.created_at,
                actor_user_id=proposal.requested_by_user_id,
                code="approval_required",
            )
        )

    # Retrieve the requested value.
    async def get(self, proposal_id: str) -> ActionProposal | None:
        raw = await self.redis.get(self._proposal_key(proposal_id))
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        return ActionProposal.from_json(str(raw))

    # Produce transition for this module's workflow.
    async def transition(
        self,
        proposal_id: str,
        *,
        expected: frozenset[ActionStatus],
        status: ActionStatus,
        actor_user_id: int = 0,
        code: str = "",
    ) -> ActionProposal:
        key = self._proposal_key(proposal_id)
        for _attempt in range(5):
            async with self.redis.pipeline(transaction=True) as pipe:
                try:
                    await pipe.watch(key)
                    raw = await pipe.get(key)
                    if not raw:
                        raise ActionDecisionRejected("action_proposal_not_found")
                    if isinstance(raw, bytes):
                        raw = raw.decode("utf-8")
                    current = ActionProposal.from_json(str(raw))
                    if current.status not in expected:
                        raise ActionDecisionRejected(
                            f"action_status_is_{current.status}"
                        )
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
                        completed_at=(
                            now if status in {"completed", "failed"} else 0.0
                        ),
                        result_code=str(code)[:128],
                    )
                    event = ActionAuditEvent(
                        proposal_id=proposal_id,
                        status=status,
                        occurred_at=now,
                        actor_user_id=actor_user_id,
                        code=str(code)[:128],
                    )
                    audit_key = self._audit_key(proposal_id)
                    pipe.multi()
                    pipe.set(key, updated.as_json(), ex=self.audit_ttl_seconds)
                    pipe.rpush(audit_key, event.as_json())
                    pipe.expire(audit_key, self.audit_ttl_seconds)
                    await pipe.execute()
                    return updated
                except WatchError:
                    continue
        raise ActionDecisionRejected("action_transition_conflict")

    # Produce audit for this module's workflow.
    async def audit(self, proposal_id: str) -> tuple[ActionAuditEvent, ...]:
        rows = await self.redis.lrange(self._audit_key(proposal_id), 0, -1)
        events: list[ActionAuditEvent] = []
        for raw in rows:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            events.append(ActionAuditEvent(**json.loads(str(raw))))
        return tuple(events)

    # Produce append audit for this module's workflow.
    async def _append_audit(self, event: ActionAuditEvent) -> None:
        key = self._audit_key(event.proposal_id)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.rpush(key, event.as_json())
            pipe.expire(key, self.audit_ttl_seconds)
            await pipe.execute()


class ActionGraphState(TypedDict, total=False):
    proposal_id: str
    outcome: dict[str, object]


class ActionGateway:
    """Fail-closed authorization, interrupt/resume, and exactly-once claim gate."""

    # Initialize ActionGateway from the supplied settings and collaborators.
    def __init__(
        self,
        *,
        settings: HitlSettings,
        store: ActionStore,
        checkpointer: Any,
        definitions: tuple[ActionDefinition, ...] = (),
    ) -> None:
        self.settings = settings
        self.store = store
        self._definitions = {item.name: item for item in definitions}
        if len(self._definitions) != len(definitions):
            raise ValueError("duplicate HITL action definition")

        builder = StateGraph(ActionGraphState)
        builder.add_node("authorize_and_execute", self._authorize_and_execute)
        builder.add_edge(START, "authorize_and_execute")
        builder.add_edge("authorize_and_execute", END)
        self.graph = builder.compile(checkpointer=checkpointer)

    # Register the requested value.
    def register(self, definition: ActionDefinition) -> None:
        if definition.name in self._definitions:
            raise ValueError(f"duplicate HITL action: {definition.name}")
        self._definitions[definition.name] = definition

    # Produce propose for this module's workflow.
    async def propose(
        self,
        *,
        action: str,
        description: str,
        target: str,
        parameters: Mapping[str, JsonScalar],
        requested_by_user_id: int,
        chat_id: int,
        thread_id: str,
        request_id: str,
        evidence_expires_at: float = 0.0,
    ) -> ActionProposal:
        definition = self._definition_for(action)
        self._require_user_permission(requested_by_user_id)
        normalized = _safe_parameters(parameters)
        unknown = sorted(set(normalized) - definition.allowed_parameters)
        if unknown:
            raise ActionPolicyDenied(
                "action_parameters_not_allowed:" + ",".join(unknown)
            )
        now = time.time()
        proposal_id = uuid.uuid4().hex
        idempotency_payload = json.dumps(
            {
                "action": action,
                "parameters": normalized,
                "request_id": request_id,
                "target": target,
                "user_id": requested_by_user_id,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        proposal = ActionProposal(
            proposal_id=proposal_id,
            action=action,
            title=definition.title[:256],
            description=str(description)[: self.settings.max_description_chars],
            risk=definition.risk,
            target=str(target)[:256],
            parameters=normalized,
            requested_by_user_id=int(requested_by_user_id),
            chat_id=int(chat_id),
            thread_id=str(thread_id)[:512],
            request_id=str(request_id)[:128],
            created_at=now,
            expires_at=now + self.settings.approval_ttl_seconds,
            evidence_expires_at=max(0.0, float(evidence_expires_at)),
            idempotency_key=hashlib.sha256(
                idempotency_payload.encode()
            ).hexdigest(),
        )
        if definition.requires_fresh_evidence and proposal.evidence_expires_at <= now:
            raise ActionPolicyDenied("fresh_evidence_required")
        await definition.validator(proposal)
        await self.store.create(proposal)
        result = await self.graph.ainvoke(
            {"proposal_id": proposal_id},
            config=self._config(proposal_id),
        )
        if "__interrupt__" not in result:
            raise RuntimeError("HITL graph did not interrupt before execution")
        return proposal

    # Produce decide for this module's workflow.
    async def decide(
        self,
        proposal_id: str,
        *,
        user_id: int,
        chat_id: int,
        approved: bool,
    ) -> ActionProposal:
        proposal = await self.store.get(proposal_id)
        if proposal is None:
            raise ActionDecisionRejected("action_proposal_not_found")
        self._require_user_permission(user_id)
        if proposal.requested_by_user_id != user_id:
            raise ActionDecisionRejected("confirming_identity_mismatch")
        if proposal.chat_id != int(chat_id):
            raise ActionDecisionRejected("confirming_chat_mismatch")
        await self.graph.ainvoke(
            Command(
                resume={
                    "approved": bool(approved),
                    "user_id": int(user_id),
                    "decided_at": time.time(),
                }
            ),
            config=self._config(proposal_id),
        )
        current = await self.store.get(proposal_id)
        if current is None:
            raise ActionDecisionRejected("action_proposal_not_found")
        return current

    # Retrieve the requested value.
    async def get(self, proposal_id: str) -> ActionProposal | None:
        return await self.store.get(proposal_id)

    # Produce audit for this module's workflow.
    async def audit(self, proposal_id: str) -> tuple[ActionAuditEvent, ...]:
        return await self.store.audit(proposal_id)

    # Produce authorize and execute for this module's workflow.
    async def _authorize_and_execute(
        self, state: ActionGraphState
    ) -> dict[str, object]:
        proposal_id = str(state["proposal_id"])
        proposal = await self.store.get(proposal_id)
        if proposal is None:
            return {"outcome": {"status": "failed", "code": "not_found"}}
        decision = interrupt(proposal.public_payload())
        if not isinstance(decision, Mapping):
            raise ActionDecisionRejected("invalid_action_decision")
        user_id = int(decision.get("user_id", 0))
        approved = decision.get("approved") is True
        self._require_user_permission(user_id)
        if user_id != proposal.requested_by_user_id:
            raise ActionDecisionRejected("confirming_identity_mismatch")
        if not approved:
            rejected = await self.store.transition(
                proposal_id,
                expected=frozenset({"pending"}),
                status="rejected",
                actor_user_id=user_id,
                code="human_rejected",
            )
            return {"outcome": {"status": rejected.status}}

        now = time.time()
        if now > proposal.expires_at:
            expired = await self.store.transition(
                proposal_id,
                expected=frozenset({"pending"}),
                status="expired",
                actor_user_id=user_id,
                code="approval_expired",
            )
            return {"outcome": {"status": expired.status}}

        definition = self._definition_for(proposal.action)
        if (
            definition.requires_fresh_evidence
            and now > proposal.evidence_expires_at
        ):
            expired = await self.store.transition(
                proposal_id,
                expected=frozenset({"pending"}),
                status="expired",
                actor_user_id=user_id,
                code="evidence_expired",
            )
            return {"outcome": {"status": expired.status}}

        await definition.validator(proposal)
        await self.store.transition(
            proposal_id,
            expected=frozenset({"pending"}),
            status="approved",
            actor_user_id=user_id,
            code="human_approved",
        )
        executing = await self.store.transition(
            proposal_id,
            expected=frozenset({"approved"}),
            status="executing",
            actor_user_id=user_id,
            code="execution_claimed",
        )
        try:
            result = await definition.executor(
                executing,
                executing.idempotency_key,
            )
            result_code = str(result.get("code", "completed"))[:128]
            completed = await self.store.transition(
                proposal_id,
                expected=frozenset({"executing"}),
                status="completed",
                actor_user_id=user_id,
                code=result_code,
            )
            return {
                "outcome": {
                    "status": completed.status,
                    "code": completed.result_code,
                }
            }
        except Exception as exc:  # noqa: BLE001 - state-changing executor boundary
            failed = await self.store.transition(
                proposal_id,
                expected=frozenset({"executing"}),
                status="failed",
                actor_user_id=user_id,
                code=type(exc).__name__,
            )
            return {
                "outcome": {
                    "status": failed.status,
                    "code": failed.result_code,
                }
            }

    # Produce definition for for this module's workflow.
    def _definition_for(self, action: str) -> ActionDefinition:
        if not self.settings.enabled:
            raise ActionPolicyDenied("hitl_disabled")
        definition = self._definitions.get(str(action))
        if definition is None:
            raise ActionPolicyDenied("state_changing_action_not_registered")
        return definition

    # Require user permission.
    def _require_user_permission(self, user_id: int) -> None:
        if int(user_id) not in self.settings.allowed_user_ids:
            raise ActionPolicyDenied("state_changing_action_not_permitted")

    # Produce config for this module's workflow.
    @staticmethod
    def _config(proposal_id: str) -> dict[str, dict[str, str]]:
        return {"configurable": {"thread_id": f"hitl:{proposal_id}"}}


# Produce safe parameters for this module's workflow.
def _safe_parameters(values: Mapping[str, object]) -> dict[str, JsonScalar]:
    if len(values) > 32:
        raise ActionPolicyDenied("too_many_action_parameters")
    result: dict[str, JsonScalar] = {}
    for raw_key, raw_value in values.items():
        key = str(raw_key).strip()
        if not key or len(key) > 64:
            raise ActionPolicyDenied("invalid_action_parameter_name")
        lowered = key.casefold()
        if any(marker in lowered for marker in _SENSITIVE_PARAMETER_MARKERS):
            raise ActionPolicyDenied(f"sensitive_action_parameter:{key}")
        if isinstance(raw_value, str):
            value: JsonScalar = raw_value[:256]
        elif raw_value is None or isinstance(raw_value, (int, float, bool)):
            value = raw_value
        else:
            raise ActionPolicyDenied(f"unsafe_action_parameter:{key}")
        result[key] = value
    return result
