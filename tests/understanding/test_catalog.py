import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from nerdush.contracts.base import canonical_json
from nerdush.nlp.catalog import compile_catalog, ensure_catalog, verify_catalog
from nerdush.nlp.entities import EntityIndex, normalized
from nerdush.nlp.grammar_frames import GrammarFrameMatcher

from tests.understanding.fixtures import LANGUAGES, FakeParser, fixture, runtime


class CompilationTests(unittest.TestCase):
    def test_identity_slot_cannot_consume_extra_words_or_disguise_text_as_entity(self):
        from nerdush.contracts.understanding import SlotSemantics
        for values in ({"kind": "asset_ref", "max_tokens": 3},
                       {"kind": "text", "entity_type": "host"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                SlotSemantics(**values)

    def setUp(self):
        self.catalog, _ = runtime()
        self.parser = FakeParser()

    def test_every_registered_source_is_compiled_once_and_self_matches_in_five_languages(self):
        compiled = compile_catalog(self.catalog.manifest, self.parser)
        self.assertEqual(set(compiled.languages), set(LANGUAGES))
        expected = sum(len(dataset.phrases) for resource in self.catalog.manifest.resources
                       for dataset in resource.datasets)
        self.assertEqual(len(compiled.rules), expected)
        self.assertEqual(len(self.parser.calls), expected)
        for rule in compiled.rules:
            frame = rule.grammar_frame.unpack()
            tokens = self.parser.parse(rule.language, rule.protected_text).tokens
            fixed = {str(n["slot"]): {i: token.text for i, token in enumerate(tokens)
                                    if i == n["source_token_index"]}
                     for n in frame["nodes"] if n.get("kind") == "slot"}
            self.assertTrue(GrammarFrameMatcher({rule.rule_id: frame}, expected_schema=frame["schema"])(
                tokens, fixed_slots=fixed, require_fixed_asset_slots=True), rule.rule_id)

    def test_cache_hit_performs_no_compilation_parses(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "compiled.json"
            first = ensure_catalog(self.catalog.manifest, self.parser, path)
            self.parser.calls.clear()
            second = ensure_catalog(self.catalog.manifest, self.parser, path)
            self.assertFalse(first.cache_hit)
            self.assertTrue(second.cache_hit)
            self.assertEqual(first.catalog, second.catalog)
            self.assertEqual(self.parser.calls, [])

    def test_corrupt_cache_and_changed_parser_recompile(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "compiled.json"
            first = ensure_catalog(self.catalog.manifest, self.parser, path)
            path.write_text('{"catalog":', encoding="utf-8")
            self.assertFalse(ensure_catalog(self.catalog.manifest, self.parser, path).cache_hit)
            self.parser.revision = "test-model-2"
            second = ensure_catalog(self.catalog.manifest, self.parser, path)
            self.assertFalse(second.cache_hit)
            self.assertNotEqual(first.catalog.input_fingerprint, second.catalog.input_fingerprint)

    def test_missing_rule_cannot_be_accepted_from_cache_even_with_recomputed_checksum(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "compiled.json"
            compiled = ensure_catalog(self.catalog.manifest, self.parser, path).catalog
            incomplete = compiled.model_copy(update={"rules": compiled.rules[:-1]})
            path.write_text(canonical_json({"catalog": incomplete.model_dump(mode="json"),
                                            "checksum": incomplete.fingerprint()}), encoding="utf-8")
            status = ensure_catalog(self.catalog.manifest, self.parser, path)
            self.assertFalse(status.cache_hit)
            self.assertEqual(status.catalog, compiled)

    def test_failed_rebuild_preserves_previous_complete_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "compiled.json"
            ensure_catalog(self.catalog.manifest, self.parser, path)
            before = path.read_bytes()
            self.parser.revision = "changed-model"
            self.parser.parse = lambda *args: (_ for _ in ()).throw(ValueError("failed parse"))
            with self.assertRaisesRegex(ValueError, "failed parse"):
                ensure_catalog(self.catalog.manifest, self.parser, path)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(len(list(path.parent.iterdir())), 1)

    def test_not_ready_parser_and_wrong_language_set_are_rejected(self):
        self.parser.ready = False
        with self.assertRaisesRegex(RuntimeError, "not_ready"):
            compile_catalog(self.catalog.manifest, self.parser)
        self.parser.ready = True
        self.parser.languages = ("en",)
        with self.assertRaisesRegex(ValueError, "languages_mismatch"):
            compile_catalog(self.catalog.manifest, self.parser)

    def test_dataset_change_invalidates_compiled_fingerprint(self):
        from nerdush.contracts.runtime_catalog import planning_snapshot
        manifest = self.catalog.manifest
        compiled = compile_catalog(manifest, self.parser)
        resources = manifest.resources[0]
        datasets = list(resources.datasets)
        datasets[0] = datasets[0].model_copy(update={"phrases": datasets[0].phrases + ("Another {first} {second}",)})
        changed = (resources.model_copy(update={"datasets": tuple(datasets)}),)
        manifest = manifest.model_copy(update={"resources": changed, "summary": planning_snapshot(changed, manifest.policy)})
        with self.assertRaisesRegex(ValueError, "input_mismatch"):
            verify_catalog(compiled, manifest, self.parser)

    def test_asset_slots_cannot_match_unverified_tokens(self):
        compiled = compile_catalog(self.catalog.manifest, self.parser)
        rule = next(r for r in compiled.rules if r.dataset_id == "monitoring.host_status:en")
        matcher = GrammarFrameMatcher({rule.rule_id: rule.grammar_frame.unpack()},
                                      expected_schema="nerdush-ud-grammar-frame/v5")
        diagnostics = {}
        self.assertEqual(matcher(self.parser.parse("en", "Show unknown").tokens,
                                 require_fixed_asset_slots=True, diagnostics=diagnostics), [])
        self.assertEqual(diagnostics["rule_reasons"][rule.rule_id], "asset_not_verified")

    def test_evidence_matching_requires_ud_relations_not_raw_word_bag(self):
        from nerdush.nlp.grammar_frames import build_grammar_frame_v5
        from nerdush.nlp.linguistic_backend import AnalyzedToken
        tokens = (AnalyzedToken(text="memory", lemma="memory", upos="NOUN", deprel="compound", head=2),
                  AnalyzedToken(text="usage", lemma="usage", upos="NOUN", deprel="root", head=0))
        frame = build_grammar_frame_v5("en", tokens, marker_to_slot={}, slot_definitions={}, match_scope="evidence")
        frame["reject_unmatched_predicates"] = False
        matcher = GrammarFrameMatcher({"memory": frame}, expected_schema=frame["schema"])
        self.assertTrue(matcher(tokens))
        unrelated = (replace(tokens[0], head=0, deprel="root"),
                     replace(tokens[1], head=1, deprel="conj"))
        self.assertEqual(matcher(unrelated), [])

    def test_evidence_does_not_join_tokens_across_sentences(self):
        from nerdush.nlp.grammar_frames import build_grammar_frame_v5
        from nerdush.nlp.linguistic_backend import AnalyzedToken
        tokens = (AnalyzedToken(text="memory", lemma="memory", upos="NOUN", deprel="compound", head=2),
                  AnalyzedToken(text="usage", lemma="usage", upos="NOUN", deprel="root", head=0))
        frame = build_grammar_frame_v5("en", tokens, marker_to_slot={}, slot_definitions={}, match_scope="evidence")
        frame["reject_unmatched_predicates"] = False
        matcher = GrammarFrameMatcher({"memory": frame}, expected_schema=frame["schema"])
        self.assertEqual(matcher((replace(tokens[0], head=0, deprel="root"),
                                 replace(tokens[1], sentence=2))), [])


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()
        self.index = EntityIndex(self.f.snapshot)

    def test_exact_bounded_aliases_not_arbitrary_substrings(self):
        self.assertFalse(self.index.prepare("node11 node1.example mynode1", "en").mentions)
        self.assertEqual(len(self.index.prepare("Show NODE1", "en").mentions), 1)

    def test_sentence_final_dot_does_not_hide_an_exact_identity(self):
        self.assertEqual(self.index.prepare("Show node1.", "en").text, "Show srv001.")
        self.assertFalse(self.index.prepare("Show node1.example.", "en").mentions)

    def test_multiple_mentions_use_distinct_stable_markers(self):
        prepared = self.index.prepare("Compare node2 node1", "en")
        self.assertEqual(prepared.text, "Compare srv001 srv002")
        self.assertEqual([m.candidates[0].target_id for m in prepared.mentions], ["host:B", "host:A"])

    def test_hebrew_and_bidi_normalization_matches_parser(self):
        text = "\u2067הַצֵג node1\u2069"
        prepared = self.index.prepare(text, "he")
        self.assertEqual(prepared.text, "הצג srv001")
        self.assertEqual(normalized(text, "he"), "הצג node1")

    def test_unknown_canonical_id_is_not_resolved(self):
        with self.assertRaises(ValueError):
            self.index.target("host:missing")
