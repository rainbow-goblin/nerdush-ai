"""Representability gates only: no parser, classifier, planner or route is executed."""

import unittest

from nerdush.contracts.codec import decode, encode
from nerdush.contracts.evidence import EvidenceKey, EvidenceRequirement
from nerdush.contracts.identity import TargetRef
from nerdush.contracts.invariants import check_intent, check_plan
from nerdush.contracts.intent import ActionRequest, FollowUp
from nerdush.contracts.linguistics import UDToken
from nerdush.contracts.plan import PlanStep
from nerdush.contracts.policy import ModelPolicy, OutputPolicy
from tests.contracts.fixtures import ACTIONS, fixture, issue, payload


class RouteShapeTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()

    def verify(self, intent, plan):
        f = self.f
        check_intent(f.turn, intent, f.analysis)
        check_plan(f.turn, intent, f.catalog, f.policy, plan)
        self.assertEqual(decode(encode(plan)), plan)

    def test_conversation_provenance_and_clarification(self):
        f = self.f
        for engine in ("conversation", "provenance", "clarification"):
            with self.subTest(engine=engine):
                intent = f.intent.model_copy(update={"kind": engine, "targets": (), "obligations": ()})
                plan = f.plan.model_copy(update={"engine": engine, "intent_digest": intent.fingerprint(), "targets": (),
                    "evidence": (), "steps": (), "permitted_tools": (), "capability_ids": ()})
                self.verify(intent, plan)

    def test_nonexecuting_engines_reject_tool_authority(self):
        for engine in ("conversation", "provenance", "clarification"):
            with self.subTest(engine=engine), self.assertRaises(ValueError):
                self.f.plan.model_copy(update={"engine": engine})

    def test_all_six_baseline_actions_preserve_slots(self):
        slots = {"compare_hosts": {"host_a": "A", "host_b": "B"}, "fleet_resources": {},
                 "host_group_report": {"selector": "monitoring.host_state"}, "host_logs_today": {"host": "A"},
                 "host_status": {"host": "A"}, "monitoring_summary": {}}
        self.assertEqual(set(slots), set(ACTIONS))
        for action_id, values in slots.items():
            with self.subTest(action=action_id):
                request = ActionRequest(action_id=action_id, arguments=payload(values))
                intent = self.f.intent.model_copy(update={"kind": "action", "actions": (request,)})
                step = PlanStep(step_id="action:1", operation="action", binding_id=action_id, arguments=request.arguments,
                                target_ids=tuple(t.target_id for t in self.f.targets),
                                requirement_ids=tuple(r.requirement_id for r in self.f.requirements))
                plan = self.f.plan.model_copy(update={"engine": "action", "intent_digest": intent.fingerprint(),
                                                       "steps": (step,), "model": ModelPolicy(mode="forbidden")})
                self.verify(intent, plan)
                changed = plan.model_copy(update={"steps": (step.model_copy(update={"arguments": payload({"wrong": "slot"})}),)})
                with self.assertRaises(ValueError):
                    check_plan(self.f.turn, intent, self.f.catalog, self.f.policy, changed)

    def test_query_and_investigation(self):
        for kind, engine in (("query", "evidence_query"), ("investigation", "investigation")):
            with self.subTest(engine=engine):
                intent = self.f.intent.model_copy(update={"kind": kind})
                plan = self.f.plan.model_copy(update={"engine": engine, "intent_digest": intent.fingerprint()})
                self.verify(intent, plan)

    def test_consultation_e2_e3_e4_preserved(self):
        for level in ("E2", "E3", "E4"):
            with self.subTest(level=level):
                intent = self.f.intent.model_copy(update={"kind": "consultation", "requested_consultation": level})
                model = self.f.plan.model.model_copy(update={"consultation_level": level})
                plan = self.f.plan.model_copy(update={"engine": "consultation", "intent_digest": intent.fingerprint(), "model": model})
                self.verify(intent, plan)
                other_level = "E2" if level != "E2" else "E3"
                with self.assertRaises(ValueError):
                    check_plan(self.f.turn, intent, self.f.catalog, self.f.policy,
                               plan.model_copy(update={"model": model.model_copy(update={"consultation_level": other_level})}))

    def test_ud_and_adaptive_share_intent_contract(self):
        for source in ("ud", "adaptive", "explicit"):
            with self.subTest(source=source):
                intent = self.f.intent.model_copy(update={"source": source})
                self.verify(intent, self.f.plan.model_copy(update={"intent_digest": intent.fingerprint()}))

    def test_unresolved_and_failed_understanding_use_explicit_clarification(self):
        for status in ("ambiguous", "unsupported", "failed"):
            with self.subTest(status=status):
                intent = self.f.intent.model_copy(update={"status": status, "kind": "unknown", "problems": (issue(status),)})
                plan = self.f.plan.model_copy(update={"engine": "clarification", "intent_digest": intent.fingerprint(),
                                                       "steps": (), "evidence": (), "permitted_tools": ()})
                self.verify(intent, plan)

    def test_explicit_follow_up_parent_and_resolved_entities_survive(self):
        intent = self.f.intent.model_copy(update={"follow_up": FollowUp(mode="refine", parent_turn_id="turn-0",
                                                                        parent_intent_digest="1" * 64)})
        plan = self.f.plan.model_copy(update={"intent_digest": intent.fingerprint()})
        self.verify(intent, plan)
        self.assertEqual(decode(encode(plan)).targets, self.f.targets)

    def test_follow_up_cannot_have_implicit_parent(self):
        with self.assertRaises(ValueError):
            FollowUp(mode="continue")

    def test_single_multi_and_collection_targets(self):
        f = self.f
        fleet = TargetRef(target_id="fleet:all", entity_type="host", kind="collection", identity_source="test-registry",
                           canonical_name="All hosts", selector=payload({"all": True}))
        for targets in (f.targets[:1], f.targets, (fleet,)):
            with self.subTest(targets=targets):
                reqs = tuple(EvidenceRequirement(requirement_id="req:" + t.target_id,
                    key=EvidenceKey(target_id=t.target_id, data_path="monitoring.summary"), max_age_seconds=60) for t in targets)
                intent = f.intent.model_copy(update={"targets": targets, "obligations": reqs})
                plan = f.plan.model_copy(update={"targets": targets, "evidence": reqs, "steps": (), "intent_digest": intent.fingerprint()})
                self.verify(intent, plan)

    def test_output_shapes(self):
        for output in (OutputPolicy(language="en"), OutputPolicy(shape="report", language="en"), self.f.output,
                       OutputPolicy(shape="structured", language="en", schema_ref="example.report/v1")):
            with self.subTest(shape=output.shape):
                intent = self.f.intent.model_copy(update={"output": output})
                plan = self.f.plan.model_copy(update={"intent_digest": intent.fingerprint(), "output": output})
                self.verify(intent, plan)

    def test_five_baseline_languages_are_representable(self):
        for language in ("en", "es", "he", "pt", "ru"):
            with self.subTest(language=language):
                analysis = self.f.analysis.model_copy(update={"language": language})
                self.assertEqual(decode(encode(analysis)).language, language)

    def test_ud_tree_rejects_missing_head(self):
        bad = UDToken(sentence=1, index=2, head=9, text="A", lemma="A", upos="PROPN", deprel="obj", start=8, end=9)
        with self.assertRaises(ValueError):
            self.f.analysis.model_copy(update={"tokens": self.f.analysis.tokens + (bad,)})

    def test_ud_tree_rejects_cycle(self):
        a = UDToken(sentence=1, index=2, head=3, text="A", lemma="A", upos="PROPN", deprel="obj", start=8, end=9)
        b = UDToken(sentence=1, index=3, head=2, text="B", lemma="B", upos="PROPN", deprel="conj", start=10, end=11)
        with self.assertRaises(ValueError):
            self.f.analysis.model_copy(update={"tokens": self.f.analysis.tokens + (a, b)})

    def test_ud_tree_rejects_two_roots(self):
        token = self.f.analysis.tokens[0].model_copy(update={"index": 2})
        with self.assertRaises(ValueError):
            self.f.analysis.model_copy(update={"tokens": self.f.analysis.tokens + (token,)})
