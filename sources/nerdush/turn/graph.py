"""One domain-independent LangGraph lifecycle, with injected phase owners.

Only the graph schedules phases. No node calls another node. Checkpoints carry
strict JSON contracts rather than Python instances or arbitrary SDK messages.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TypedDict
from weakref import WeakValueDictionary

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.errors import GraphBubbleUp, NodeCancelledError
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from nerdush.contracts.base import digest
from nerdush.contracts.catalog import RuntimeCatalogSnapshot
from nerdush.contracts.composition import (
    OutcomeValidationRequest,
    OutcomeValidationResponse,
)
from nerdush.contracts.identity import Problem
from nerdush.contracts.invariants import (
    check_approval,
    check_execution,
    check_outcome,
    check_persisted,
)
from nerdush.contracts.lifecycle import (
    ApprovalRequest,
    CompositionRequest,
    CompositionResult,
    ExecutionRoundRequest,
    ExecutionRoundResult,
    LifecyclePolicy,
    ModelCallCounts,
    PhaseEvent,
    RunIdentity,
    TurnRequest,
    TurnResume,
    TurnState,
)
from nerdush.contracts.lifecycle_ports import (
    CompositionPort,
    RoundExecutionPort,
    TurnUnderstandingPort,
)
from nerdush.contracts.memory import MemorySnapshot
from nerdush.contracts.memory_runtime import CommitContext, dynamics, next_sequence
from nerdush.contracts.outcome import ValidatedOutcome
from nerdush.contracts.persistence import PersistedTurn, TurnCommit
from nerdush.contracts.planning import CompiledTurnPlan, PlanningPolicy
from nerdush.contracts.ports import MemoryPort, PlanCompilerPort, ValidationPort
from nerdush.contracts.understanding import UnderstandingResult
from nerdush.observability.logging import diagnostics
from nerdush.observability.progress import emit_progress

from .checks import (
    LifecycleViolation,
    account,
    additional_steps,
    authority_now,
    bound_state,
    draft_binding,
    preserved_evidence,
    remaining,
)

PHASES = ("intake", "understand_turn", "compile_plan", "execute_plan",
          "compose_answer", "validate_outcome", "persist_turn")
TERMINAL = {"completed", "failed", "rejected", "cancelled"}
logger = logging.getLogger(__name__)


class _Checkpoint(TypedDict):
    payload: str


@dataclass(frozen=True)
class LifecyclePorts:
    memory: MemoryPort
    understanding: TurnUnderstandingPort
    compiler: PlanCompilerPort
    executor: RoundExecutionPort
    composer: CompositionPort
    validator: ValidationPort


def development_checkpointer():
    """Explicitly ephemeral: test/development checkpoints, never durable memory."""
    return InMemorySaver(serde=JsonPlusSerializer(pickle_fallback=False,
                                                 allowed_json_modules=(), allowed_msgpack_modules=()))


class TurnLifecycle:
    def __init__(self, ports: LifecyclePorts, *, catalog: RuntimeCatalogSnapshot,
                 planning_policy: PlanningPolicy, policy: LifecyclePolicy, checkpointer,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        if checkpointer is None:
            raise ValueError("lifecycle_requires_explicit_checkpointer")
        self._ports, self._catalog = ports, RuntimeCatalogSnapshot.model_validate(catalog)
        self._planning, self._policy = PlanningPolicy.model_validate(planning_policy), LifecyclePolicy.model_validate(policy)
        self._clock = clock
        self._checkpointer = checkpointer
        self._locks = WeakValueDictionary()
        graph = StateGraph(_Checkpoint)
        handlers = (self._intake, self._understand, self._compile, self._execute,
                    self._compose, self._validate, self._persist)
        for phase, handler in zip(PHASES, handlers):
            graph.add_node(phase, self._node(phase, handler))
        graph.add_edge(START, "intake")
        for phase, following in zip(PHASES[:3], PHASES[1:4]):
            graph.add_conditional_edges(phase, self._forward(following), {following: following, END: END})
        graph.add_conditional_edges("execute_plan", self._after_execution,
                                    {"execute_plan": "execute_plan", "compose_answer": "compose_answer", END: END})
        graph.add_conditional_edges("compose_answer", self._forward("validate_outcome"),
                                    {"validate_outcome": "validate_outcome", END: END})
        graph.add_conditional_edges("validate_outcome", self._after_validation,
                                    {"compose_answer": "compose_answer", "persist_turn": "persist_turn", END: END})
        graph.add_edge("persist_turn", END)
        self._graph = graph.compile(checkpointer=checkpointer, name="nerdush-v2-turn")

    def topology(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted((edge.source, edge.target) for edge in self._graph.get_graph().edges))

    def _config(self, identity: RunIdentity):
        # Actor is checked separately, so a second actor cannot claim the same request key.
        key = digest([identity.scope.model_dump(mode="json"), identity.request_key])
        return {"configurable": {"thread_id": key}, "callbacks": [],
                "recursion_limit": 16 + self._policy.max_investigation_rounds
                + 2 * max(p.limits.max_repair_attempts for p in self._planning.engines)}

    def _lock(self, identity):
        key = self._config(identity)["configurable"]["thread_id"]
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _decode(self, values) -> TurnState:
        state = TurnState.model_validate_json(values["payload"], strict=True)
        bound_state(state, self._catalog, self._planning, self._policy)
        return state

    async def inspect(self, identity: RunIdentity) -> TurnState | None:
        identity = RunIdentity.model_validate(identity)
        snapshot = await self._graph.aget_state(self._config(identity))
        if not snapshot.values:
            return None
        state = self._decode(snapshot.values)
        turn = state.request.input
        if (turn.scope, turn.request_key, turn.actor_id) != (identity.scope, identity.request_key, identity.actor_id):
            raise LifecycleViolation("checkpoint_identity_mismatch")
        return state

    async def run(self, request: TurnRequest) -> TurnState:
        request = TurnRequest.model_validate(request)
        turn = request.input
        identity = RunIdentity(scope=turn.scope, request_key=turn.request_key, actor_id=turn.actor_id)
        async with self._lock(identity):
            existing = await self.inspect(identity)
            if existing is not None:
                if existing.request != request:
                    raise LifecycleViolation("request_key_payload_conflict")
                if existing.status == "running":
                    raise LifecycleViolation("incomplete_run_requires_reconciliation")
                if existing.status == "waiting_approval":
                    await self._pending_approval(identity, existing)
                return existing
            initial = TurnState(request=request, planning_policy_digest=self._planning.fingerprint(),
                                lifecycle_policy_digest=self._policy.fingerprint())
            bound_state(initial, self._catalog, self._planning, self._policy)
            result = await self._invoke({"payload": initial.canonical_json()}, identity)
            return self._decode(result)

    async def resume(self, identity: RunIdentity, reply: TurnResume) -> TurnState:
        identity, reply = RunIdentity.model_validate(identity), TurnResume.model_validate(reply)
        async with self._lock(identity):
            state = await self.inspect(identity)
            if state is None or state.status != "waiting_approval":
                raise LifecycleViolation("turn_is_not_waiting_for_approval")
            await self._pending_approval(identity, state)
            self._check_resume(state, reply)
            # Only this verified resume payload is accepted. No update/goto from transport.
            result = await self._invoke(Command(resume=reply.canonical_json()), identity)
            return self._decode(result)

    async def _pending_approval(self, identity, state):
        snapshot = await self._graph.aget_state(self._config(identity))
        checkpoint = await self._checkpointer.aget_tuple(self._config(identity))
        # A crash/cancellation after resume may leave the pre-interrupt state.
        # Pending resume/error writes mean effects could already have started.
        consumed = checkpoint is None or any(write[1] in {"__resume__", "__error__"}
                                               for write in checkpoint.pending_writes or ())
        tasks = snapshot.tasks
        if (consumed or len(tasks) != 1 or tasks[0].name != "execute_plan" or tasks[0].error
                or len(tasks[0].interrupts) != 1
                or tasks[0].interrupts[0].value != state.approval_request.model_dump(mode="json")):
            raise LifecycleViolation("incomplete_run_requires_reconciliation")

    async def _invoke(self, value, identity):
        try:
            return await self._graph.ainvoke(value, self._config(identity))
        except NodeCancelledError as error:
            raise asyncio.CancelledError() from error

    def _check_resume(self, state, reply):
        expected, grant = state.approval_request, reply.grant
        if expected is None or (reply.request_digest, reply.challenge_id) != (
            state.request.fingerprint(), expected.challenge_id
        ):
            raise LifecycleViolation("approval_challenge_mismatch")
        turn, now = state.request.input, self._now()
        if (grant.scope, grant.actor_id, grant.plan_digest) != (turn.scope, turn.actor_id, state.plan.fingerprint()):
            raise LifecycleViolation("approval_identity_mismatch")
        if not grant.decided_at <= now < grant.expires_at:
            raise LifecycleViolation("approval_not_current")
        if grant.decision == "approved":
            authority_now(state, now)
            check_approval(turn, state.plan, grant, now)

    def _now(self):
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise LifecycleViolation("clock_must_be_timezone_aware")
        return now.astimezone(timezone.utc)

    def _node(self, phase, handler):
        async def invoke(values: _Checkpoint):
            state = self._decode(values)
            turn = state.request.input
            policy = diagnostics()
            identity = (f" request_key={turn.request_key} turn_id={turn.turn_id}"
                        if policy.request_ids else "")
            started = time.perf_counter()
            emit_progress(turn.request_key, phase, "started")
            if policy.stage_events:
                logger.info("TURN_PHASE_START phase=%s%s", phase, identity)
            try:
                result = await handler(state)
                bound_state(result, self._catalog, self._planning, self._policy)
            except GraphBubbleUp:
                emit_progress(turn.request_key, phase, "paused")
                if policy.stage_events:
                    elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                               if policy.timings else "")
                    logger.info("TURN_PHASE_PAUSED phase=%s%s%s", phase, elapsed, identity)
                raise  # LangGraph interrupts are control flow, not failed phase outputs.
            except Exception as error:
                emit_progress(turn.request_key, phase, "failed")
                # asyncio cancellation is also propagated, never converted to a retry.
                code = (str(error) if isinstance(error, LifecycleViolation) else
                        "phase_timeout" if isinstance(error, TimeoutError) else "phase_contract_or_port_error")
                if phase == "persist_turn":
                    code = "persistence_requires_reconciliation"
                result = self._event(state, phase, "failed", problem=Problem(code=code,
                    message="Phase failed; inspect the phase owner before any retry.", related_ids=(phase,)),
                    status="failed")
                elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                           if policy.timings else "")
                logger.error("TURN_PHASE_FAILED phase=%s code=%s error_type=%s%s%s",
                    phase, code, type(error).__name__, elapsed, identity,
                    exc_info=policy.exception_tracebacks)
            else:
                emit_progress(turn.request_key, phase, "completed")
                if policy.stage_events:
                    event = result.trace[-1]
                    elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                               if policy.timings else "")
                    logger.info("TURN_PHASE_COMPLETE phase=%s outcome=%s status=%s%s%s",
                        phase, event.outcome, result.status, elapsed, identity)
            return {"payload": result.canonical_json()}
        return invoke

    def _event(self, state, phase, transition="completed", output=None, **changes):
        event = PhaseEvent(sequence=len(state.trace), phase=phase, outcome=transition,
                           input_digest=state.fingerprint(), output_digest=None if output is None else output.fingerprint(),
                           problem_code=changes["problem"].code if changes.get("problem") else None)
        return state.model_copy(update={**changes, "trace": (*state.trace, event)})

    def _forward(self, following):
        def route(values):
            return END if self._decode(values).status in TERMINAL else following
        return route

    def _after_execution(self, values):
        state = self._decode(values)
        return END if state.status in TERMINAL else "execute_plan" if state.additional_step_ids else "compose_answer"

    def _after_validation(self, values):
        state = self._decode(values)
        return END if state.status in TERMINAL else "persist_turn" if state.outcome is not None else "compose_answer"

    async def _intake(self, state):
        turn = state.request.input
        authority_now(state, self._now())
        memory = MemorySnapshot.model_validate(await asyncio.wait_for(
            self._ports.memory.load(turn.scope), timeout=self._policy.io_timeout_seconds))
        if memory.scope != turn.scope or memory.fingerprint() != turn.memory_snapshot_digest:
            raise LifecycleViolation("intake_memory_mismatch")
        if any(item.turn_id == turn.turn_id for item in memory.turns):
            raise LifecycleViolation("turn_already_in_history")
        dynamic = dynamics(memory)
        if dynamic is not None:
            if dynamic.closed:
                raise LifecycleViolation("memory_session_closed")
            if state.request.prior_intent is not None and state.request.prior_intent != dynamic.last_intent:
                raise LifecycleViolation("prior_intent_not_canonical")
        return self._event(state, "intake", output=memory, memory=memory)

    async def _understand(self, state):
        dynamic = dynamics(state.memory)
        prior = state.request.prior_intent if dynamic is None else dynamic.last_intent
        value = UnderstandingResult.model_validate(await asyncio.wait_for(self._ports.understanding.understand(
            state.request.input, state.memory, prior_intent=prior, explicit=state.request.explicit),
            timeout=self._policy.io_timeout_seconds))
        return self._event(state, "understand_turn", output=value, understanding=value)

    async def _compile(self, state):
        value = CompiledTurnPlan.model_validate(self._ports.compiler.compile(
            state.request.input, state.understanding.intent, state.memory, state.request.authority))
        if value.approval_required:
            challenge = ApprovalRequest(challenge_id=digest([state.request.fingerprint(), value.fingerprint()]),
                request_digest=state.request.fingerprint(), turn_id=value.turn_id, scope=value.scope,
                actor_id=state.request.input.actor_id, plan_digest=value.fingerprint(),
                authority_valid_until=value.authority_valid_until)
            return self._event(state, "compile_plan", "approval_required", value, plan=value,
                               approval_request=challenge, status="waiting_approval")
        return self._event(state, "compile_plan", output=value, plan=value)

    def _seconds_left(self, deadline):
        seconds = (deadline - self._now()).total_seconds()
        if seconds <= 0:
            raise LifecycleViolation("turn_execution_deadline_exceeded")
        return seconds

    async def _execute(self, state):
        approval = state.approval
        if state.plan.approval_required and approval is None:
            # No effectful call precedes the interrupt; this node restarts on resume.
            reply = TurnResume.model_validate_json(interrupt(state.approval_request.model_dump(mode="json")), strict=True)
            self._check_resume(state, reply)
            approval = reply.grant
            if approval.decision == "rejected":
                return self._event(state, "execute_plan", "cancelled", approval=approval, status="cancelled",
                    problem=Problem(code="approval_rejected", message="The requested plan was not approved."))
        authority_now(state, self._now())
        if approval is not None:
            check_approval(state.request.input, state.plan, approval, self._now())
        deadline = state.deadline_at or self._now() + timedelta(milliseconds=state.plan.limits.deadline_ms)
        request = ExecutionRoundRequest(plan=state.plan, memory=state.memory, round_index=state.execution_rounds,
            operation_key="execute:" + digest([state.request.fingerprint(), state.plan.fingerprint(), state.execution_rounds]),
            deadline_at=deadline, model_remaining=remaining(state), previous=state.execution,
            additional_step_ids=state.additional_step_ids, approval=approval)
        started_at = self._now()
        timeout = self._seconds_left(deadline)
        response = ExecutionRoundResult.model_validate(await asyncio.wait_for(
            self._ports.executor.execute_round(request), timeout=timeout))
        if response.request_digest != request.fingerprint():
            raise LifecycleViolation("execution_round_binding_mismatch")
        result = response.result
        check_execution(state.plan, result)
        completed_at = self._now()
        if not started_at <= result.context.live.as_of <= completed_at:
            raise LifecycleViolation("execution_completion_time_mismatch")
        if result.status == "completed" and not result.context.live.model_copy(update={"as_of": completed_at}).complete:
            raise LifecycleViolation("evidence_stale_at_completion")
        if state.execution is not None:
            preserved_evidence(state.plan, state.execution, result, state.additional_step_ids)
        used = account(state, response.used, request.model_remaining)
        additional_steps(state.plan, result, response.additional_step_ids)
        rounds = state.execution_rounds + 1
        if response.additional_step_ids and rounds >= self._policy.max_investigation_rounds:
            raise LifecycleViolation("investigation_round_budget_exhausted")
        return self._event(state, "execute_plan", "more_evidence" if response.additional_step_ids else "completed",
            response, execution=result, execution_rounds=rounds, additional_step_ids=response.additional_step_ids,
            model_used=used, deadline_at=deadline, approval=approval, status="running")

    async def _compose(self, state):
        allowance = remaining(state)
        if state.plan.model_evidence_gate == "complete" and not state.execution.context.live.complete:
            allowance = ModelCallCounts()  # A deterministic failure report remains possible.
        request = CompositionRequest(input=state.request.input, plan=state.plan, execution=state.execution,
            attempt=state.repair_attempt, model_remaining=allowance,
            operation_key="compose:" + digest([state.request.fingerprint(), state.execution.fingerprint(), state.repair_attempt]),
            previous_draft=state.draft, feedback=state.validation)
        timeout = self._seconds_left(state.deadline_at)
        response = CompositionResult.model_validate(await asyncio.wait_for(self._ports.composer.compose(request), timeout=timeout))
        if response.request_digest != request.fingerprint():
            raise LifecycleViolation("composition_binding_mismatch")
        draft_binding(state, response.draft)
        used = account(state, response.used, allowance)
        return self._event(state, "compose_answer", output=response, draft=response.draft,
                           validation=None, validation_audit=None, model_used=used)

    async def _validate(self, state):
        timeout = self._seconds_left(state.deadline_at)
        allowance = remaining(state)
        request = OutcomeValidationRequest(input=state.request.input, plan=state.plan,
            execution=state.execution, draft=state.draft, attempt=state.repair_attempt,
            model_remaining=allowance, operation_key="validate:" + digest([
                state.request.fingerprint(), state.draft.fingerprint(), state.repair_attempt]))
        response = OutcomeValidationResponse.model_validate(await asyncio.wait_for(
            self._ports.validator.validate(request), timeout=timeout))
        if response.request_digest != request.fingerprint():
            raise LifecycleViolation("validation_binding_mismatch")
        if response.audit is not None and response.audit.scope != state.plan.scope:
            raise LifecycleViolation("validation_audit_scope_mismatch")
        value = response.verdict
        used = account(state, response.used, allowance)
        if (value.turn_id, value.plan_digest, value.execution_digest, value.draft_digest, value.attempt) != (
            state.plan.turn_id, state.plan.fingerprint(), state.execution.fingerprint(),
            state.draft.fingerprint(), state.repair_attempt
        ):
            raise LifecycleViolation("validation_binding_mismatch")
        if value.status == "accepted":
            outcome = ValidatedOutcome(draft=state.draft, validation=value)
            check_outcome(state.plan, state.execution, outcome)
            return self._event(state, "validate_outcome", output=response, validation=value,
                               validation_audit=response.audit, outcome=outcome, model_used=used)
        if value.status == "repair_required" and state.repair_attempt < state.plan.limits.max_repair_attempts:
            return self._event(state, "validate_outcome", "repair_required", value,
                               validation=value, repair_attempt=state.repair_attempt + 1, model_used=used)
        return self._event(state, "validate_outcome", "rejected", response, validation=value, status="rejected", model_used=used,
            problem=Problem(code="validation_rejected" if value.status == "rejected" else "repair_budget_exhausted",
                            message="No validated answer is available for canonical history."))

    async def _persist(self, state):
        check_outcome(state.plan, state.execution, state.outcome)
        commit = TurnCommit(input=state.request.input, outcome=state.outcome,
                            expected_memory_digest=state.memory.fingerprint())
        context = CommitContext(intent=state.understanding.intent, validation_audit=state.validation_audit)
        receipt = PersistedTurn.model_validate(await asyncio.wait_for(self._ports.memory.commit(commit, context=context),
                                                                     timeout=self._policy.io_timeout_seconds))
        check_persisted(commit, receipt)
        expected_sequence = next_sequence(state.memory)
        if receipt.canonical.sequence != expected_sequence:
            raise LifecycleViolation("persisted_sequence_mismatch")
        return self._event(state, "persist_turn", output=receipt, receipt=receipt, status="completed")
