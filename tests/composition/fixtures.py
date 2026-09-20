"""Real graph/engines/acquisition/storage/composition with a controlled model ABI."""
from tests.redis_support import redis_backend

from pathlib import Path

from nerdush.app.composition import prepare_answers
from nerdush.app.configuration import read_configuration
from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.composition import (AnswerDocument, AnswerMaterial, CompositionReceipt, ModelCandidate,
    ModelProfile, ModelRun, ModelTask, OutcomeValidationRequest, OutcomeValidationResponse,
    SemanticReview, TextOutputBinding)
from nerdush.contracts.engines import ArtifactWrite
from nerdush.contracts.evidence import EvidenceBundle
from nerdush.contracts.identity import Problem
from nerdush.contracts.lifecycle import CompositionRequest, ModelCallCounts
from nerdush.contracts.models import ModelOutput, ModelUsage
from nerdush.contracts.policy import OutputPolicy
from nerdush.turn.composition import payload
from tests.acquisition.fixtures import fixture as acquisition_fixture
from tests.engines.fixtures import replan
from tests.turn.fixtures import lifecycle_roots


ROOT = Path(__file__).resolve().parents[2]


class Provider:
    def __init__(self):
        self.calls, self.counts, self.hook = [], [], None
        self.counter = None

    def count_input(self, prompt, schema):
        self.counts.append(prompt)
        return self.counter(prompt) if self.counter else len(prompt.canonical_json().encode()) + len(schema.canonical_json().encode())

    async def complete(self, prompt, schema, operation_key):
        self.calls.append((prompt, schema, operation_key))
        request = JsonObject(schema_ref="fixture/v1", encoded=prompt.dynamic_suffix[-1].text).unpack()
        if request["purpose"] == "review":
            value = SemanticReview(draft_digest=request["draft_digest"], accepted=True)
        else:
            plan = JsonObject(schema_ref="fixture/v1", encoded=prompt.dynamic_suffix[-2].text).unpack()
            live = EvidenceBundle.model_validate_json(JsonObject.from_value("fixture/v1", plan["evidence"]).encoded)
            value = AnswerDocument(outcome="complete", language=plan["output"]["language"], prose="The requested hosts are up.",
                covered_ids=tuple(r.requirement_id for r in live.requirements if live.satisfied(r)),
                gap_ids=tuple(r.requirement_id for r in live.requirements if not live.satisfied(r)),
                citations=tuple(dict.fromkeys(o.raw.artifact_id for o in live.observations if o.raw)))
        if self.hook:
            result = self.hook(value, prompt)
            value = await result if hasattr(result, "__await__") else result
        if isinstance(value, ModelOutput):
            return value
        return ModelOutput(turn_id=prompt.turn_id, scope=prompt.lineage.scope,
            provider_id=prompt.lineage.provider_id, model_id=prompt.lineage.model_id,
            structured=payload(value), usage=ModelUsage(input_tokens=100, output_tokens=50, cached_input_tokens=40))


def policy():
    return read_configuration(ROOT / "sources/config.yml").composition


def wire(h, directory):
    h.answers = prepare_answers(h.catalog, artifacts=h.services.artifacts, storage=redis_backend(Path(directory)),
        providers={"fixture": h.provider, **getattr(h, "extra_providers", {})},
        policy=h.answer_policy, clock=lambda: h.now[0])
    return h


async def fixture(directory, engine="evidence_query", level=None):
    h = acquisition_fixture(directory, engine, level)
    stable = JsonObject.from_value("example.data/v1", {"index": "Frozen archive index"})
    ref = await h.services.artifacts.retain(ArtifactWrite(scope=h.plan.scope, operation_key="fixture:stable",
                                                         data_type="memory_catalog", payload=stable))
    memory = h.request.memory.model_copy(update={"stable_catalog": ref})
    h.turn = h.turn.model_copy(update={"memory_snapshot_digest": memory.fingerprint()})
    h.intent = h.intent.model_copy(update={"input_digest": h.turn.fingerprint(), "output": OutputPolicy(language="en")})
    replan(h, memory=memory)
    h.f.f.memory = memory
    h.f.turn, h.f.intent = h.turn, h.intent
    h.provider = Provider()
    candidate = ModelCandidate(candidate_id="primary", provider_id="fixture", model_id="controlled",
        context_tokens=400000, input_tokens=380000, output_tokens=20000, timeout_ms=1000)
    profiles = () if h.plan.model.mode == "forbidden" else (ModelProfile(profile_class=h.plan.model.profile_class,
        consultation_level=level, candidates=(candidate,)),)
    h.answer_policy = policy().model_copy(update={"profiles": profiles,
        "text_outputs": (TextOutputBinding(schema_ref="monitoring.report/v1", language="en", text_pointer="/text"),)})
    return wire(h, directory)


async def composed(h, *, attempt=0, previous=None, feedback=None):
    execution = (await h.runtime.execute_round(h.request)).result
    request = CompositionRequest(input=h.turn, plan=h.plan, execution=execution, attempt=attempt,
        operation_key="fixture:compose:" + str(attempt), model_remaining=h.request.model_remaining,
        previous_draft=previous, feedback=feedback)
    response = await h.answers.composer.compose(request)
    validation = validation_request(request, response.draft, calls=request.model_remaining.calls - response.used.calls)
    return request, response, validation


def validation_request(request, draft, *, calls):
    return OutcomeValidationRequest(input=request.input, plan=request.plan, execution=request.execution, draft=draft,
        attempt=request.attempt, model_remaining=ModelCallCounts(calls=calls), operation_key="fixture:validate:" + str(request.attempt))


def composition_roots():
    roots = lifecycle_roots()
    request = next(r for r in roots if isinstance(r, CompositionRequest))
    material = AnswerMaterial(scope=request.plan.scope, execution_digest=request.execution.fingerprint())
    document = AnswerDocument(outcome="complete", language="en", prose="Synthetic answer")
    from nerdush.contracts.identity import ArtifactRef
    ref = ArtifactRef(scope=request.plan.scope, artifact_id="material", data_type="answer_material",
        schema_ref=material.schema_id, content_digest=payload(material).fingerprint())
    draft = next(r.draft for r in roots if hasattr(r, "draft") and r.draft is not None)
    receipt = CompositionReceipt(request=request, policy_digest=policy().fingerprint(), material=ref,
        document=document, kind="model", draft_body_digest=draft.fingerprint())
    task = ModelTask(scope=request.plan.scope, turn_id=request.plan.turn_id, plan_digest=request.plan.fingerprint(),
        operation_key="model:fixture", profile_class="fixture", consultation_level=None, purpose="compose",
        input_digest=digest("fixture"), remaining_calls=2)
    run = ModelRun(task_digest=task.fingerprint(), problem=Problem(code="fixture", message="Synthetic failure"))
    review = SemanticReview(draft_digest=draft.fingerprint(), accepted=True)
    validation = validation_request(request, draft, calls=1)
    from nerdush.contracts.outcome import ValidationResult
    verdict = ValidationResult(turn_id=request.plan.turn_id, plan_digest=request.plan.fingerprint(),
        execution_digest=request.execution.fingerprint(), draft_digest=draft.fingerprint(), status="accepted", attempt=0)
    response = OutcomeValidationResponse(request_digest=validation.fingerprint(), verdict=verdict)
    return policy(), material, document, receipt, task, run, review, validation, response
