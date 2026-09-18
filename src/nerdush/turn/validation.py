"""Common exact-binding, evidence, output-shape and semantic outcome validation."""

from nerdush.contracts.base import JsonObject
from nerdush.contracts.composition import (AnswerDocument, AnswerMaterial, CompositionReceipt,
    OutcomeValidationRequest, OutcomeValidationResponse, SemanticReview)
from nerdush.contracts.engines import ArtifactWrite
from nerdush.contracts.identity import Problem
from nerdush.contracts.invariants import check_execution
from nerdush.contracts.lifecycle import ModelCallCounts
from nerdush.contracts.outcome import ValidationResult
from nerdush.evidence.material import evidence_roots

from .answer_rendering import deterministic_document, render_document
from .composition import check_request, response_schema


class OutcomeValidator:
    def __init__(self, composer, *, clock):
        self.composer, self.clock = composer, clock

    async def validate(self, request):
        request = OutcomeValidationRequest.model_validate(request)
        plan, execution, draft = request.plan, request.execution, request.draft
        composer = self.composer
        used, run, problems, repair = ModelCallCounts(), None, (), False
        try:
            check_execution(plan, execution)
            if (draft.turn_id, draft.scope, draft.plan_digest, draft.execution_digest, draft.language) != (
                    plan.turn_id, plan.scope, plan.fingerprint(), execution.fingerprint(), plan.output.language):
                raise ValueError("answer_binding_mismatch")
            if len(draft.attachments) != 1 or draft.attachments[0].schema_ref != "nerdush.composition-receipt/v1":
                raise ValueError("answer_receipt_missing")
            stored = await composer.artifacts.read(plan.scope, draft.attachments[0])
            receipt = CompositionReceipt.model_validate_json(stored.encoded)
            original = receipt.request
            check_request(original)
            if (original.input != request.input or original.plan != plan or original.execution != execution
                    or original.attempt != request.attempt or receipt.policy_digest != composer.policy.fingerprint()
                    or receipt.draft_body_digest != draft.model_copy(update={"attachments": ()}).fingerprint()):
                raise ValueError("answer_receipt_binding_mismatch")
            material = AnswerMaterial.model_validate_json((await composer.artifacts.read(plan.scope, receipt.material)).encoded)
            current = await composer.loader.load(plan, execution)
            if material != current:
                raise ValueError("answer_material_changed")
            roots = {r.artifact_id: r for r, kind in evidence_roots(execution) if kind != "style"}
            expected_refs = tuple(roots[i] for i in receipt.document.citations if i in roots)
            if draft.evidence_refs != expected_refs:
                raise ValueError("answer_citation_binding_mismatch")
            if (receipt.document.language, receipt.document.outcome) != (draft.language, draft.outcome):
                raise ValueError("answer_document_binding_mismatch")
            if draft.outcome not in {"failure", "clarification"}:
                # PlanCompiler explicitly pins freshness to execution completion.
                # Composition latency must not silently change that policy.
                live = execution.context.live
                if live.as_of > self.clock():
                    raise ValueError("answer_evidence_from_future")
                if any(not live.satisfied(r) for r in plan.evidence if r.requirement_id in receipt.document.covered_ids):
                    raise ValueError("answer_evidence_stale_at_execution")
            # Shape/source errors in model documents are repairable. Integrity,
            # authority and freshness errors above are terminal.
            repair = receipt.kind == "model"
            text = render_document(receipt.document, original, material, composer.policy, composer.catalog)
            if text != draft.text:
                raise ValueError("answer_render_mismatch")
            if receipt.kind != "model":
                deterministic = deterministic_document(original, material, composer.policy, composer.catalog)
                expected = deterministic if deterministic is not None else ("failure", composer.failure(original))
                if receipt.kind != expected[0] or receipt.document != expected[1]:
                    raise ValueError("answer_deterministic_output_changed")
                if receipt.kind == "failure" and deterministic is None:
                    if (original.plan.model.mode != "forbidden" and original.model_remaining.calls >= 2
                            and receipt.model_run is None):
                        raise ValueError("answer_failure_without_model_attempt")
            else:
                if receipt.model_run is None or receipt.model_run.output is None:
                    raise ValueError("answer_model_receipt_missing")
                recorded = AnswerDocument.model_validate_json(receipt.model_run.output.structured.encoded)
                task = composer.task(original, material, "compose", original.model_remaining.calls - 1)
                if recorded != receipt.document or receipt.model_run.task_digest != task.fingerprint():
                    raise ValueError("answer_model_document_changed")
                if request.model_remaining.calls == 0:
                    repair = False
                    raise ValueError("answer_review_budget_exhausted")
                stable = await composer.loader.stable_catalog(execution.context.memory)
                task = composer.task(original, material, "review", request.model_remaining.calls,
                    draft=draft, operation_key=request.operation_key + ":model")
                run = await composer.models.run(task, plan, response_schema(SemanticReview),
                    composer.prompt_factory(original, material, stable, "review", SemanticReview, draft))
                used = run.used
                if run.output is None:
                    repair = False
                    raise ValueError("answer_semantic_review_unavailable")
                review = SemanticReview.model_validate_json(run.output.structured.encoded)
                if review.draft_digest != draft.fingerprint():
                    repair = False
                    raise ValueError("answer_semantic_review_binding_mismatch")
                problems = review.problems
        except (ValueError, KeyError) as exc:
            # Never copy arbitrary source/provider exception text into history.
            code = str(exc).strip("'")
            if not code.startswith("answer_") or any(c.isspace() for c in code):
                code = "answer_validation_failed"
            problems = (Problem(code=code, message="The draft did not pass common answer validation.", retryable=repair),)
        status = "accepted" if not problems else "repair_required" if repair else "rejected"
        verdict = ValidationResult(turn_id=plan.turn_id, plan_digest=plan.fingerprint(),
            execution_digest=execution.fingerprint(), draft_digest=draft.fingerprint(),
            status=status, attempt=request.attempt, problems=problems)
        audit = await composer.artifacts.retain(ArtifactWrite(scope=plan.scope,
            operation_key=request.operation_key + ":audit", data_type="answer_validation",
            payload=JsonObject.from_value("nerdush.answer-validation-audit/v1", {
                "request_digest": request.fingerprint(), "verdict": verdict.model_dump(mode="json"),
                "model_run": None if run is None else run.model_dump(mode="json"),
                "used": used.model_dump(mode="json")})))
        return OutcomeValidationResponse(request_digest=request.fingerprint(), verdict=verdict, used=used, audit=audit)
