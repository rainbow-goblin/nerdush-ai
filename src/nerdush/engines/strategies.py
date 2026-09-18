"""Seven execution strategies. None is a second router or answer composer."""

from nerdush.contracts.engine_checks import EngineViolation
from nerdush.contracts.identity import Problem


class ClarificationEngine:
    async def execute(self, runtime, request):
        if request.plan.decision == "ready":
            raise EngineViolation("clarification_requires_nonready_plan")
        status = "failed" if request.plan.decision == "denied" else "clarification"
        return runtime.empty(request, status, request.plan.problems), ()


class ProvenanceEngine:
    async def execute(self, runtime, request):
        if request.plan.retrievals:
            result = await runtime.collect(request)
        else:
            result = runtime.empty(request)
        memory = request.memory
        if not memory.turns and not memory.retrieved_segments and not result.context.knowledge.items:
            result = result.model_copy(update={"status": "failed", "problems": (
                Problem(code="provenance_unavailable", message="No scoped historical provenance is available."),)})
        return result, ()


class ConversationEngine:
    async def execute(self, runtime, request):
        # Optional planned knowledge is allowed; infrastructure/model tool calls are not.
        return await runtime.collect(request), ()


class ActionEngine:
    async def execute(self, runtime, request):
        if request.plan.model.mode != "forbidden":
            raise EngineViolation("deterministic_action_has_model_authority")
        return await runtime.collect(request), ()


class EvidenceQueryEngine:
    async def execute(self, runtime, request):
        if not request.plan.evidence:
            raise EngineViolation("evidence_query_requires_obligations")
        # Entity and collection scope follow the same path, with no row/target cap.
        return await runtime.collect(request), ()


class InvestigationEngine:
    async def execute(self, runtime, request):
        result = await runtime.collect(request)
        # Only already planned, idempotent read acquisitions can be proposed again.
        # The lifecycle owns the round bound; the original deadline is unchanged.
        return result, runtime.refresh_steps(request, result)


class ConsultationEngine:
    async def execute(self, runtime, request):
        if (request.plan.requested_consultation not in {"E2", "E3", "E4"} or
                request.plan.requested_consultation != request.plan.model.consultation_level):
            raise EngineViolation("consultation_level_changed")
        # Preserve the exact level/profile and common target evidence contract.
        # Final model synthesis belongs to compose_answer, not this acquisition phase.
        return await runtime.collect(request), ()
