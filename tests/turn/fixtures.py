"""Hermetic port doubles. None represents an implemented V2 execution engine."""

from datetime import timedelta
from types import SimpleNamespace

from nerdush.contracts.base import digest
from nerdush.contracts.context import ContextBundle, KnowledgeBundle
from nerdush.contracts.composition import OutcomeValidationResponse
from nerdush.contracts.evidence import EvidenceBundle, EvidenceObservation
from nerdush.contracts.execution import ExecutionResult, StepOutcome
from nerdush.contracts.lifecycle import (ApprovalRequest, CompositionRequest, CompositionResult,
    ExecutionRoundRequest, ExecutionRoundResult, LifecyclePolicy, ModelCallCounts, RunIdentity,
    TurnRequest, TurnResume, TurnState)
from nerdush.contracts.memory import CanonicalTurn
from nerdush.contracts.outcome import AnswerDraft, ValidationResult
from nerdush.contracts.persistence import ApprovalGrant, PersistedTurn
from nerdush.contracts.understanding import UnderstandingResult
from tests.contracts.fixtures import NOW, issue
from tests.planning.fixtures import action_intent, fixture


class Memory:
    def __init__(self, snapshot):
        self.snapshot, self.commits, self.loads = snapshot, [], 0

    async def load(self, scope):
        self.loads += 1
        return self.snapshot

    async def commit(self, commit, *, context=None):
        self.commits.append(commit)
        assert commit.expected_memory_digest == self.snapshot.fingerprint()
        draft = commit.outcome.draft
        return PersistedTurn(scope=commit.input.scope, request_key=commit.input.request_key,
            commit_digest=commit.fingerprint(), committed_at=NOW,
            canonical=CanonicalTurn(turn_id=commit.input.turn_id,
                sequence=self.snapshot.turns[-1].sequence + 1 if self.snapshot.turns else 0,
                user_text=commit.input.user_text, assistant_text=draft.text,
                validated_outcome_digest=commit.outcome.fingerprint(), attachment_refs=draft.attachments))


class Understanding:
    def __init__(self, intent):
        self.intent, self.calls = intent, []

    async def understand(self, turn, memory, **kwargs):
        self.calls.append((turn, memory, kwargs))
        return UnderstandingResult(intent=self.intent, analysis=None, adaptive_used=False)


def execution(f, plan):
    evidence = EvidenceBundle(turn_id=plan.turn_id, scope=plan.scope, as_of=NOW, requirements=plan.evidence,
        observations=tuple(EvidenceObservation(requirement_id=r.requirement_id, key=r.key,
            status="present", source="fixture", observed_at=NOW, fresh_until=NOW + timedelta(seconds=30),
            raw=f.f.ref("raw:" + r.requirement_id)) for r in plan.evidence))
    return ExecutionResult(turn_id=plan.turn_id, scope=plan.scope, plan_id=plan.plan_id, plan_digest=plan.fingerprint(),
        status="clarification" if plan.decision != "ready" else "completed",
        problems=(issue("clarification"),) if plan.decision != "ready" else (),
        steps=tuple(StepOutcome(step_id=s.step_id, status="completed") for s in plan.steps),
        context=ContextBundle(turn_id=plan.turn_id, scope=plan.scope, live=evidence,
            knowledge=KnowledgeBundle(scope=plan.scope, status="disabled"), memory=f.f.memory))


class Executor:
    def __init__(self, f):
        self.f, self.calls, self.more, self.used = f, [], 0, ModelCallCounts()

    async def execute_round(self, request):
        self.calls.append(request)
        result = execution(self.f, request.plan)
        return ExecutionRoundResult(request_digest=request.fingerprint(), result=result, used=self.used,
            additional_step_ids=(request.plan.steps[0].step_id,) if request.round_index < self.more else ())


class Composer:
    def __init__(self):
        self.calls, self.used = [], ModelCallCounts()

    async def compose(self, request):
        self.calls.append(request)
        result = request.execution
        outcome = {"completed": "complete", "partial": "partial", "clarification": "clarification"}.get(result.status, "failure")
        return CompositionResult(request_digest=request.fingerprint(), used=self.used,
            draft=AnswerDraft(turn_id=request.input.turn_id, scope=request.input.scope,
                plan_digest=request.plan.fingerprint(), execution_digest=result.fingerprint(),
                text="Synthetic validated answer " + str(request.attempt), language=request.plan.output.language,
                outcome=outcome, evidence_refs=tuple(o.raw for o in result.context.live.observations if o.raw)))


class Validator:
    def __init__(self):
        self.calls, self.statuses = [], ["accepted"]

    async def validate(self, request):
        plan, result, draft, attempt = request.plan, request.execution, request.draft, request.attempt
        self.calls.append((plan, result, draft, attempt))
        status = self.statuses[min(attempt, len(self.statuses) - 1)]
        verdict = ValidationResult(turn_id=plan.turn_id, plan_digest=plan.fingerprint(), execution_digest=result.fingerprint(),
            draft_digest=draft.fingerprint(), status=status, attempt=attempt,
            problems=() if status == "accepted" else (issue("wrong_answer"),))
        return OutcomeValidationResponse(request_digest=request.fingerprint(), verdict=verdict)


