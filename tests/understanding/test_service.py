import asyncio
import unittest
from unittest.mock import Mock

from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.evidence import EvidenceKey, EvidenceRequirement
from nerdush.contracts.identity import TargetRef
from nerdush.contracts.intent import ActionRequest, FollowUp
from nerdush.contracts.policy import OutputPolicy
from nerdush.contracts.understanding import (
    AdaptiveMeaning,
    EntityAlias,
    ExplicitUnderstanding,
    InformationNeed,
)
from nerdush.nlp.linguistic_backend import AnalysisDocument, AnalyzedToken
from nerdush.observability import logging as runtime_logging
from nerdush.observability.logging import DiagnosticPolicy

from tests.understanding.fixtures import COMPARE, LANGUAGES, SHOW, AdaptiveSpy, fixture


class UnderstandingTests(unittest.TestCase):
    def resolve(self, f, text=None, language="en", **kwargs):
        turn = f.turn.model_copy(update={"user_text": text or f.turn.user_text, "language": language})
        return asyncio.run(f.service.understand(turn, f.f.memory, **kwargs))

    def meaning(self, **changes):
        return AdaptiveMeaning(status="resolved", kind="query", objective="Read logs", confidence=1.0,
            target_ids=("host:A",), information_needs=(InformationNeed(target_id="host:A", data_path="monitoring.logs"),),
            output=OutputPolicy(language="en")).model_copy(update=changes)

    def test_five_languages_resolve_canonical_actions_without_fallback(self):
        adaptive = AdaptiveSpy()
        f = fixture(adaptive)
        for lang in LANGUAGES:
            with self.subTest(language=lang):
                result = self.resolve(f, SHOW[lang] + " node1", lang)
                self.assertEqual((result.intent.source, result.intent.status, result.intent.kind), ("ud", "resolved", "action"))
                self.assertEqual(result.intent.actions[0].arguments.unpack(), {"target": "node1"})
                self.assertEqual(result.intent.obligations[0].key.target_id, "host:A")
                self.assertEqual(result.intent.obligations[0].key.data_path, "monitoring.host_state")
        self.assertEqual(len(f.parser.calls), 5)
        self.assertEqual(adaptive.calls, [])
        self.assertTrue(all(spy.calls == 0 for spy in f.spies))

    def test_one_analysis_and_one_shared_matcher_per_turn(self):
        adaptive = AdaptiveSpy(self.meaning())
        f = fixture(adaptive)
        matcher = f.service._matchers["en"]
        f.service._matchers["en"] = Mock(wraps=matcher)
        result = self.resolve(f, "Show node1 Logs")
        self.assertEqual(len(f.parser.calls), 1)
        self.assertEqual(f.service._matchers["en"].call_count, 1)
        self.assertEqual(len(adaptive.calls), 1)
        self.assertEqual(adaptive.calls[0].analysis, result.analysis)
        self.assertEqual(result.intent.obligations[0].key.data_path, "monitoring.logs")

    def test_supplied_analysis_is_reused_without_reparse(self):
        f = fixture()
        analysis = asyncio.run(f.service.analyze(f.turn))
        result = asyncio.run(f.service.understand(f.turn, f.f.memory, analysis))
        self.assertEqual(len(f.parser.calls), 1)
        self.assertEqual(result.analysis, analysis)

    def test_supplied_analysis_with_wrong_input_parser_or_text_is_rejected(self):
        f = fixture()
        analysis = asyncio.run(f.service.analyze(f.turn))
        for update in ({"input_digest": digest("other")}, {"parser_revision": "other"},
                       {"analyzed_text_digest": digest("other")}, {"language": "ru"}):
            with self.subTest(update=update), self.assertRaisesRegex(ValueError, "supplied_ud"):
                asyncio.run(f.service.understand(f.turn, f.f.memory, analysis.model_copy(update=update)))

    def test_asset_alias_becomes_canonical_name(self):
        f = fixture()
        result = self.resolve(f, "Show A")
        self.assertEqual(result.intent.actions[0].arguments.unpack(), {"target": "node1"})
        self.assertEqual(f.parser.calls[0][1], "Show srv001")

    def test_adaptive_target_id_is_encoded_as_registered_canonical_name(self):
        action = ActionRequest(action_id="monitoring.host_status",
            arguments=JsonObject.from_value("monitoring.args/v1",
                                             {"target": "host:A"}))
        adaptive = AdaptiveSpy(AdaptiveMeaning(
            status="resolved", kind="action", objective="Inspect node1",
            confidence=1.0, target_ids=("host:A",), actions=(action,),
            output=OutputPolicy(language="en")))
        f = fixture(adaptive)
        result = self.resolve(f, "Inspect node1")
        self.assertEqual((result.intent.status, result.intent.kind),
                         ("resolved", "action"))
        self.assertEqual(result.intent.actions[0].arguments.unpack(),
                         {"target": "node1"})

    def test_asset_ambiguity_never_selects_first_alias_or_calls_model(self):
        other = TargetRef(target_id="host:C", entity_type="host", identity_source="test", canonical_name="node3")
        adaptive = AdaptiveSpy()
        f = fixture(adaptive, (EntityAlias(alias="node1", target=other),))
        result = self.resolve(f)
        self.assertEqual(result.intent.status, "ambiguous")
        self.assertEqual(result.intent.problems[0].code, "ambiguous_asset")
        self.assertEqual(adaptive.calls, [])

    def test_unknown_asset_falls_back_without_granting_model_identity_authority(self):
        adaptive = AdaptiveSpy(AdaptiveMeaning(
            status="ambiguous", kind="clarification", objective="Clarify the requested host",
            confidence=1.0, unresolved_mentions=("unknown_server",),
            output=OutputPolicy(language="en")))
        f = fixture(adaptive)
        result = self.resolve(f, "How is unknown_server")
        self.assertEqual((result.intent.source, result.intent.status, result.intent.kind),
                         ("adaptive", "ambiguous", "clarification"))
        self.assertEqual(result.intent.problems[0].code, "adaptive_meaning_unresolved")
        self.assertEqual(len(adaptive.calls), 1)
        self.assertNotIn("host:unknown_server",
                         {target.target_id for target in adaptive.calls[0].allowed_targets})

    def test_verified_asset_still_uses_deterministic_rule_without_model(self):
        adaptive = AdaptiveSpy()
        f = fixture(adaptive)
        result = self.resolve(f, "How is node1")
        self.assertEqual((result.intent.source, result.intent.status, result.intent.kind),
                         ("ud", "resolved", "action"))
        self.assertEqual(result.intent.actions[0].arguments.unpack(), {"target": "node1"})
        self.assertEqual(adaptive.calls, [])

    def test_rejected_asset_rule_is_diagnostic_and_does_not_block_fallback(self):
        adaptive = AdaptiveSpy()
        f = fixture(adaptive)

        def rejected_asset_rule(tokens, *, diagnostics, **kwargs):
            diagnostics.update({
                "reason_counts": {"asset_not_verified": 1},
                "rule_reasons": {
                    "monitoring.host_status:en:phrase:37": "asset_not_verified"
                },
                "pruned_by_index": 0,
            })
            return []

        f.service._matchers["en"] = rejected_asset_rule
        result = self.resolve(f, "Hey, how are you?")
        self.assertEqual((result.intent.source, result.intent.kind, result.adaptive_used),
                         ("adaptive", "conversation", True))
        self.assertEqual(len(adaptive.calls), 1)

    def test_repeated_marker_collision_fails_closed(self):
        f = fixture()
        result = self.resolve(f, "Show node1 srv001")
        self.assertEqual(result.intent.problems[0].code, "identity_marker_split_or_collision")

    def test_two_host_slots_keep_surface_role_order(self):
        f = fixture()
        for lang in LANGUAGES:
            result = self.resolve(f, COMPARE[lang] + " node2 node1", lang)
            self.assertEqual(result.intent.kind, "action", result.intent)
            self.assertEqual(result.intent.actions[0].arguments.unpack(), {"first": "node2", "second": "node1"})
            self.assertEqual({r.key.target_id for r in result.intent.obligations}, {"host:A", "host:B"})

    def test_language_rejection_does_not_parse_or_call_model(self):
        adaptive = AdaptiveSpy()
        f = fixture(adaptive)
        for update in ({"language": "de"}, {"language_confidence": 0.5}):
            result = asyncio.run(f.service.resolve(f.turn.model_copy(update=update), f.f.memory))
            self.assertNotEqual(result.status, "resolved")
        self.assertEqual(f.parser.calls, [])
        self.assertEqual(adaptive.calls, [])

    def test_catalog_and_memory_mismatch_fail_before_parser(self):
        f = fixture()
        for update in ({"catalog_digest": digest("changed")}, {"memory_snapshot_digest": digest("changed")}):
            with self.assertRaises(ValueError):
                asyncio.run(f.service.resolve(f.turn.model_copy(update=update), f.f.memory))
        self.assertEqual(f.parser.calls, [])

    def test_parser_failure_is_not_a_silent_conversation(self):
        f = fixture(AdaptiveSpy())
        f.parser.parse = Mock(side_effect=RuntimeError("broken model"))
        result = self.resolve(f)
        self.assertEqual(result.intent.problems[0].code, "ud_analysis_failed")
        self.assertEqual(result.intent.kind, "clarification")

    def test_greeting_uses_one_structured_fallback(self):
        adaptive = AdaptiveSpy()
        f = fixture(adaptive)
        result = self.resolve(f, "Hello")
        self.assertEqual((result.intent.source, result.intent.kind, result.adaptive_used), ("adaptive", "conversation", True))
        self.assertEqual(len(adaptive.calls), 1)
        self.assertEqual(len(f.parser.calls), 1)

    def test_prior_intent_is_exposed_only_for_deterministic_follow_up_signals(self):
        prior_fixture = fixture(AdaptiveSpy())
        prior = prior_fixture.f.intent.model_copy(update={
            "turn_id": "turn-0", "targets": (prior_fixture.first,), "obligations": ()})
        self.resolve(prior_fixture, "Who are you?", prior_intent=prior)
        self.assertEqual(prior_fixture.service._adaptive.calls[0].follow_up_signals, ())

        follow_up = fixture(AdaptiveSpy())
        prior = follow_up.f.intent.model_copy(update={
            "turn_id": "turn-0", "targets": (follow_up.first,), "obligations": ()})
        self.resolve(follow_up, "Again", prior_intent=prior)
        self.assertIn("continuation_marker", follow_up.service._adaptive.calls[0].follow_up_signals)

        target_fragment = fixture(AdaptiveSpy())
        prior = target_fragment.f.intent.model_copy(update={
            "turn_id": "turn-0", "targets": (target_fragment.first,), "obligations": ()})
        self.resolve(target_fragment, "node2", prior_intent=prior)
        request = target_fragment.service._adaptive.calls[0]
        self.assertIn("target_fragment", request.follow_up_signals)
        self.assertEqual([target.target_id for target in request.mentioned_targets], ["host:B"])

    def test_third_person_verb_is_not_a_follow_up_pronoun(self):
        f = fixture(AdaptiveSpy())
        prior = f.f.intent.model_copy(update={
            "turn_id": "turn-0", "targets": (f.first,), "obligations": ()})
        text = "Explain what is urgent"
        f.parser.documents["en", text] = AnalysisDocument(language="en", text=text,
            normalized_text=text, backend="test", model="synthetic", processors="test", tokens=(
                AnalyzedToken(text="Explain", lemma="explain", upos="VERB", head=0,
                              deprel="root", start=0, end=7),
                AnalyzedToken(text="what", lemma="what", upos="PRON", head=1,
                              deprel="obj", feats="PronType=Int", start=8, end=12),
                AnalyzedToken(text="is", lemma="be", upos="AUX", head=1,
                              deprel="aux", feats="Person=3|VerbForm=Fin", start=13, end=15),
                AnalyzedToken(text="urgent", lemma="urgent", upos="ADJ", head=1,
                              deprel="xcomp", start=16, end=22),
            ))
        self.resolve(f, text, prior_intent=prior)
        self.assertNotIn("referential_pronoun", f.service._adaptive.calls[0].follow_up_signals)

    def test_domain_named_host_is_disambiguated_before_adaptive_routing(self):
        host = TargetRef(target_id="host:monitoring", entity_type="host", identity_source="test",
                         canonical_name="monitoring")
        request_action = ActionRequest(action_id="monitoring.monitoring_summary",
            arguments=JsonObject.from_value("monitoring.empty/v1", {}))
        adaptive = AdaptiveSpy(AdaptiveMeaning(status="resolved", kind="action",
            objective="Monitoring summary", confidence=1.0, actions=(request_action,),
            output=OutputPolicy(language="en")))
        f = fixture(adaptive, (EntityAlias(alias="monitoring", target=host),))

        result = self.resolve(f, "Show critical and warnings from monitoring")

        self.assertEqual((result.intent.status, result.intent.kind), ("resolved", "action"))
        self.assertEqual(result.intent.targets, (f.collection,))
        self.assertEqual(result.intent.obligations[0].key,
                         EvidenceKey(target_id="fleet:all", data_path="monitoring.overview"))
        self.assertEqual(adaptive.calls[0].mentioned_targets, ())
        self.assertNotIn("host:monitoring",
                         {target.target_id for target in adaptive.calls[0].allowed_targets})

    def test_explicit_host_cue_keeps_domain_named_asset(self):
        host = TargetRef(target_id="host:monitoring", entity_type="host", identity_source="test",
                         canonical_name="monitoring")
        adaptive = AdaptiveSpy(self.meaning(target_ids=("host:monitoring",),
            information_needs=(InformationNeed(target_id="host:monitoring", data_path="monitoring.logs"),)))
        f = fixture(adaptive, (EntityAlias(alias="monitoring", target=host),))
        self.resolve(f, "Inspect host monitoring")
        self.assertEqual([target.target_id for target in adaptive.calls[0].mentioned_targets],
                         ["host:monitoring"])

    def test_unqualified_domain_named_asset_requires_clarification(self):
        host = TargetRef(target_id="host:monitoring", entity_type="host", identity_source="test",
                         canonical_name="monitoring")
        adaptive = AdaptiveSpy()
        f = fixture(adaptive, (EntityAlias(alias="monitoring", target=host),))
        result = self.resolve(f, "Status of monitoring")
        self.assertEqual((result.intent.status, result.intent.kind), ("ambiguous", "clarification"))
        self.assertEqual(result.intent.problems[0].code, "ambiguous_domain_or_asset")
        self.assertEqual(adaptive.calls, [])

    def test_reviewed_domain_phrase_wins_over_domain_named_asset(self):
        host = TargetRef(target_id="host:monitoring", entity_type="host", identity_source="test",
                         canonical_name="monitoring")
        adaptive = AdaptiveSpy()
        f = fixture(adaptive, (EntityAlias(alias="monitoring", target=host),))
        result = self.resolve(f, "What's up with monitoring?")
        self.assertEqual((result.intent.source, result.intent.status, result.intent.kind),
                         ("ud", "resolved", "action"))
        self.assertEqual(result.intent.targets, (f.collection,))
        self.assertEqual(adaptive.calls, [])

    def test_targeted_understanding_diagnostics_explain_ud_adaptive_and_rejection(self):
        previous = runtime_logging._POLICY
        runtime_logging._POLICY = DiagnosticPolicy(
            request_ids=True, user_text=True, understanding_details=True,
            exception_tracebacks=True, payload_limit_chars=16384)
        self.addCleanup(setattr, runtime_logging, "_POLICY", previous)

        deterministic = fixture()
        with self.assertLogs("nerdush.turn.understanding", level="DEBUG") as captured:
            self.resolve(deterministic, "Show node1")
        rendered = "\n".join(captured.output)
        self.assertIn("UNDERSTANDING_INPUT", rendered)
        self.assertIn("UNDERSTANDING_UD_ANALYSIS", rendered)
        self.assertIn("UNDERSTANDING_UD_DIAGNOSTICS", rendered)
        self.assertIn('"matched_rule_ids":["monitoring.host_status:en:phrase:0"]', rendered)
        self.assertIn('"action_ids":["monitoring.host_status"]', rendered)

        adaptive = fixture(AdaptiveSpy(self.meaning()))
        with self.assertLogs("nerdush.turn.understanding", level="DEBUG") as captured:
            self.resolve(adaptive, "Hello")
        rendered = "\n".join(captured.output)
        self.assertIn("UNDERSTANDING_ADAPTIVE_REQUEST", rendered)
        self.assertIn("UNDERSTANDING_ADAPTIVE_DECISION", rendered)
        self.assertIn('"target_ids":["host:A"]', rendered)
        self.assertIn('"data_path":"monitoring.logs"', rendered)

        rejected = fixture(AdaptiveSpy(self.meaning()))
        prior = rejected.f.intent.model_copy(update={
            "turn_id": "turn-0", "targets": (rejected.first,), "obligations": ()})
        with self.assertLogs("nerdush.turn.understanding", level="DEBUG") as captured:
            result = self.resolve(rejected, "New question", prior_intent=prior)
        self.assertEqual(result.intent.status, "failed")
        self.assertIn('"code":"standalone_cannot_inherit_prior_targets"',
                      "\n".join(captured.output))

    def test_mention_is_not_automatically_requested_execution_scope(self):
        f = fixture(AdaptiveSpy())
        result = self.resolve(f, "I work with node1")
        self.assertEqual(result.intent.kind, "conversation")
        self.assertEqual(result.intent.targets, ())

    def test_classifier_may_select_one_mentioned_target_without_inheriting_incidental_other(self):
        f = fixture(AdaptiveSpy(self.meaning()))
        result = self.resolve(f, "Explain node1 versus node2")
        self.assertEqual(result.intent.status, "resolved")
        self.assertEqual(result.intent.targets, (f.first,))

    def test_classifier_cannot_drop_target_of_normative_evidence(self):
        f = fixture(AdaptiveSpy(self.meaning(target_ids=(), information_needs=())))
        result = self.resolve(f, "Logs node1")
        self.assertEqual(result.intent.status, "resolved")
        self.assertEqual(result.intent.targets, (f.first,))

    def test_evidence_from_ud_is_preserved_when_classifier_returns_none(self):
        adaptive = AdaptiveSpy(self.meaning(information_needs=()))
        f = fixture(adaptive)
        result = self.resolve(f, "Logs node1")
        self.assertEqual(result.intent.status, "resolved")
        self.assertEqual(len(result.intent.obligations), 1)
        self.assertEqual(result.intent.obligations[0].key, EvidenceKey(target_id="host:A", data_path="monitoring.logs"))

    def test_ud_evidence_cannot_be_downgraded_to_conversation(self):
        adaptive = AdaptiveSpy(self.meaning(kind="conversation", information_needs=()))
        f = fixture(adaptive)
        result = self.resolve(f, "Logs node1")
        self.assertEqual(result.intent.status, "failed")
        self.assertEqual(result.intent.kind, "clarification")
        self.assertEqual(len(result.intent.obligations), 1)

    def test_unbound_evidence_requires_target_binding_not_path_only_success(self):
        adaptive = AdaptiveSpy(self.meaning(information_needs=(), target_ids=()))
        f = fixture(adaptive)
        result = self.resolve(f, "Logs node1 node2")
        self.assertEqual(result.intent.status, "failed")
        self.assertEqual(adaptive.calls[0].pending_data_paths, ("monitoring.logs",))
        self.assertEqual(result.intent.obligations, ())

    def test_evidence_binds_only_same_ud_clause_not_neighboring_host(self):
        f = fixture(AdaptiveSpy(self.meaning(information_needs=())))
        result = self.resolve(f, "Get Logs node1 Show node2")
        self.assertEqual([(r.key.target_id, r.key.data_path) for r in result.intent.obligations],
                         [("host:A", "monitoring.logs")])

    def test_negative_evidence_does_not_activate_positive_rule(self):
        f = fixture(AdaptiveSpy())
        result = self.resolve(f, "Get not Logs node1")
        self.assertEqual(result.intent.obligations, ())
        self.assertFalse(result.intent.matched_rule_ids)

    def test_negation_in_another_clause_does_not_suppress_positive_evidence(self):
        f = fixture(AdaptiveSpy(self.meaning(information_needs=())))
        result = self.resolve(f, "Get Logs node1 Show not node2")
        self.assertEqual({r.key.target_id for r in result.intent.obligations}, {"host:A"})

    def test_negated_or_compound_action_cannot_be_restored_by_fallback(self):
        request = ActionRequest(action_id="monitoring.host_status",
                                arguments=JsonObject.from_value("monitoring.args/v1", {"target": "node1"}))
        adaptive = AdaptiveSpy(self.meaning(kind="action", actions=(request,), information_needs=()))
        for text in ("Show not node1", "Show node1 reboot node2"):
            f = fixture(adaptive)
            result = self.resolve(f, text)
            self.assertEqual(result.intent.status, "failed")
            self.assertIn("monitoring.host_status", adaptive.calls[-1].ud_blocked_actions)

    def test_explicit_output_and_consultation_override_model_guess(self):
        adaptive = AdaptiveSpy(self.meaning())
        f = fixture(adaptive)
        output = OutputPolicy(shape="table", language="ru", columns=("host", "logs"))
        explicit = ExplicitUnderstanding(output=output, consultation="E4")
        result = self.resolve(f, "Logs node1", explicit=explicit)
        self.assertEqual(result.intent.output, output)
        self.assertEqual((result.intent.kind, result.intent.requested_consultation), ("consultation", "E4"))

    def test_matched_action_with_explicit_consultation_keeps_evidence_not_execution(self):
        f = fixture()
        result = self.resolve(f, explicit=ExplicitUnderstanding(consultation="E3"))
        self.assertEqual(result.intent.kind, "consultation")
        self.assertEqual(result.intent.actions, ())
        self.assertEqual(len(result.intent.obligations), 1)

    def test_explicit_obligation_is_not_weakened(self):
        f = fixture()
        requirement = EvidenceRequirement(requirement_id="explicit", max_age_seconds=10,
            key=EvidenceKey(target_id="host:A", data_path="monitoring.host_state"))
        result = self.resolve(f, explicit=ExplicitUnderstanding(targets=(f.first,), obligations=(requirement,)))
        self.assertEqual(result.intent.obligations, (requirement,))

    def test_wrong_identity_type_in_adaptive_action_is_rejected(self):
        action = ActionRequest(action_id="monitoring.host_status",
                               arguments=JsonObject.from_value("monitoring.args/v1", {"target": "all hosts"}))
        adaptive = AdaptiveSpy(self.meaning(kind="action", actions=(action,), target_ids=("fleet:all",), information_needs=()))
        f = fixture(adaptive)
        result = self.resolve(f, "Inspect all hosts")
        self.assertEqual(result.intent.status, "failed")
        self.assertEqual(result.intent.obligations, ())

    def test_unknown_model_target_or_data_path_is_rejected(self):
        for changes in ({"target_ids": ("host:invented",)},
                        {"information_needs": (InformationNeed(target_id="host:A", data_path="unknown.path"),)}):
            f = fixture(AdaptiveSpy(self.meaning(**changes)))
            result = self.resolve(f, "Explain node1")
            self.assertEqual(result.intent.status, "failed")

    def test_unknown_action_or_argument_schema_is_rejected(self):
        for action in ("unknown.action", "monitoring.host_status"):
            value = ActionRequest(action_id=action, arguments=JsonObject.from_value("wrong/v1", {}))
            f = fixture(AdaptiveSpy(self.meaning(kind="action", actions=(value,), information_needs=())))
            result = self.resolve(f, "Explain node1")
            self.assertEqual(result.intent.status, "failed")

    def test_adaptive_validation_is_atomic_no_partial_evidence_on_error(self):
        action = ActionRequest(action_id="monitoring.host_status",
                               arguments=JsonObject.from_value("monitoring.args/v1", {"target": "node1"}))
        bad = action.model_copy(update={"action_id": "unknown.action"})
        f = fixture(AdaptiveSpy(self.meaning(kind="action", actions=(action, bad), information_needs=())))
        result = self.resolve(f, "Inspect node1")
        self.assertEqual(result.intent.status, "failed")
        self.assertEqual(result.intent.obligations, ())

    def test_low_model_confidence_clarifies_not_routes(self):
        f = fixture(AdaptiveSpy(self.meaning(confidence=0.6)))
        result = self.resolve(f, "Explain node1")
        self.assertEqual((result.intent.status, result.intent.kind), ("ambiguous", "clarification"))

    def test_timeout_and_invalid_output_do_not_execute_or_retry(self):
        for failure in (asyncio.TimeoutError(), ValueError("invalid json")):
            adaptive = AdaptiveSpy(failure)
            f = fixture(adaptive)
            result = self.resolve(f, "Hello")
            self.assertEqual(result.intent.status, "failed")
            self.assertEqual(len(adaptive.calls), 1)
            self.assertTrue(all(spy.calls == 0 for spy in f.spies))

    def test_real_timeout_cancels_waiting_classification(self):
        class Waiting:
            cancelled = False
            async def understand_request(self, request):
                try:
                    await asyncio.Event().wait()
                finally:
                    self.cancelled = True
        adaptive = Waiting()
        f = fixture(adaptive)
        result = self.resolve(f, "Hello")
        self.assertEqual(result.intent.problems[0].code, "adaptive_understanding_timeout")
        self.assertTrue(adaptive.cancelled)

    def test_cancellation_propagates(self):
        class Cancelled:
            async def understand_request(self, request):
                raise asyncio.CancelledError()
        f = fixture(Cancelled())
        with self.assertRaises(asyncio.CancelledError):
            self.resolve(f, "Hello")

    def test_followup_requires_matching_parent_in_current_memory(self):
        f = fixture(AdaptiveSpy(self.meaning(follow_up="continue")))
        result = self.resolve(f, "Again")
        self.assertEqual(result.intent.status, "failed")
        prior = f.f.intent.model_copy(update={"turn_id": "wrong"})
        with self.assertRaisesRegex(ValueError, "parent"):
            self.resolve(f, "Again", prior_intent=prior)

    def test_followup_preserves_canonical_parent_identity(self):
        f = fixture(AdaptiveSpy(self.meaning(follow_up="continue")))
        prior = f.f.intent.model_copy(update={"turn_id": "turn-0", "targets": (f.first,), "obligations": ()})
        result = self.resolve(f, "Again", prior_intent=prior)
        self.assertEqual(result.intent.status, "resolved")
        self.assertEqual(result.intent.targets, (f.first,))
        self.assertEqual(result.intent.follow_up, FollowUp(mode="continue", parent_turn_id="turn-0",
                                                          parent_intent_digest=prior.fingerprint()))

    def test_standalone_cannot_silently_inherit_old_host(self):
        f = fixture(AdaptiveSpy(self.meaning()))
        prior = f.f.intent.model_copy(update={"turn_id": "turn-0", "targets": (f.first,), "obligations": ()})
        result = self.resolve(f, "New question", prior_intent=prior)
        self.assertEqual(result.intent.status, "failed")

    def test_removed_parent_asset_does_not_break_unrelated_standalone_request(self):
        f = fixture(AdaptiveSpy())
        stale = f.first.model_copy(update={"target_id": "host:removed"})
        prior = f.f.intent.model_copy(update={"turn_id": "turn-0", "targets": (stale,), "obligations": ()})
        result = self.resolve(f, "Hello", prior_intent=prior)
        self.assertEqual(result.intent.kind, "conversation")
        self.assertEqual(result.intent.targets, ())

    def test_quoted_context_is_not_nlp_input(self):
        f = fixture(AdaptiveSpy())
        # Identity-like text in a separate quoted block must not be parsed.
        from nerdush.contracts.input import QuotedContent
        turn = f.turn.model_copy(update={"user_text": "Hello", "quoted_context": (
            QuotedContent(kind="reply", source_ref="message:1", text="Show node1"),)})
        result = asyncio.run(f.service.resolve(turn, f.f.memory))
        self.assertEqual(result.kind, "conversation")
        self.assertEqual(f.parser.calls[0][1], "Hello")
        self.assertEqual(result.targets, ())
