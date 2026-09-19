"""Synthetic linked values, not fabricated execution of a real route."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.catalog import CapabilityDescriptor, RuntimeCatalogSnapshot
from nerdush.contracts.context import ContextBundle, KnowledgeBundle
from nerdush.contracts.evidence import EvidenceBundle, EvidenceKey, EvidenceObservation, EvidenceRequirement
from nerdush.contracts.execution import ExecutionResult, StepOutcome, ToolInvocation, ToolResult
from nerdush.contracts.identity import ArtifactRef, Problem, Scope, TargetRef
from nerdush.contracts.input import TurnInput
from nerdush.contracts.intent import FollowUp, IntentResolution
from nerdush.contracts.linguistics import UDAnalysis, UDToken
from nerdush.contracts.memory import CanonicalTurn, MemorySnapshot
from nerdush.contracts.models import ModelOutput, ModelUsage
from nerdush.contracts.outcome import AnswerDraft, ValidatedOutcome, ValidationResult
from nerdush.contracts.persistence import ApprovalGrant, DeliveryPart, DeliveryState, PersistedTurn, TurnCommit
from nerdush.contracts.plan import PlanStep, TurnPlan
from nerdush.contracts.policy import ExecutionLimits, KnowledgePolicy, ModelPolicy, OutputPolicy
from nerdush.contracts.prompting import CacheLineage, DynamicBlock, PromptAssembly

NOW = datetime(2026, 9, 18, 12, tzinfo=timezone.utc)
ENGINES = ("conversation", "action", "evidence_query", "investigation",
           "consultation", "provenance", "clarification")
ACTIONS = ("compare_hosts", "fleet_resources", "host_group_report",
           "host_logs_today", "host_status", "monitoring_summary")


def payload(value=None, schema="example.args/v1"):
    return JsonObject.from_value(schema, {} if value is None else value)


def issue(code="source_failed"):
    return Problem(code=code, message="Synthetic test failure", retryable=True)


def fixture():
    scope = Scope(tenant_id="test-tenant", thread_id="test-thread", session_id="test-session")

    def ref(name, data_type="raw_monitoring"):
        return ArtifactRef(scope=scope, artifact_id=name, data_type=data_type,
                           schema_ref="example.data/v1", content_digest=digest(name))

    policy = payload({"revision": "test-policy"}, "example.policy/v1")
    capability = CapabilityDescriptor(
        capability_id="monitoring", revision="test", engines=ENGINES,
        tool_ids=("monitoring.read", "monitoring.change"), action_ids=ACTIONS,
        data_paths=("monitoring.summary", "monitoring.logs"),
        schema_refs=("example.args/v1",), function_ids=("report.reduce", "report.render"),
        knowledge_sources=("runbooks",), mutating_tools=("monitoring.change",),
    )
    catalog = RuntimeCatalogSnapshot(revision="test", nlp_catalog_digest=digest("grammar"),
                                     capabilities=(capability,))
    prior = CanonicalTurn(turn_id="turn-0", sequence=0, user_text="Hello", assistant_text="Hello!",
                          validated_outcome_digest=digest("previous outcome"))
    memory = MemorySnapshot(scope=scope, segment_id="segment-1", stable_snapshot_id="stable-1",
                            stable_catalog=ref("stable-1", "memory_catalog").model_copy(update={
                                "content_digest": payload({"index": "Frozen archive index"}, "example.data/v1").fingerprint()}), turns=(prior,),
                            dynamic_state=payload({}, "example.memory/v1"))
    turn = TurnInput(turn_id="turn-1", request_key="request-1", scope=scope, actor_id="test-user",
                     channel="test-channel", delivery_target="test-chat", received_at=NOW,
                     user_text="Compare A and B", language="en", language_confidence=1.0,
                     memory_snapshot_digest=memory.fingerprint(), catalog_digest=catalog.fingerprint())
    analysis = UDAnalysis(analysis_id="analysis-1", turn_id=turn.turn_id, input_digest=turn.fingerprint(),
                           analyzed_text_digest=digest(turn.user_text), language="en", parser_revision="test",
                           tokens=(UDToken(sentence=1, index=1, head=0, text="Compare", lemma="compare",
                                           upos="VERB", deprel="root", start=0, end=7),))
    targets = tuple(TargetRef(target_id=f"host:{name}", entity_type="host", identity_source="test-registry",
                              canonical_name=name) for name in ("A", "B"))
    requirements = tuple(EvidenceRequirement(requirement_id=f"summary:{name}",
                                             key=EvidenceKey(target_id=f"host:{name}", data_path="monitoring.summary"),
                                             max_age_seconds=60) for name in ("A", "B"))
    output = OutputPolicy(shape="table", language="en", columns=("host", "status"))
    intent = IntentResolution(turn_id=turn.turn_id, scope=scope, input_digest=turn.fingerprint(),
                              source="ud", status="resolved", kind="query", objective=turn.user_text,
                              confidence=1.0, analysis_id=analysis.analysis_id, analysis_digest=analysis.fingerprint(),
                              matched_rule_ids=("compare:en:1",), targets=targets, obligations=requirements,
                              follow_up=FollowUp(mode="standalone"), output=output)
    plan = TurnPlan(plan_id="plan-1", turn_id=turn.turn_id, scope=scope, input_digest=turn.fingerprint(),
                     memory_snapshot_digest=memory.fingerprint(),
                     intent_digest=intent.fingerprint(), catalog_digest=catalog.fingerprint(), policy_digest=policy.fingerprint(),
                     engine="evidence_query", targets=targets, capability_ids=("monitoring",), evidence=requirements,
                     steps=tuple(PlanStep(step_id=f"read:{name}", operation="tool", binding_id="monitoring.read",
                                          arguments=payload({"host": name}), target_ids=(f"host:{name}",),
                                          requirement_ids=(f"summary:{name}",)) for name in ("A", "B")),
                     permitted_tools=("monitoring.read",), model=ModelPolicy(mode="plain", profile_class="answer",
                         max_calls=2, max_output_tokens=1000), knowledge=KnowledgePolicy(), output=output,
                     limits=ExecutionLimits(deadline_ms=10000, max_concurrency=8, max_repair_attempts=1))
    observations = tuple(EvidenceObservation(requirement_id=r.requirement_id, key=r.key, status="present",
                                              source="test-source", observed_at=NOW - timedelta(seconds=1),
                                              fresh_until=NOW + timedelta(seconds=30), raw=ref(f"raw:{r.key.target_id}"))
                         for r in requirements)
    evidence = EvidenceBundle(turn_id=turn.turn_id, scope=scope, as_of=NOW,
                               requirements=requirements, observations=observations)
    context = ContextBundle(turn_id=turn.turn_id, scope=scope, live=evidence,
                             knowledge=KnowledgeBundle(scope=scope, status="disabled"), memory=memory)
    execution = ExecutionResult(turn_id=turn.turn_id, scope=scope, plan_id=plan.plan_id,
                                 plan_digest=plan.fingerprint(), status="completed", context=context,
                                 steps=tuple(StepOutcome(step_id=s.step_id, status="completed") for s in plan.steps))
    prompt = PromptAssembly(turn_id=turn.turn_id, lineage=CacheLineage(scope=scope, provider_id="fake-provider",
                             model_id="fake-model", system_version="system-1", tool_surface_version="none-1",
                             segment_id=memory.segment_id, stable_snapshot_id=memory.stable_snapshot_id),
                             system_text="Answer from supplied evidence.", stable_catalog_text=payload({"index": "Frozen archive index"}).encoded,
                             history=memory.turns, current_user_text=turn.user_text,
                             dynamic_suffix=(DynamicBlock(kind="live_evidence", text="A and B are available"),),
                             estimated_input_tokens=300, input_budget_tokens=1000,
                             output_budget_tokens=1000, context_window_tokens=4000)
    draft = AnswerDraft(turn_id=turn.turn_id, scope=scope, plan_digest=plan.fingerprint(),
                         execution_digest=execution.fingerprint(), outcome="complete", text="A: available; B: available",
                         language="en", evidence_refs=tuple(o.raw for o in observations))
    validation = ValidationResult(turn_id=turn.turn_id, plan_digest=plan.fingerprint(),
                                    execution_digest=execution.fingerprint(), draft_digest=draft.fingerprint(),
                                    status="accepted", attempt=0)
    outcome = ValidatedOutcome(draft=draft, validation=validation)
    commit = TurnCommit(input=turn, outcome=outcome, expected_memory_digest=memory.fingerprint())
    persisted = PersistedTurn(scope=scope, request_key=turn.request_key, commit_digest=commit.fingerprint(),
                               committed_at=NOW, outbox_job_ids=("send:1", "derive:1"),
                               canonical=CanonicalTurn(turn_id=turn.turn_id, sequence=1, user_text=turn.user_text,
                                   assistant_text=draft.text, validated_outcome_digest=outcome.fingerprint()))
    delivery = DeliveryState(turn_id=turn.turn_id, scope=scope, persisted_turn_digest=persisted.fingerprint(),
                               delivery_key="delivery:1", channel=turn.channel, destination=turn.delivery_target,
                               updated_at=NOW, status="pending", parts=(DeliveryPart(part_id="part:1",
                                   content_digest=digest(draft.text), status="pending", attempts=0),))
    approval = ApprovalGrant(approval_id="approval:1", scope=scope, actor_id=turn.actor_id,
                               plan_digest=plan.fingerprint(), decision="approved", decided_at=NOW,
                               expires_at=NOW + timedelta(minutes=5))
    invocation = ToolInvocation(invocation_id="call:1", turn_id=turn.turn_id, scope=scope,
                                  plan_digest=plan.fingerprint(), tool_id="monitoring.read", origin="internal",
                                  arguments=payload({"host": "A"}))
    tool_result = ToolResult(invocation_id=invocation.invocation_id, turn_id=turn.turn_id, scope=scope,
                              status="ok", raw_refs=(ref("tool-raw"),), projection_refs=(ref("tool-view", "projection"),))
    model_output = ModelOutput(turn_id=turn.turn_id, scope=scope, provider_id="fake-provider", model_id="fake-model",
                                 text="Synthetic answer", usage=ModelUsage(input_tokens=300, output_tokens=30,
                                                                           cached_input_tokens=128))
    return SimpleNamespace(**locals())


def roots(f):
    from nerdush.capabilities.compiler import compile_manifest
    from tests.catalog.fixtures import fixture as catalog_fixture
    catalog = catalog_fixture()
    manifest = compile_manifest((catalog.registration,), catalog.policy)
    from nerdush.contracts.understanding import AdaptiveMeaning
    from nerdush.nlp.catalog import compile_catalog
    from tests.understanding.fixtures import FakeParser, runtime
    understanding_catalog, _ = runtime()
    compiled = compile_catalog(understanding_catalog.manifest, FakeParser())
    meaning = AdaptiveMeaning(status="resolved", kind="conversation", objective="Greeting",
                              confidence=1.0, output=f.output)
    from tests.planning.fixtures import fixture as planning_fixture
    planning = planning_fixture()
    compiled_plan = planning.compiler.compile(planning.turn, planning.intent, planning.f.memory, planning.authority)
    from tests.turn.fixtures import lifecycle_roots
    from tests.engines.fixtures import engine_roots
    from tests.acquisition.fixtures import acquisition_roots
    from tests.composition.fixtures import composition_roots
    from tests.memory.fixtures import memory_roots
    from tests.knowledge.fixtures import knowledge_roots
    from tests.transport.fixtures import transport_roots
    return (f.turn, f.analysis, f.intent, f.catalog, f.plan, f.evidence, f.memory, f.context, f.execution,
            f.prompt, f.draft, f.validation, f.outcome, f.commit, f.persisted, f.delivery, f.approval,
            f.invocation, f.tool_result, f.model_output, manifest, meaning, compiled,
            compiled_plan, planning.authority, planning.policy, *lifecycle_roots(), *engine_roots(), *acquisition_roots(),
            *composition_roots(), *memory_roots(f), *knowledge_roots(), *transport_roots())
