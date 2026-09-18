"""Meaning-to-plan regression matrix. Every handler is a failing spy."""

from datetime import timedelta
import unittest
from unittest.mock import patch

from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.catalog_resources import PermissionSpec
from nerdush.contracts.codec import decode, encode
from nerdush.contracts.evidence import EvidenceKey, EvidenceRequirement
from nerdush.contracts.identity import Problem, TimeWindow
from nerdush.contracts.intent import ActionRequest, FollowUp
from nerdush.contracts.invariants import check_plan
from nerdush.contracts.planning import CollectorPreference
from nerdush.contracts.policy import KnowledgePolicy, ModelPolicy, OutputPolicy
from nerdush.planning.compiler import PlanCompiler, PlanInputError
from nerdush.planning.metadata import PlanningConfigurationError
from tests.planning.fixtures import action_intent, changed_catalog, fixture, with_engine_policy


class CompilerTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()

    def compile(self, intent=None, authority=None, policy=None):
        f = self.f
        compiler = f.compiler if policy is None else PlanCompiler(f.catalog, policy)
        return compiler.compile(f.turn, intent or f.intent, f.f.memory, authority or f.authority)

    def blocked(self, plan, code, decision="clarification"):
        self.assertEqual(plan.decision, decision)
        self.assertEqual(plan.engine, "clarification")
        self.assertEqual(plan.problems[0].code, code)
        self.assertEqual((plan.steps, plan.evidence, plan.permitted_tools, plan.waves), ((), (), (), ()))
        self.assertEqual(plan.model.mode, "forbidden")
        self.assertEqual(plan.knowledge.mode, "disabled")

    def requirement(self, path="monitoring.logs", name="logs:A", **changes):
        requirement = EvidenceRequirement(requirement_id=name,
            key=EvidenceKey(target_id="host:A", data_path=path), max_age_seconds=30)
        return requirement.model_copy(update=changes)

    def test_golden_non_action_engines_preserve_meaning(self):
        for kind, engine in (("conversation", "conversation"), ("query", "evidence_query"),
                             ("investigation", "investigation"), ("provenance", "provenance")):
            with self.subTest(kind=kind):
                intent = self.f.intent.model_copy(update={"kind": kind})
                plan = self.compile(intent)
                self.assertEqual((plan.decision, plan.engine), ("ready", engine))
                self.assertEqual((plan.targets, plan.output), (intent.targets, intent.output))
                if kind in {"query", "investigation"}:
                    self.assertEqual({r.key.target_id for r in plan.evidence}, {"host:A", "host:B"})
                    self.assertEqual(plan.model_evidence_gate, "complete")
                else:
                    self.assertEqual((plan.steps, plan.evidence), ((), ()))

    def test_golden_e2_e3_e4_share_baseline_and_validation(self):
        plans = [self.compile(self.f.intent.model_copy(update={"requested_consultation": level}))
                 for level in ("E2", "E3", "E4")]
        for plan, level in zip(plans, ("E2", "E3", "E4")):
            self.assertEqual((plan.engine, plan.model.consultation_level), ("consultation", level))
            self.assertEqual(plan.evidence, plans[0].evidence)
            self.assertEqual(plan.validation, plans[0].validation)
            self.assertEqual(plan.assignments, plans[0].assignments)
            self.assertEqual(plan.requested_consultation, level)
        self.assertEqual(len({p.model.profile_class for p in plans}), 3)

    def test_golden_six_action_families_are_catalog_driven(self):
        f = self.f
        cases = (
            ("host_status", {"target": "A"}, f.f.targets[:1], "monitoring.host_state"),
            ("host_logs_today", {"target": "A"}, f.f.targets[:1], "monitoring.logs"),
            ("fleet_resources", {"target": f.fleet.target_id}, (f.fleet,), "monitoring.fleet_state"),
            ("host_group_report", {"target": f.fleet.target_id}, (f.fleet,), "monitoring.fleet_state"),
            ("monitoring_summary", {"target": f.fleet.target_id}, (f.fleet,), "monitoring.fleet_state"),
            ("compare_hosts", {"left": "A", "right": "B"}, f.f.targets, "monitoring.host_state"),
        )
        for name, args, targets, path in cases:
            with self.subTest(action=name):
                plan = self.compile(action_intent(f, name, args, targets))
                self.assertEqual((plan.decision, plan.engine, plan.model.mode), ("ready", "action", "forbidden"))
                self.assertEqual(len(plan.steps), 1)
                self.assertEqual(plan.steps[0].operation, "action")
                self.assertEqual({r.key.target_id for r in plan.evidence}, {t.target_id for t in targets})
                self.assertEqual({r.key.data_path for r in plan.evidence}, {path})
                self.assertTrue(all(a.provider_kind == "action" for a in plan.assignments))
        self.assertTrue(all(s.calls == 0 for s in f.cap.spies))

    def test_explicit_action_identity_binding_rejects_alias_and_outside_target(self):
        # This schema explicitly says target_id, not canonical_name. Planning
        # and DSL execution must interpret that field identically.
        for target in (self.f.fleet.canonical_name, "fleet:not-authorized"):
            plan = self.compile(action_intent(self.f, "fleet_resources", {"target": target}, (self.f.fleet,)))
            self.blocked(plan, "action_target_not_canonical")

    def test_unsettled_meaning_cannot_execute_or_cancel_obligations(self):
        requirement = self.requirement()
        for status in ("ambiguous", "unsupported", "failed"):
            intent = self.f.intent.model_copy(update={"status": status, "obligations": (requirement,),
                "problems": (Problem(code="meaning_unsettled", message="Need clarification"),)})
            plan = self.compile(intent)
            self.blocked(plan, "understanding_requires_clarification")
            self.assertEqual(plan.suspended_evidence, (requirement,))

    def test_explicit_clarification_pauses(self):
        self.blocked(self.compile(self.f.intent.model_copy(update={"kind": "clarification"})),
                     "understanding_requires_clarification")

    def test_consultation_needs_explicit_level(self):
        self.blocked(self.compile(self.f.intent.model_copy(update={"kind": "consultation"})),
                     "consultation_level_missing")

    def test_action_cannot_be_silently_promoted_to_consultation(self):
        intent = action_intent(self.f).model_copy(update={"requested_consultation": "E4"})
        plan = self.compile(intent)
        self.blocked(plan, "consultation_conflicts_with_intent")
        self.assertEqual(plan.suspended_actions, intent.actions)

    def test_conversation_cannot_drop_live_obligations(self):
        intent = self.f.intent.model_copy(update={"kind": "conversation", "obligations": (self.requirement(),)})
        self.blocked(self.compile(intent), "non_executing_intent_has_execution_obligations")

    def test_query_cannot_hide_action_sequence(self):
        intent = action_intent(self.f).model_copy(update={"kind": "query"})
        self.blocked(self.compile(intent), "action_sequence_conflicts_with_intent")

    def test_reproducible_saveable_and_no_runtime_invocations(self):
        first = self.compile()
        with patch("builtins.open", side_effect=AssertionError("planning performed I/O")), \
             patch("time.time", side_effect=AssertionError("planning read the clock")), \
             patch("uuid.uuid4", side_effect=AssertionError("planning used randomness")):
            second = self.compile()
        self.assertEqual(encode(first), encode(second))
        self.assertEqual(decode(encode(first)), first)
        self.assertEqual(first.plan_id, "plan:" + digest(first.model_dump(mode="json", exclude={"plan_id"})))
        self.assertTrue(all(s.calls == 0 for s in self.f.cap.spies))

    def test_policy_and_authority_changes_change_plan_identity(self):
        first = self.compile()
        new_policy = self.f.policy.model_copy(update={"revision": "new-policy"})
        new_grant = self.f.authority.model_copy(update={"revision": "new-authority"})
        self.assertNotEqual(first.plan_id, self.compile(policy=new_policy).plan_id)
        self.assertNotEqual(first.plan_id, self.compile(authority=new_grant).plan_id)

    def test_input_snapshot_fences(self):
        f = self.f
        cases = (
            (f.turn, f.intent.model_copy(update={"input_digest": digest("other")}), f.f.memory, f.authority),
            (f.turn, f.intent, f.f.memory.model_copy(update={"segment_id": "other"}), f.authority),
            (f.turn, f.intent, f.f.memory, f.authority.model_copy(update={"actor_id": "other"})),
            (f.turn, f.intent, f.f.memory, f.authority.model_copy(update={"catalog_digest": digest("other")})),
            (f.turn, f.intent, f.f.memory, f.authority.model_copy(update={"scope": f.turn.scope.model_copy(update={"thread_id": "other"})})),
        )
        for args in cases:
            with self.subTest(args=args[:1]), self.assertRaises(PlanInputError):
                f.compiler.compile(*args)

    def test_authority_validity_is_checked_and_carried_forward(self):
        for change in ({"expires_at": self.f.turn.received_at},
                       {"valid_from": self.f.turn.received_at + timedelta(seconds=1)}):
            self.blocked(self.compile(authority=self.f.authority.model_copy(update=change)),
                         "authority_expired_or_not_yet_valid", "denied")
        self.assertEqual(self.compile().authority_valid_until, self.f.authority.expires_at)

    def test_target_grant_uses_canonical_identity_not_only_id(self):
        spoof = self.f.f.targets[0].model_copy(update={"canonical_name": "another-host"})
        self.blocked(self.compile(self.f.intent.model_copy(update={"targets": (spoof,)})),
                     "target_outside_authority", "denied")

    def test_target_engine_level_and_capability_grants(self):
        cases = (({"targets": ()}, "target_outside_authority", self.f.intent),
                 ({"engines": ("conversation",)}, "engine_not_authorized", self.f.intent),
                 ({"capability_ids": ()}, "capability_not_authorized", self.f.intent),
                 ({"consultation_levels": ("E2",)}, "consultation_level_not_authorized",
                  self.f.intent.model_copy(update={"requested_consultation": "E4"})))
        for update, code, intent in cases:
            with self.subTest(code=code):
                self.blocked(self.compile(intent, self.f.authority.model_copy(update=update)), code, "denied")

    def test_permission_closure_applies_to_nested_actions(self):
        intent = action_intent(self.f, "compare_hosts", {"left": "A", "right": "B"}, self.f.f.targets)
        self.blocked(self.compile(intent, self.f.authority.model_copy(update={"permission_ids": ()})),
                     "permission_denied", "denied")

    def test_follow_up_requires_current_memory_parent(self):
        follow = FollowUp(mode="refine", parent_turn_id="turn-0", parent_intent_digest=digest("parent"))
        self.assertEqual(self.compile(self.f.intent.model_copy(update={"follow_up": follow})).decision, "ready")
        with self.assertRaisesRegex(PlanInputError, "follow_up_parent"):
            self.compile(self.f.intent.model_copy(update={"follow_up": follow.model_copy(update={"parent_turn_id": "stale"})}))

    def test_baseline_cannot_drop_target_b(self):
        intent = self.f.intent.model_copy(update={"obligations": (self.requirement(),)})
        plan = self.compile(intent)
        self.assertEqual({r.key.target_id for r in plan.evidence}, {"host:A", "host:B"})
        self.assertIn(self.requirement(), plan.evidence)

    def test_original_obligation_can_be_strengthened_not_weakened(self):
        original = self.requirement("monitoring.host_state", mandatory=False, max_age_seconds=300,
                                    acceptable_statuses=("present", "absent_by_state"))
        intent = self.f.intent.model_copy(update={"obligations": (original,)})
        plan = self.compile(intent)
        actual = next(r for r in plan.evidence if r.requirement_id == original.requirement_id)
        self.assertEqual((actual.mandatory, actual.max_age_seconds, actual.acceptable_statuses), (True, 60, ("present",)))
        weakened = plan.model_copy(update={"evidence": tuple(
            r.model_copy(update={"max_age_seconds": 301})
            if r.requirement_id == original.requirement_id else r for r in plan.evidence)})
        with self.assertRaisesRegex(ValueError, "removed or weakened"):
            check_plan(self.f.turn, intent, self.f.catalog.manifest.summary, self.f.policy, weakened)

    def test_optional_provider_failure_remains_visible(self):
        f = self.f
        optional = self.requirement(mandatory=False)
        log_tool = f.cap.collect.model_copy(update={"tool_id": "monitoring.logs_tool",
            "permission_ids": ("monitoring.logs_read",)})
        log_collector = f.resources.collectors[0].model_copy(update={"collector_id": "monitoring.logs_collector",
            "tool_id": log_tool.tool_id, "data_paths": ("monitoring.logs",)})
        resources = f.resources.model_copy(update={"collectors": (*tuple(
            c.model_copy(update={"data_paths": ("monitoring.host_state",)})
            if c.collector_id == f.cap.collector.collector_id else c for c in f.resources.collectors), log_collector),
            "tools": (*f.resources.tools, log_tool), "permissions": (*f.resources.permissions,
                PermissionSpec(permission_id="monitoring.logs_read", effect="read", description="Read logs"))})
        catalog, turn, intent, authority = changed_catalog(f, resources=resources)
        intent = intent.model_copy(update={"obligations": (optional,)})
        plan = PlanCompiler(catalog, f.policy).compile(turn, intent, f.f.memory, authority)
        self.assertEqual(plan.decision, "ready")
        self.assertIn(optional, plan.evidence)
        self.assertEqual(plan.optional_gaps[0].requirement_id, optional.requirement_id)
        self.assertEqual(plan.optional_gaps[0].problem.code, "permission_denied")

    def test_same_collector_is_shared_for_distinct_paths_on_one_target(self):
        intent = self.f.intent.model_copy(update={"targets": self.f.f.targets[:1], "obligations": (self.requirement(),)})
        plan = self.compile(intent)
        self.assertEqual((len(plan.evidence), len(plan.assignments), len(plan.steps)), (2, 2, 1))
        self.assertEqual(len(plan.steps[0].requirement_ids), 2)

    def test_time_window_is_bound_and_never_merged_with_current_baseline(self):
        window = TimeWindow(start=self.f.turn.received_at - timedelta(hours=1), end=self.f.turn.received_at)
        requirement = self.requirement("monitoring.host_state", key=EvidenceKey(
            target_id="host:A", data_path="monitoring.host_state", window=window))
        intent = self.f.intent.model_copy(update={"targets": self.f.f.targets[:1], "obligations": (requirement,)})
        plan = self.compile(intent)
        self.assertEqual((len(plan.steps), len(plan.evidence)), (2, 2))
        assignment = next(a for a in plan.assignments if a.requirement_id == requirement.requirement_id)
        step = next(s for s in plan.steps if s.step_id == assignment.step_id)
        self.assertEqual(step.arguments.unpack()["window"], window.model_dump(mode="json"))

    def test_collection_identity_is_typed_in_collector_arguments(self):
        plan = self.compile(self.f.intent.model_copy(update={"targets": (self.f.fleet,)}))
        self.assertEqual(plan.steps[0].arguments.unpack()["target"], "fleet:all")
        self.assertEqual(plan.evidence[0].key.target_id, "fleet:all")

    def test_missing_baseline_fails_before_any_model_authority(self):
        self.blocked(self.compile(policy=self.f.policy.model_copy(update={"baselines": ()})),
                     "query_has_no_evidence_contract")
        intent = self.f.intent.model_copy(update={"kind": "investigation"})
        self.blocked(self.compile(intent, policy=self.f.policy.model_copy(update={"baselines": ()})),
                     "missing_target_baseline")

    def test_unregistered_path_is_explicit_clarification(self):
        self.blocked(self.compile(self.f.intent.model_copy(update={"obligations": (self.requirement("missing.path"),)})),
                     "evidence_path_not_registered")

    def test_collection_path_cannot_satisfy_entity(self):
        self.blocked(self.compile(self.f.intent.model_copy(update={"obligations": (self.requirement("monitoring.fleet_state"),)})),
                     "evidence_target_scope_mismatch")

    def test_collector_ambiguity_requires_operator_selection(self):
        f = self.f
        duplicate = f.resources.collectors[0].model_copy(update={"collector_id": "monitoring.alternate"})
        catalog, turn, intent, authority = changed_catalog(f, resources=f.resources.model_copy(
            update={"collectors": (*f.resources.collectors, duplicate)}))
        self.blocked(PlanCompiler(catalog, f.policy).compile(turn, intent, f.f.memory, authority),
                     "evidence_provider_ambiguous")
        policy = f.policy.model_copy(update={"collector_preferences": (
            CollectorPreference(data_path="monitoring.host_state", collector_ids=(duplicate.collector_id,)),)})
        plan = PlanCompiler(catalog, policy).compile(turn, intent, f.f.memory, authority)
        self.assertTrue(all(a.provider_id == duplicate.collector_id for a in plan.assignments))

    def test_invalid_action_arguments_are_not_executed(self):
        for args in ({}, {"target": 123}, {"target": "A", "unexpected": True}):
            with self.subTest(args=args):
                self.blocked(self.compile(action_intent(self.f, values=args)), "invalid_action_arguments")

    def test_action_slots_cannot_rebind_authorized_target(self):
        self.blocked(self.compile(action_intent(self.f, values={"target": "C"})), "action_target_not_canonical")

    def test_unregistered_action_is_not_fallback_conversation(self):
        intent = action_intent(self.f)
        intent = intent.model_copy(update={"actions": (intent.actions[0].model_copy(update={"action_id": "missing"}),)})
        self.blocked(self.compile(intent), "action_not_registered")

    def test_action_schema_is_exact(self):
        intent = action_intent(self.f).model_copy(update={"actions": (ActionRequest(
            action_id="monitoring.host_status", arguments=JsonObject.from_value("unknown/v1", {"target": "A"})),)})
        self.blocked(self.compile(intent), "action_input_schema_mismatch")

    def test_action_sequence_and_external_prerequisites_form_waves(self):
        f = self.f
        base = action_intent(f)
        intent = base.model_copy(update={"actions": base.actions * 2,
            "obligations": (self.requirement(),)})
        plan = self.compile(intent)
        self.assertEqual([s.operation for s in plan.steps], ["tool", "action", "action"])
        self.assertEqual([len(w.step_ids) for w in plan.waves], [1, 1, 1])
        self.assertEqual(plan.steps[1].depends_on, (plan.steps[0].step_id,))
        self.assertIn(plan.steps[1].step_id, plan.steps[2].depends_on)

    def test_raw_fan_out_preserves_328_targets_without_model_tool_budget(self):
        targets = tuple(self.f.f.targets[0].model_copy(update={"target_id": f"host:{i}", "canonical_name": f"node{i}"})
                        for i in range(328))
        intent = self.f.intent.model_copy(update={"targets": targets, "requested_consultation": "E2"})
        plan = self.compile(intent, self.f.authority.model_copy(update={"targets": targets}))
        self.assertEqual((len(plan.steps), len(plan.evidence), len(plan.waves[0].step_ids)), (328, 328, 328))
        self.assertEqual(plan.model.max_tool_calls, 0)
        self.assertEqual(plan.output.include_all_rows, True)
        self.assertLess(plan.limits.max_concurrency, len(plan.steps))

    def test_model_sees_only_explicit_high_level_tools(self):
        model = ModelPolicy(mode="tools", profile_class="investigate", max_calls=3, max_tool_calls=2,
                            max_output_tokens=4096, allowed_tools=("monitoring.inspect",))
        policy = with_engine_policy(self.f.policy, "investigation", model=model)
        plan = self.compile(self.f.intent.model_copy(update={"kind": "investigation"}), policy=policy)
        self.assertEqual(plan.model.allowed_tools, ("monitoring.inspect",))
        self.assertEqual(set(plan.permitted_tools), {"monitoring.inspect", "monitoring.collect"})

    def test_hidden_collector_cannot_be_enabled_as_model_tool(self):
        model = ModelPolicy(mode="tools", profile_class="investigate", max_calls=3, max_tool_calls=2,
                            max_output_tokens=4096, allowed_tools=("monitoring.collect",))
        with self.assertRaisesRegex(PlanningConfigurationError, "visibility"):
            PlanCompiler(self.f.catalog, with_engine_policy(self.f.policy, "investigation", model=model))

    def test_partial_policy_changes_validation_not_evidence_requirements(self):
        strict = self.compile()
        partial = self.compile(policy=with_engine_policy(self.f.policy, "evidence_query", allow_partial=True))
        self.assertEqual(strict.evidence, partial.evidence)
        self.assertEqual((partial.model_evidence_gate, partial.validation.partial), ("disclosed_partial", "disclose"))

    def test_rag_is_separate_from_live_evidence_and_runs_in_first_wave(self):
        knowledge = KnowledgePolicy(mode="required", sources=("monitoring.runbooks",))
        policy = with_engine_policy(self.f.policy, "evidence_query", knowledge=knowledge)
        plan = self.compile(policy=policy)
        self.assertEqual(plan.evidence, self.compile().evidence)
        self.assertEqual(plan.retrievals[0].arguments.unpack(), {"query": self.f.intent.objective})
        self.assertEqual(plan.waves[0].retrieval_ids, (plan.retrievals[0].request_id,))
        self.assertFalse(plan.validation.knowledge_is_live_evidence)

    def test_conversation_can_retrieve_documentation_without_live_tools(self):
        policy = with_engine_policy(self.f.policy, "conversation",
                                    knowledge=KnowledgePolicy(mode="optional", sources=("monitoring.runbooks",)))
        plan = self.compile(self.f.intent.model_copy(update={"kind": "conversation"}), policy=policy)
        self.assertEqual((plan.steps, plan.permitted_tools, plan.evidence), ((), (), ()))
        self.assertFalse(plan.retrievals[0].mandatory)
        self.assertEqual(len(plan.waves), 1)

    def test_rag_permission_is_independent(self):
        policy = with_engine_policy(self.f.policy, "evidence_query",
                                    knowledge=KnowledgePolicy(mode="required", sources=("monitoring.runbooks",)))
        grant = self.f.authority.model_copy(update={"permission_ids": ("monitoring.read",)})
        self.blocked(self.compile(authority=grant, policy=policy), "permission_denied", "denied")

    def test_style_rag_cannot_be_required_knowledge(self):
        f = self.f
        resources = f.resources.model_copy(update={"rag_collections": (f.cap.rag.model_copy(update={"authority": "style_only"}),)})
        catalog, _, _, _ = changed_catalog(f, resources=resources)
        policy = with_engine_policy(f.policy, "evidence_query",
                                    knowledge=KnowledgePolicy(mode="required", sources=("monitoring.runbooks",)))
        with self.assertRaisesRegex(PlanningConfigurationError, "style-only"):
            PlanCompiler(catalog, policy)

    def test_requested_output_and_language_are_never_silently_rewritten(self):
        for language in ("en", "es", "he", "pt", "ru"):
            output = self.f.intent.output.model_copy(update={"language": language})
            self.assertEqual(self.compile(self.f.intent.model_copy(update={"output": output})).output, output)
        output = OutputPolicy(language="xx")
        plan = self.compile(self.f.intent.model_copy(update={"output": output}))
        self.blocked(plan, "unsupported_output_language")
        self.assertEqual(plan.output, output)

    def test_structured_output_must_be_registered(self):
        good = OutputPolicy(shape="structured", language="en", schema_ref="monitoring.report/v1")
        self.assertEqual(self.compile(self.f.intent.model_copy(update={"output": good})).output, good)
        bad = good.model_copy(update={"schema_ref": "missing/v1"})
        self.blocked(self.compile(self.f.intent.model_copy(update={"output": bad})), "output_schema_not_registered")

    def test_persistence_records_only_original_turn_and_validated_answer(self):
        plan = self.compile()
        self.assertEqual(plan.persistence.commit, "validated_outcome_only")
        self.assertEqual(plan.persistence.history, "append_original_user_and_validated_answer")
        self.assertFalse(plan.persistence.persist_failed_attempts_as_history)
        self.assertEqual(plan.persistence.delivery, "separate_state")
