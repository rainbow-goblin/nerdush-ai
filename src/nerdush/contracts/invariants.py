"""Pure cross-phase consistency checks, not planning, execution or text validation."""

from __future__ import annotations

from datetime import datetime

from .base import JsonObject, digest
from .catalog import RuntimeCatalogSnapshot
from .execution import ExecutionResult, ToolInvocation, ToolResult
from .input import TurnInput
from .intent import IntentResolution
from .linguistics import UDAnalysis
from .memory import MemorySnapshot
from .models import ModelOutput
from .outcome import ValidatedOutcome
from .persistence import ApprovalGrant, DeliveryState, PersistedTurn, TurnCommit
from .plan import TurnPlan
from .planning import CompiledTurnPlan, PlanningPolicy, retains_requirement
from .prompting import PromptAssembly


def check_intent(turn: TurnInput, intent: IntentResolution, analysis: UDAnalysis | None = None) -> None:
    if (intent.turn_id, intent.scope, intent.input_digest) != (turn.turn_id, turn.scope, turn.fingerprint()):
        raise ValueError("intent input binding mismatch")
    if intent.analysis_id is not None:
        if analysis is None or (intent.analysis_id, intent.analysis_digest) != (
            analysis.analysis_id, analysis.fingerprint()
        ):
            raise ValueError("intent does not reference the supplied UD analysis")
        if (analysis.turn_id, analysis.input_digest) != (turn.turn_id, turn.fingerprint()):
            raise ValueError("UD analysis belongs to another input")
    elif analysis is not None:
        raise ValueError("supplied UD analysis must not be silently discarded")


def check_plan(turn: TurnInput, intent: IntentResolution,
               catalog: RuntimeCatalogSnapshot, policy_snapshot: JsonObject | PlanningPolicy,
               plan: TurnPlan) -> None:
    if (plan.turn_id, plan.scope, plan.input_digest, plan.intent_digest) != (
        turn.turn_id, turn.scope, turn.fingerprint(), intent.fingerprint()
    ):
        raise ValueError("plan input/intent binding mismatch")
    if (intent.turn_id, intent.scope, intent.input_digest) != (
        turn.turn_id, turn.scope, turn.fingerprint()
    ):
        raise ValueError("intent belongs to another input")
    if plan.catalog_digest != catalog.fingerprint() or turn.catalog_digest != plan.catalog_digest:
        raise ValueError("plan must use the intake catalog snapshot")
    if plan.memory_snapshot_digest != turn.memory_snapshot_digest:
        raise ValueError("plan must use the intake memory snapshot")
    if plan.policy_digest != policy_snapshot.fingerprint():
        raise ValueError("plan policy snapshot mismatch")
    if plan.targets != intent.targets:
        raise ValueError("planner cannot silently replace canonical intent scope")
    if plan.output != intent.output:
        raise ValueError("planner cannot silently replace requested output shape")
    if intent.status != "resolved" and plan.engine != "clarification":
        raise ValueError("unresolved intent cannot grant execution authority")
    compatible = {
        "conversation": {"conversation"}, "action": {"action"},
        "query": {"evidence_query", "investigation", "consultation"},
        "investigation": {"investigation", "consultation"},
        "consultation": {"consultation"}, "provenance": {"provenance"},
        "clarification": {"clarification"}, "unknown": set(),
    }
    if plan.engine != "clarification" and plan.engine not in compatible[intent.kind]:
        raise ValueError("engine changes resolved intent semantics")
    # Clarification pauses obligations; it does not execute or cancel them.
    if plan.engine != "clarification":
        actual = {r.requirement_id: r for r in plan.evidence}
        if isinstance(plan, CompiledTurnPlan):
            retained = all(r.requirement_id in actual and retains_requirement(actual[r.requirement_id], r)
                           for r in intent.obligations)
        else:
            retained = all(actual.get(r.requirement_id) == r for r in intent.obligations)
        if not retained:
            raise ValueError("UD/user evidence obligation was removed or weakened")
        if plan.model.consultation_level != intent.requested_consultation:
            raise ValueError("explicit consultation level must be preserved")
        requested_actions = tuple((a.action_id, a.arguments) for a in intent.actions)
        planned_actions = tuple((s.binding_id, s.arguments) for s in plan.steps if s.operation == "action")
        if requested_actions != planned_actions:
            raise ValueError("requested action sequence/slots changed in planning")
    declared = {c.capability_id: c for c in catalog.capabilities}
    if not set(plan.capability_ids) <= declared.keys():
        raise ValueError("unknown capability")
    selected = [declared[c] for c in plan.capability_ids]
    if any(plan.engine not in c.engines for c in selected):
        raise ValueError("capability does not support the selected engine")
    def names(field):
        return {item for capability in selected for item in getattr(capability, field)}
    if not set(plan.permitted_tools) <= names("tool_ids"):
        raise ValueError("unknown or out-of-capability tool")
    if {r.key.data_path for r in plan.evidence} - names("data_paths"):
        raise ValueError("unknown or out-of-capability data path")
    if not set(plan.knowledge.sources) <= names("knowledge_sources"):
        raise ValueError("unknown knowledge source")
    actual_mutations = set(plan.permitted_tools) & names("mutating_tools")
    if set(plan.mutating_tools) != actual_mutations:
        raise ValueError("plan mutation declarations disagree with catalog")
    for step in plan.steps:
        allowed = {
            "tool": names("tool_ids"), "action": names("action_ids"),
            "retrieve": names("knowledge_sources"), "reduce": names("function_ids"),
            "render": names("function_ids"), "consult": {plan.model.profile_class},
        }[step.operation]
        if step.binding_id not in allowed:
            raise ValueError("unknown plan step binding")
        if step.arguments.schema_ref not in names("schema_refs"):
            raise ValueError("unknown step input schema")


