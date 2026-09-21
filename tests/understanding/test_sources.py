import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from nerdush.nlp.catalog import compile_catalog

from tests.understanding.fixtures import FakeParser, settings
from tests.understanding.real_corpus import corpus_catalog

ROOT = Path(__file__).resolve().parents[2]


class NlpSourceTests(TestCase):
    def test_restored_tree_is_the_complete_runtime_source(self):
        catalog = corpus_catalog(settings())
        resources = catalog.manifest.resources[0]
        action_datasets = tuple(item for item in resources.datasets
                                if item.kind == "action")
        evidence_datasets = tuple(item for item in resources.datasets
                                  if item.kind == "evidence")
        self.assertEqual(len(action_datasets), 30)
        self.assertEqual(len(evidence_datasets), 5)
        self.assertEqual(sum(len(item.phrases) for item in action_datasets), 1908)
        self.assertTrue(all(item.source_digest for item in resources.datasets))
        policies = tuple(policy for item in action_datasets
                         for policy in item.phrase_policies)
        self.assertEqual(len(policies), 1908)
        self.assertEqual(sum(policy.allow_short_anchor for policy in policies), 12)
        self.assertTrue(all(policy.match_scope == "full_utterance"
                            for policy in policies if policy.allow_short_anchor))
        self.assertEqual(
            {action.action_id for action in resources.actions if action.nlp_enabled},
            {"monitoring.compare_hosts", "monitoring.fleet_resources",
             "monitoring.host_group_report", "monitoring.host_logs_today",
             "monitoring.host_status", "monitoring.monitoring_summary"},
        )
        self.assertFalse(tuple((ROOT / "resources").glob("*-nlp.json")))

    def test_every_restored_phrase_compiles_with_its_reviewed_scope(self):
        catalog = corpus_catalog(settings())
        compiled = compile_catalog(catalog.manifest, FakeParser())
        scopes = [rule.grammar_frame.unpack()["match_scope"]
                  for rule in compiled.rules]
        self.assertEqual(len(compiled.rules), 1918)
        self.assertEqual(scopes.count("full_clause"), 0)
        self.assertEqual(scopes.count("full_utterance"), 1908)
        self.assertEqual(scopes.count("evidence"), 10)

    def test_standalone_small_talk_is_not_registered_as_monitoring_action(self):
        catalog = corpus_catalog(settings())
        resources = catalog.manifest.resources[0]
        datasets = {item.language: item for item in resources.datasets
                    if item.action_id == "monitoring.monitoring_summary"}
        ambiguous = {
            "en": {"What's up?", "How are we doing?"},
            "es": {"¿Qué tal?", "¿Cómo estamos?"},
            "he": {"מה קורה?", "איך אנחנו?"},
            "pt": {"E aí?", "Como estamos?"},
            "ru": {"Как дела?", "Что нового?"},
        }
        for language, phrases in ambiguous.items():
            with self.subTest(language=language):
                self.assertTrue(phrases.isdisjoint(datasets[language].phrases))

    def test_missing_translation_fails_closed(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "nlp"
            shutil.copytree(ROOT / "resources/nlp", source)
            (source / "datasets/es/host_status.yml").unlink()
            runtime = {
                "nlp_actions_directory": source / "actions",
                "nlp_datasets_directory": source / "datasets",
                "nlp_evidence_directory": source / "evidence",
                "nlp_tool_catalog_file": source / "tool-catalog.v1.yml",
            }
            with self.assertRaisesRegex(ValueError,
                                        "nlp_dataset_action_set_mismatch:es"):
                corpus_catalog(settings(), runtime)

    def test_duplicate_yaml_key_fails_closed(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "nlp"
            shutil.copytree(ROOT / "resources/nlp", source)
            path = source / "actions/host_status.yml"
            path.write_text(path.read_text(encoding="utf-8") +
                            "action_id: host_status\n", encoding="utf-8")
            runtime = {
                "nlp_actions_directory": source / "actions",
                "nlp_datasets_directory": source / "datasets",
                "nlp_evidence_directory": source / "evidence",
                "nlp_tool_catalog_file": source / "tool-catalog.v1.yml",
            }
            with self.assertRaisesRegex(ValueError, "duplicate_nlp_source_key"):
                corpus_catalog(settings(), runtime)
