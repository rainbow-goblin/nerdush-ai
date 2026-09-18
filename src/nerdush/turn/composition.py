"""One common composer. Engines acquire/execute; this owner produces a draft."""

from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.composition import AnswerDocument, CompositionReceipt, ModelTask
from nerdush.contracts.engines import ArtifactWrite
from nerdush.contracts.lifecycle import CompositionRequest, CompositionResult, ModelCallCounts
from nerdush.contracts.outcome import AnswerDraft
from nerdush.evidence.material import evidence_roots, model_material

from .answer_rendering import coverage, deterministic_document, locale_for, render_document


def payload(value):
    return JsonObject.from_value(value.schema_id, value.model_dump(mode="json"))


def response_schema(kind):
    return JsonObject.from_value(kind.model_fields["schema_id"].default, kind.model_json_schema())


def check_request(request):
    plan, turn = request.plan, request.input
    if ((turn.scope, turn.turn_id, turn.fingerprint()) != (plan.scope, plan.turn_id, plan.input_digest)
            or request.attempt > plan.limits.max_repair_attempts
            or request.model_remaining.calls > plan.model.max_calls
            or request.model_remaining.tool_calls > plan.model.max_tool_calls):
        raise ValueError("answer_composition_authority_mismatch")
    if request.attempt:
        previous, feedback = request.previous_draft, request.feedback
        if ((previous.scope, previous.turn_id, previous.plan_digest, previous.execution_digest) !=
                (plan.scope, plan.turn_id, plan.fingerprint(), request.execution.fingerprint())
                or (feedback.turn_id, feedback.plan_digest, feedback.execution_digest, feedback.draft_digest,
                    feedback.attempt) != (plan.turn_id, plan.fingerprint(), request.execution.fingerprint(),
                                          previous.fingerprint(), request.attempt - 1)):
            raise ValueError("answer_repair_feedback_binding_mismatch")


class AnswerComposer:
    def __init__(self, *, policy, catalog, artifacts, loader, assembler, models):
        self.policy, self.catalog, self.artifacts = policy, catalog, artifacts
        self.loader, self.assembler, self.models = loader, assembler, models

    async def retain(self, request, suffix, value, kind):
        return await self.artifacts.retain(ArtifactWrite(scope=request.plan.scope,
            operation_key=request.operation_key + ":" + suffix, data_type=kind, payload=payload(value)))

    def prompt_factory(self, request, material, stable_catalog, purpose, kind, draft=None):
        return lambda candidate, counter: self.assembler.assemble(request, candidate,
            stable_catalog=stable_catalog, material=model_material(material), purpose=purpose,
            response_schema=response_schema(kind), count_input=counter, draft=draft)

    def task(self, request, material, purpose, calls, *, draft=None, operation_key=None):
        return ModelTask(scope=request.plan.scope, turn_id=request.plan.turn_id,
            plan_digest=request.plan.fingerprint(), operation_key=operation_key or request.operation_key + ":model",
            profile_class=request.plan.model.profile_class, consultation_level=request.plan.model.consultation_level,
            purpose=purpose, input_digest=digest([request.fingerprint(), material.fingerprint(),
                None if draft is None else draft.fingerprint()]), remaining_calls=calls)

    def failure(self, request):
        covered, gaps = coverage(request.execution)
        return AnswerDocument(outcome="failure", language=request.plan.output.language,
            prose=locale_for(self.policy, request.plan.output.language).failure,
            covered_ids=covered, gap_ids=gaps)

    async def compose(self, request):
        request = CompositionRequest.model_validate(request)
        check_request(request)
        material = await self.loader.load(request.plan, request.execution)
        material_ref = await self.retain(request, "material", material, "answer_material")
        deterministic = deterministic_document(request, material, self.policy, self.catalog)
        run, used = None, ModelCallCounts()
        if deterministic is not None:
            kind, document = deterministic
        elif request.plan.model.mode == "forbidden" or request.model_remaining.calls < 2:
            kind, document = "failure", self.failure(request)
        else:
            stable = await self.loader.stable_catalog(request.execution.context.memory)
            # Reserve one call for independent review of free model prose.
            task = self.task(request, material, "compose", request.model_remaining.calls - 1)
            run = await self.models.run(task, request.plan, response_schema(AnswerDocument),
                self.prompt_factory(request, material, stable, "compose", AnswerDocument))
            used = run.used
            kind, document = "failure", self.failure(request)
            if run.output is not None:
                try:
                    document = AnswerDocument.model_validate_json(run.output.structured.encoded)
                    kind = "model"
                except ValueError:
                    pass  # Invalid structured output becomes a deterministic honest failure.
        try:
            text = render_document(document, request, material, self.policy, self.catalog)
        except ValueError:
            if kind != "model":
                raise
            # Preserve the invalid document for the common validator/repair loop.
            # It is never committed or delivered on this path without validation.
            text = document.prose.strip() or locale_for(self.policy, request.plan.output.language).failure
        roots = {r.artifact_id: r for r, k in evidence_roots(request.execution) if k != "style"}
        draft = AnswerDraft(turn_id=request.plan.turn_id, scope=request.plan.scope,
            plan_digest=request.plan.fingerprint(), execution_digest=request.execution.fingerprint(),
            outcome=document.outcome, text=text, language=document.language,
            evidence_refs=tuple(roots[i] for i in document.citations if i in roots))
        receipt = CompositionReceipt(request=request, policy_digest=self.policy.fingerprint(),
            material=material_ref, document=document, kind=kind, draft_body_digest=draft.fingerprint(), model_run=run)
        receipt_ref = await self.retain(request, "receipt", receipt, "answer_receipt")
        return CompositionResult(request_digest=request.fingerprint(), used=used,
                                 draft=draft.model_copy(update={"attachments": (receipt_ref,)}))