def check_execution(plan: TurnPlan, result: ExecutionResult) -> None:
    if (result.turn_id, result.scope, result.plan_id, result.plan_digest) != (
        plan.turn_id, plan.scope, plan.plan_id, plan.fingerprint()
    ):
        raise ValueError("execution is not bound to this plan")
    if result.context.live.requirements != plan.evidence:
        raise ValueError("execution changed its evidence obligations")
    if result.context.memory.fingerprint() != plan.memory_snapshot_digest:
        raise ValueError("execution changed the intake memory snapshot")
    known = {step.step_id: step for step in plan.steps}
    actual = {step.step_id: step for step in result.steps}
    if actual.keys() - known.keys():
        raise ValueError("execution returned an unplanned step")
    knowledge = result.context.knowledge
    if knowledge.requested_sources != plan.knowledge.sources:
        raise ValueError("knowledge acquisition differs from plan")
    if plan.knowledge.mode == "disabled" and knowledge.status != "disabled":
        raise ValueError("unplanned knowledge retrieval")
    if result.status == "completed":
        if any(step.step_id not in actual or actual[step.step_id].status != "completed"
               for step in plan.steps if step.mandatory):
            raise ValueError("completed execution omitted or failed a required step")
        if plan.knowledge.mode == "required":
            if (knowledge.status != "completed" or not all(
                    any(item.source == source and item.authority != "unverified" for item in knowledge.items)
                    for source in plan.knowledge.sources)):
                raise ValueError("required knowledge is missing or not authoritative")
    if result.status == "partial" and not plan.allow_partial:
        raise ValueError("partial results are not permitted by this plan")


def check_outcome(plan: TurnPlan, result: ExecutionResult, outcome: ValidatedOutcome) -> None:
    check_execution(plan, result)
    draft = outcome.draft
    if (draft.turn_id, draft.scope, draft.plan_digest, draft.execution_digest) != (
        plan.turn_id, plan.scope, plan.fingerprint(), result.fingerprint()
    ):
        raise ValueError("accepted answer is bound to different input/results")
    if draft.language != plan.output.language:
        raise ValueError("output language differs from the plan")
    if outcome.validation.attempt > plan.limits.max_repair_attempts:
        raise ValueError("validation exceeded repair budget")
    if draft.outcome == "complete" and result.status != "completed":
        raise ValueError("incomplete execution cannot be reported as complete")
    if draft.outcome == "partial" and (not plan.allow_partial or result.status not in {"partial", "completed"}):
        raise ValueError("invalid partial answer")
    if draft.outcome == "clarification" and result.status != "clarification":
        raise ValueError("clarification requires an explicit execution outcome")


def check_prompt(turn: TurnInput, memory: MemorySnapshot,
                 plan: TurnPlan, prompt: PromptAssembly) -> None:
    if (plan.turn_id, plan.scope, plan.input_digest) != (
        turn.turn_id, turn.scope, turn.fingerprint()
    ):
        raise ValueError("prompt plan belongs to another input")
    if plan.model.mode == "forbidden":
        raise ValueError("plan forbids model calls")
    if (prompt.turn_id, prompt.lineage.scope) != (turn.turn_id, turn.scope):
        raise ValueError("prompt belongs to another turn")
    if memory.scope != turn.scope or memory.fingerprint() != turn.memory_snapshot_digest:
        raise ValueError("prompt must use the intake memory snapshot")
    if plan.memory_snapshot_digest != turn.memory_snapshot_digest:
        raise ValueError("prompt plan memory binding mismatch")
    if (prompt.lineage.segment_id, prompt.lineage.stable_snapshot_id) != (
        memory.segment_id, memory.stable_snapshot_id
    ):
        raise ValueError("prompt cache lineage changed inside active segment")
    if prompt.history != memory.turns or prompt.current_user_text != turn.user_text:
        raise ValueError("prompt D/E does not match canonical history/current input")
    if memory.stable_catalog is None:
        if prompt.stable_catalog_text:
            raise ValueError("prompt invented a stable catalog outside its snapshot")
    elif JsonObject(schema_ref=memory.stable_catalog.schema_ref,
                    encoded=prompt.stable_catalog_text).fingerprint() != memory.stable_catalog.content_digest:
        raise ValueError("prompt C differs from frozen stable catalog content")
    if tuple(tool.name for tool in prompt.tools) != plan.model.allowed_tools:
        raise ValueError("prompt tool surface does not match plan policy/order")
    if prompt.output_budget_tokens > plan.model.max_output_tokens:
        raise ValueError("prompt output budget exceeds plan policy")