def harness(engine="evidence_query", level=None):
    f = fixture()
    if engine == "action":
        intent = action_intent(f)
    else:
        kind = "query" if engine == "evidence_query" else engine
        intent = f.intent.model_copy(update={"kind": kind, "requested_consultation": level,
            "targets": () if engine in {"conversation", "provenance", "clarification"} else f.f.targets})
    policy = LifecyclePolicy(revision="test-1", max_investigation_rounds=3, io_timeout_seconds=1)
    request = TurnRequest(input=f.turn, authority=f.authority)
    memory, understanding, executor, composer, validator = Memory(f.f.memory), Understanding(intent), Executor(f), Composer(), Validator()
    identity = RunIdentity(scope=f.turn.scope, request_key=f.turn.request_key, actor_id=f.turn.actor_id)
    return SimpleNamespace(**locals())


def resume_reply(state, *, decision="approved"):
    turn = state.request.input
    grant = ApprovalGrant(approval_id="approval-1", scope=turn.scope, actor_id=turn.actor_id,
        plan_digest=state.plan.fingerprint(), decision=decision, decided_at=NOW, expires_at=NOW + timedelta(minutes=5))
    return TurnResume(request_digest=state.request.fingerprint(), challenge_id=state.approval_request.challenge_id, grant=grant)


def lifecycle_roots():
    h = harness()
    plan = h.f.compiler.compile(h.f.turn, h.intent, h.f.f.memory, h.f.authority)
    result = execution(h.f, plan)
    request = ExecutionRoundRequest(plan=plan, memory=h.f.f.memory, round_index=0, operation_key="execute:0",
        deadline_at=NOW + timedelta(seconds=30), model_remaining=ModelCallCounts(calls=2))
    response = ExecutionRoundResult(request_digest=request.fingerprint(), result=result)
    composition = CompositionRequest(input=h.f.turn, plan=plan, execution=result, attempt=0,
        operation_key="compose:0", model_remaining=ModelCallCounts(calls=2))
    draft = AnswerDraft(turn_id=plan.turn_id, scope=plan.scope, plan_digest=plan.fingerprint(), execution_digest=result.fingerprint(),
        outcome="complete", text="Synthetic answer", language="en")
    composed = CompositionResult(request_digest=composition.fingerprint(), draft=draft)
    challenge = ApprovalRequest(challenge_id=digest("challenge"), request_digest=h.request.fingerprint(),
        turn_id=plan.turn_id, scope=plan.scope, actor_id=h.f.turn.actor_id, plan_digest=plan.fingerprint(),
        authority_valid_until=h.f.authority.expires_at)
    state = TurnState(request=h.request, lifecycle_policy_digest=h.policy.fingerprint(),
        planning_policy_digest=h.f.policy.fingerprint(), memory=h.f.f.memory,
        understanding=UnderstandingResult(intent=h.intent, analysis=None, adaptive_used=False), plan=plan,
        approval_request=challenge)
    return (h.policy, h.request, request, response, composition, composed, challenge, resume_reply(state), state)


def mutation_harness():
    from nerdush.contracts.base import JsonObject
    from nerdush.contracts.catalog_resources import ActionArgument, ActionSpec, ActionStepSpec, PermissionSpec
    from nerdush.contracts.intent import ActionRequest
    from nerdush.planning.compiler import PlanCompiler
    from tests.planning.fixtures import changed_catalog
    h = harness("action")
    f = h.f
    permission = PermissionSpec(permission_id="monitoring.change", effect="mutate", description="Synthetic mutation")
    tool = f.cap.collect.model_copy(update={"tool_id": "monitoring.mutate", "effect": "mutate",
                                            "permission_ids": (permission.permission_id,)})
    action = ActionSpec(action_id="monitoring.change_host", description="Synthetic mutation metadata",
        input_schema="monitoring.args/v1", output_schema="monitoring.status/v1", nlp_enabled=False,
        steps=(ActionStepSpec(step_id="change", kind="tool", binding_id=tool.tool_id,
            arguments=(ActionArgument(argument="target", source="slot", slot="target"),)),), result_step="change")
    resources = f.resources.model_copy(update={"permissions": (*f.resources.permissions, permission),
        "tools": (*f.resources.tools, tool), "actions": (*f.resources.actions, action)})
    catalog, turn, _, authority = changed_catalog(f, resources=resources)
    h.intent = action_intent(f).model_copy(update={"input_digest": turn.fingerprint(), "actions": (
        ActionRequest(action_id=action.action_id, arguments=JsonObject.from_value(action.input_schema, {"target": "A"})),)})
    f.catalog, f.turn = catalog, turn
    f.authority = authority.model_copy(update={"permission_ids": (*authority.permission_ids, permission.permission_id),
                                              "allow_mutations": True})
    f.policy = f.policy.model_copy(update={"allow_mutations": True})
    f.compiler = PlanCompiler(catalog, f.policy)
    h.request = TurnRequest(input=turn, authority=f.authority)
    h.understanding = Understanding(h.intent)
    return h
