"""Persisted planning artifacts must retain acquisition and authority fences."""

import json
from pathlib import Path
import tempfile
import unittest

from nerdush.app.planning import prepare_plan_compiler
from nerdush.contracts.codec import decode, encode
from nerdush.contracts.planning import ExecutionWave, PlanningPolicy
from nerdush.contracts.policy import KnowledgePolicy
from tests.planning.fixtures import action_intent, fixture, with_engine_policy


class PlanningContractTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()
        self.plan = self.f.compiler.compile(self.f.turn, self.f.intent, self.f.f.memory, self.f.authority)

    def reject(self, **changes):
        value = self.plan.model_dump(mode="json")
        value.update(changes)
        with self.assertRaises(ValueError):
            decode(json.dumps(value))

    def test_all_new_wire_roots_round_trip(self):
        for value in (self.f.policy, self.f.authority, self.plan):
            self.assertEqual(decode(encode(value)), value)

    def test_policy_requires_all_engines_and_explicit_consultation_levels(self):
        with self.assertRaisesRegex(ValueError, "seven engines"):
            self.f.policy.model_copy(update={"engines": self.f.policy.engines[:-1]})

    def test_consultation_profiles_must_be_distinct(self):
        engines = tuple(p.model_copy(update={"model": p.model.model_copy(update={"profile_class": "same"})})
                        if p.engine == "consultation" else p for p in self.f.policy.engines)
        with self.assertRaisesRegex(ValueError, "consultation profile"):
            self.f.policy.model_copy(update={"engines": engines})

    def test_deterministic_action_cannot_hide_model_work(self):
        model = next(p.model for p in self.f.policy.engines if p.engine == "conversation")
        with self.assertRaisesRegex(ValueError, "conceal a model"):
            with_engine_policy(self.f.policy, "action", model=model)

    def test_clarification_cannot_start_retrieval(self):
        with self.assertRaisesRegex(ValueError, "cannot start acquisition"):
            with_engine_policy(self.f.policy, "clarification",
                               knowledge=KnowledgePolicy(mode="optional", sources=("monitoring.runbooks",)))

    def test_every_requirement_needs_exactly_one_assignment(self):
        self.reject(assignments=[])
        self.reject(assignments=[a.model_dump(mode="json") for a in self.plan.assignments] * 2)

    def test_assignment_cannot_switch_target(self):
        assignments = [a.model_dump(mode="json") for a in self.plan.assignments]
        assignments[0]["step_id"] = assignments[1]["step_id"]
        self.reject(assignments=assignments)

    def test_mandatory_evidence_cannot_use_optional_acquisition(self):
        steps = [s.model_dump(mode="json") for s in self.plan.steps]
        steps[0]["mandatory"] = False
        self.reject(steps=steps)

    def test_waves_cannot_skip_or_duplicate_work(self):
        self.reject(waves=[])
        self.reject(waves=[w.model_dump(mode="json") for w in self.plan.waves] * 2)

    def test_action_dependency_must_complete_in_an_earlier_wave(self):
        intent = action_intent(self.f)
        intent = intent.model_copy(update={"actions": intent.actions * 2})
        plan = self.f.compiler.compile(self.f.turn, intent, self.f.f.memory, self.f.authority)
        with self.assertRaisesRegex(ValueError, "dependency wave"):
            plan.model_copy(update={"waves": (ExecutionWave(index=0, step_ids=tuple(s.step_id for s in plan.steps)),)})

    def test_blocked_decision_cannot_keep_execution(self):
        self.reject(decision="denied")

    def test_live_evidence_gate_cannot_be_disabled(self):
        self.reject(model_evidence_gate="not_required")
        self.reject(validation={**self.plan.validation.model_dump(mode="json"), "knowledge_is_live_evidence": True})

    def test_partial_policy_cannot_disagree_with_validation(self):
        self.reject(allow_partial=True)

    def test_rag_request_cannot_be_erased_or_reclassified(self):
        policy = with_engine_policy(self.f.policy, "evidence_query",
                                    knowledge=KnowledgePolicy(mode="required", sources=("monitoring.runbooks",)))
        plan = prepare_plan_compiler(self.f.catalog, policy).compile(
            self.f.turn, self.f.intent, self.f.f.memory, self.f.authority)
        with self.assertRaisesRegex(ValueError, "match knowledge policy"):
            plan.model_copy(update={"retrievals": ()})
        with self.assertRaisesRegex(ValueError, "mandatory flag"):
            plan.model_copy(update={"retrievals": (plan.retrievals[0].model_copy(update={"mandatory": False}),)})

    def test_operator_config_is_strict_versioned_data(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "planning.json"
            for text in ('{}', '{"schema_id":"nerdush.planning-policy/v999"}',
                         '{"schema_id":"x","schema_id":"y"}'):
                path.write_text(text, encoding="utf-8")
                with self.subTest(text=text), self.assertRaises(ValueError):
                    PlanningPolicy.model_validate_json(path.read_text())
            path.write_text(encode(self.f.policy), encoding="utf-8")
            self.assertIsInstance(PlanningPolicy.model_validate_json(path.read_text()), PlanningPolicy)