def check_model_output(prompt: PromptAssembly, plan: TurnPlan, output: ModelOutput) -> None:
    if plan.model.mode == "forbidden":
        raise ValueError("plan forbids model calls")
    if (output.turn_id, output.scope, output.provider_id, output.model_id) != (
        prompt.turn_id, prompt.lineage.scope, prompt.lineage.provider_id, prompt.lineage.model_id
    ) or (plan.turn_id, plan.scope) != (prompt.turn_id, prompt.lineage.scope):
        raise ValueError("model output belongs to another turn or candidate")
    if any(call.tool_id not in plan.model.allowed_tools for call in output.proposed_tools):
        raise ValueError("model proposed an unauthorized tool")
    if len(output.proposed_tools) > plan.model.max_tool_calls:
        raise ValueError("model response exceeds tool proposal budget")
    # Cross-response call accounting and actual execution belong to models/tools.


def check_tool_call(plan: TurnPlan, invocation: ToolInvocation) -> None:
    if (invocation.turn_id, invocation.scope, invocation.plan_digest) != (
        plan.turn_id, plan.scope, plan.fingerprint()
    ):
        raise ValueError("tool call plan binding mismatch")
    allowed = plan.model.allowed_tools if invocation.origin == "model" else plan.permitted_tools
    if invocation.tool_id not in allowed:
        raise ValueError("tool call not authorized for its origin")
    if invocation.tool_id in plan.mutating_tools and invocation.approval_id is None:
        raise ValueError("mutation needs an approval reference (and runtime single-use claim)")


def check_tool_result(invocation: ToolInvocation, result: ToolResult) -> None:
    if (result.invocation_id, result.turn_id, result.scope) != (
        invocation.invocation_id, invocation.turn_id, invocation.scope
    ):
        raise ValueError("tool result does not match the invocation")


def check_approval(turn: TurnInput, plan: TurnPlan, grant: ApprovalGrant, now: datetime) -> None:
    if (plan.turn_id, plan.scope, plan.input_digest) != (
        turn.turn_id, turn.scope, turn.fingerprint()
    ):
        raise ValueError("approval plan belongs to another input")
    if now.tzinfo is None:
        raise ValueError("approval check time must be timezone aware")
    if not plan.approval_required or grant.decision != "approved":
        raise ValueError("plan is not approved for execution")
    if (grant.scope, grant.actor_id, grant.plan_digest) != (
        turn.scope, turn.actor_id, plan.fingerprint()
    ):
        raise ValueError("approval is not bound to this actor/scope/plan")
    if not grant.decided_at <= now < grant.expires_at:
        raise ValueError("approval is not currently valid")


def check_persisted(commit: TurnCommit, persisted: PersistedTurn) -> None:
    draft = commit.outcome.draft
    if (persisted.scope, persisted.request_key, persisted.commit_digest) != (
        commit.input.scope, commit.input.request_key, commit.fingerprint()
    ):
        raise ValueError("persistence receipt belongs to another commit")
    if (persisted.canonical.turn_id, persisted.canonical.user_text,
        persisted.canonical.assistant_text, persisted.canonical.validated_outcome_digest,
        persisted.canonical.attachment_refs) != (
        commit.input.turn_id, commit.input.user_text, draft.text,
        commit.outcome.fingerprint(), draft.attachments
    ):
        raise ValueError("persisted turn is not the exact validated canonical pair")


def check_delivery(turn: TurnInput, persisted: PersistedTurn, delivery: DeliveryState) -> None:
    if (delivery.turn_id, delivery.scope, delivery.persisted_turn_digest,
        delivery.channel, delivery.destination) != (
        persisted.canonical.turn_id, persisted.scope, persisted.fingerprint(),
        turn.channel, turn.delivery_target
    ) or persisted.request_key != turn.request_key or persisted.scope != turn.scope \
            or persisted.canonical.turn_id != turn.turn_id:
        raise ValueError("delivery is not bound to the committed turn and destination")
