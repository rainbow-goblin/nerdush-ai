from datetime import timedelta
import unittest

from nerdush.contracts.context import KnowledgeBundle
from nerdush.contracts.invariants import (check_approval, check_delivery, check_execution, check_intent,
    check_model_output, check_outcome, check_persisted, check_plan, check_prompt, check_tool_call, check_tool_result)
from nerdush.contracts.models import ProposedToolCall
from nerdush.contracts.outcome import ValidatedOutcome
from nerdush.contracts.policy import KnowledgePolicy, ModelPolicy
from tests.contracts.fixtures import NOW, fixture, issue, payload


class PhaseTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()

    def plan_check(self, plan, intent=None, catalog=None, policy=None):
        f = self.f
        check_plan(f.turn, intent or f.intent, catalog or f.catalog, policy or f.policy, plan)

    def test_linked_contract_chain(self):
        f = self.f
        check_intent(f.turn, f.intent, f.analysis)
        self.plan_check(f.plan)
        check_execution(f.plan, f.execution)
        check_prompt(f.turn, f.memory, f.plan, f.prompt)
        check_model_output(f.prompt, f.plan, f.model_output)
        check_tool_call(f.plan, f.invocation)
        check_tool_result(f.invocation, f.tool_result)
        check_outcome(f.plan, f.execution, f.outcome)
        check_persisted(f.commit, f.persisted)
        check_delivery(f.turn, f.persisted, f.delivery)

    def test_input_binding_prevents_reusing_previous_intent(self):
        changed = self.f.turn.model_copy(update={"user_text": "Different instruction"})
        with self.assertRaises(ValueError):
            check_intent(changed, self.f.intent, self.f.analysis)

    def test_ud_reference_cannot_be_discarded(self):
        intent = self.f.intent.model_copy(update={"source": "adaptive", "analysis_id": None,
                                                 "analysis_digest": None, "matched_rule_ids": ()})
        with self.assertRaises(ValueError):
            check_intent(self.f.turn, intent, self.f.analysis)

    def test_ud_digest_mismatch_rejected(self):
        changed = self.f.analysis.model_copy(update={"parser_revision": "other"})
        with self.assertRaises(ValueError):
            check_intent(self.f.turn, self.f.intent, changed)

    def test_plan_cannot_change_catalog_or_policy_snapshot(self):
        for update in ({"catalog_digest": "0" * 64}, {"policy_digest": "0" * 64}, {"intent_digest": "0" * 64}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                self.plan_check(self.f.plan.model_copy(update=update))

    def test_plan_cannot_weaken_freshness_obligation(self):
        req = self.f.requirements[0].model_copy(update={"max_age_seconds": 9999})
        changed = self.f.plan.model_copy(update={"evidence": (req, self.f.requirements[1])})
        with self.assertRaises(ValueError):
            self.plan_check(changed)

    def test_follow_up_targets_cannot_be_reparsed_as_different_entities(self):
        target = self.f.targets[0].model_copy(update={"canonical_name": "unverified-alias"})
        changed = self.f.plan.model_copy(update={"targets": (target, self.f.targets[1])})
        with self.assertRaises(ValueError):
            self.plan_check(changed)

    def test_unresolved_intent_cannot_execute(self):
        intent = self.f.intent.model_copy(update={"status": "ambiguous", "problems": (issue("ambiguous"),)})
        with self.assertRaises(ValueError):
            self.plan_check(self.f.plan.model_copy(update={"intent_digest": intent.fingerprint()}), intent)

    def test_failed_understanding_needs_reason(self):
        with self.assertRaises(ValueError):
            self.f.intent.model_copy(update={"status": "failed"})

    def test_wrong_engine_rejected(self):
        changed = self.f.plan.model_copy(update={"engine": "action"})
        with self.assertRaises(ValueError):
            self.plan_check(changed)

    def test_unregistered_capability_rejected(self):
        with self.assertRaises(ValueError):
            self.plan_check(self.f.plan.model_copy(update={"capability_ids": ("unknown",)}))

    def test_unregistered_tool_rejected(self):
        with self.assertRaises(ValueError):
            self.plan_check(self.f.plan.model_copy(update={"permitted_tools": ("monitoring.read", "unknown")}))

    def test_unregistered_step_schema_rejected(self):
        step = self.f.plan.steps[0].model_copy(update={"arguments": payload({}, "unknown/v1")})
        with self.assertRaises(ValueError):
            self.plan_check(self.f.plan.model_copy(update={"steps": (step, self.f.plan.steps[1])}))

    def test_cycles_and_forward_step_dependencies_rejected(self):
        step = self.f.plan.steps[0].model_copy(update={"depends_on": ("read:B",)})
        with self.assertRaises(ValueError):
            self.f.plan.model_copy(update={"steps": (step, self.f.plan.steps[1])})

    def test_unknown_step_target_rejected(self):
        step = self.f.plan.steps[0].model_copy(update={"target_ids": ("unknown",)})
        with self.assertRaises(ValueError):
            self.f.plan.model_copy(update={"steps": (step, self.f.plan.steps[1])})

    def test_model_authority_is_not_inferred_from_profile(self):
        model = self.f.plan.model.model_copy(update={"profile_class": "arbitrarily-powerful-profile"})
        plan = self.f.plan.model_copy(update={"model": model})
        call = self.f.invocation.model_copy(update={"origin": "model", "plan_digest": plan.fingerprint()})
        with self.assertRaises(ValueError):
            check_tool_call(plan, call)

    def test_model_tools_cannot_exceed_plan_authority(self):
        with self.assertRaises(ValueError):
            self.f.plan.model_copy(update={"model": ModelPolicy(mode="tools", profile_class="agent", allowed_tools=("unknown",),
                max_calls=2, max_tool_calls=4, max_output_tokens=1000)})

    def test_internal_collection_is_not_limited_to_model_call_budget(self):
        # The plan can collect for every target while the model has zero tool calls.
        self.assertEqual(self.f.plan.model.max_tool_calls, 0)
        for step in self.f.plan.steps:
            call = self.f.invocation.model_copy(update={"arguments": step.arguments})
            check_tool_call(self.f.plan, call)

    def test_mutation_cannot_omit_catalog_declaration(self):
        plan = self.f.plan.model_copy(update={"permitted_tools": ("monitoring.read", "monitoring.change")})
        with self.assertRaises(ValueError):
            self.plan_check(plan)

    def test_mutating_plan_requires_approval_gate(self):
        with self.assertRaises(ValueError):
            self.f.plan.model_copy(update={"permitted_tools": ("monitoring.read", "monitoring.change"),
                                           "mutating_tools": ("monitoring.change",)})

    def test_approval_is_actor_plan_and_time_bound(self):
        f = self.f
        plan = f.plan.model_copy(update={"approval_required": True})
        grant = f.approval.model_copy(update={"plan_digest": plan.fingerprint()})
        check_approval(f.turn, plan, grant, NOW)
        for changed in (grant.model_copy(update={"actor_id": "another"}), f.approval,
                        grant.model_copy(update={"decision": "rejected"})):
            with self.subTest(grant=changed), self.assertRaises(ValueError):
                check_approval(f.turn, plan, changed, NOW)
        for time in (NOW - timedelta(seconds=1), grant.expires_at):
            with self.subTest(time=time), self.assertRaises(ValueError):
                check_approval(f.turn, plan, grant, time)

    def test_execution_cannot_remove_evidence_obligations(self):
        context = self.f.context.model_copy(update={"live": self.f.evidence.model_copy(update={"requirements": (), "observations": ()})})
        changed = self.f.execution.model_copy(update={"context": context})
        with self.assertRaises(ValueError):
            check_execution(self.f.plan, changed)

    def test_execution_cannot_replace_the_intake_memory_snapshot(self):
        memory = self.f.memory.model_copy(update={"dynamic_state": payload({"unexpected": "change"})})
        context = self.f.context.model_copy(update={"memory": memory})
        with self.assertRaises(ValueError):
            check_execution(self.f.plan, self.f.execution.model_copy(update={"context": context}))

    def test_complete_execution_cannot_omit_required_step(self):
        with self.assertRaises(ValueError):
            check_execution(self.f.plan, self.f.execution.model_copy(update={"steps": self.f.execution.steps[:1]}))

    def test_complete_execution_cannot_omit_target_evidence(self):
        context = self.f.context.model_copy(update={"live": self.f.evidence.model_copy(update={"observations": self.f.observations[:1]})})
        with self.assertRaises(ValueError):
            self.f.execution.model_copy(update={"context": context})

    def test_partial_execution_requires_policy(self):
        changed = self.f.execution.model_copy(update={"status": "partial", "problems": (issue(),)})
        with self.assertRaises(ValueError):
            check_execution(self.f.plan, changed)

    def test_optional_vs_required_rag_completion(self):
        knowledge = KnowledgeBundle(scope=self.f.scope, status="completed", requested_sources=("runbooks",))
        context = self.f.context.model_copy(update={"knowledge": knowledge})
        for mode in ("optional", "required"):
            with self.subTest(mode=mode):
                plan = self.f.plan.model_copy(update={"knowledge": KnowledgePolicy(mode=mode, sources=("runbooks",))})
                result = self.f.execution.model_copy(update={"context": context, "plan_digest": plan.fingerprint()})
                if mode == "required":
                    with self.assertRaises(ValueError):
                        check_execution(plan, result)
                else:
                    check_execution(plan, result)

    def test_validation_seal_breaks_when_draft_changes(self):
        with self.assertRaises(ValueError):
            self.f.outcome.model_copy(update={"draft": self.f.draft.model_copy(update={"text": "Unvalidated replacement"})})

    def test_rejected_draft_cannot_be_committed(self):
        verdict = self.f.validation.model_copy(update={"status": "rejected", "problems": (issue(),)})
        with self.assertRaises(ValueError):
            ValidatedOutcome(draft=self.f.draft, validation=verdict)

    def test_validation_repair_budget_is_enforced(self):
        verdict = self.f.validation.model_copy(update={"attempt": 2})
        with self.assertRaises(ValueError):
            check_outcome(self.f.plan, self.f.execution, self.f.outcome.model_copy(update={"validation": verdict}))

    def test_model_cannot_propose_unauthorized_tools(self):
        output = self.f.model_output.model_copy(update={"proposed_tools": (
            ProposedToolCall(call_id="call:2", tool_id="monitoring.change", arguments=payload()),)})
        with self.assertRaises(ValueError):
            check_model_output(self.f.prompt, self.f.plan, output)

    def test_cross_provider_output_rejected(self):
        with self.assertRaises(ValueError):
            check_model_output(self.f.prompt, self.f.plan, self.f.model_output.model_copy(update={"provider_id": "other"}))

    def test_tool_result_binding_rejected(self):
        with self.assertRaises(ValueError):
            check_tool_result(self.f.invocation, self.f.tool_result.model_copy(update={"invocation_id": "another"}))
