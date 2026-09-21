import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch
import unittest

from nerdush.app.understanding import prepare_understanding
from nerdush.app.configuration import read_configuration
from nerdush.nlp import linguistic_backend
from nerdush.nlp.stanza import StanzaPool
from tests.understanding.fixtures import settings, fixture


class StartupTests(unittest.TestCase):
    def test_real_model_gate_cli_imports_with_exact_ci_module_invocation(self):
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run([sys.executable, "-m", "scripts.check_v2_nlp", "--help"],
            cwd=root, env={**os.environ, "PYTHONPATH": "sources"}, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--config", result.stdout)

    def test_checked_in_settings_keep_five_languages_reviewed_overrides_and_4_1_policy(self):
        root = Path(__file__).resolve().parents[2]
        config = read_configuration(root / "sources/config.yml").linguistics
        self.assertEqual((config.torch_threads, config.torch_interop_threads), (4, 1))
        self.assertEqual({m.language for m in config.languages}, {"en", "es", "he", "pt", "ru"})
        russian = next(m for m in config.languages if m.language == "ru")
        self.assertNotIn("mwt", russian.processors.split(","))
        self.assertEqual(next(o.lemma for o in russian.lemma_overrides if o.surface == "покажи"), "показать")

    def test_unprepared_pool_rejects_requests_without_lazy_load(self):
        pool = StanzaPool(settings(), Path("/not-a-real-model-directory"))
        with self.assertRaisesRegex(RuntimeError, "not_ready"):
            pool.parse("en", "Hello")
        self.assertFalse(pool.ready)

    def models(self, directory):
        root = Path(directory)
        (root / "resources.json").write_text("{}", encoding="utf-8")
        (root / "model.pt").write_bytes(b"synthetic model bytes")
        return root

    def test_prepare_is_idempotent_concurrent_and_keeps_warm_pipelines(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = StanzaPool(settings(), self.models(directory))
            make_backend = Mock(side_effect=lambda *args, **kwargs: Mock(analyze=Mock(return_value="analysis")))
            with patch.dict("sys.modules", {"stanza": SimpleNamespace(__version__="1.14.0")}), \
                 patch("nerdush.nlp.stanza.StanzaBackend", make_backend):
                with ThreadPoolExecutor(max_workers=3) as executor:
                    list(executor.map(lambda _: pool.prepare(), range(3)))
                self.assertEqual(make_backend.call_count, 5)
                identities = {k: id(v) for k, v in pool._backends.items()}
                self.assertEqual(pool.parse("en", "Show node1"), "analysis")
                self.assertEqual(pool.parse("en", "Show node2"), "analysis")
                pool.prepare()
                self.assertEqual(identities, {k: id(v) for k, v in pool._backends.items()})
                self.assertEqual(pool._backends["en"].analyze.call_count, 3)

    def test_failed_warmup_never_publishes_partial_ready_pool(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = StanzaPool(settings(), self.models(directory))
            make_backend = Mock(side_effect=[Mock(analyze=Mock()), RuntimeError("missing processor")])
            with patch.dict("sys.modules", {"stanza": SimpleNamespace(__version__="1.14.0")}), \
                 patch("nerdush.nlp.stanza.StanzaBackend", make_backend), \
                 self.assertRaisesRegex(RuntimeError, "missing processor"):
                pool.prepare()
            self.assertFalse(pool.ready)
            self.assertEqual(pool._backends, {})

    def test_model_bytes_change_parser_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.models(directory)
            with patch.dict("sys.modules", {"stanza": SimpleNamespace(__version__="1.14.0")}), \
                 patch("nerdush.nlp.stanza.StanzaBackend", side_effect=lambda *args, **kwargs: Mock()):
                first = StanzaPool(settings(), root)
                first.prepare()
                (root / "model.pt").write_bytes(b"changed synthetic model")
                second = StanzaPool(settings(), root)
                second.prepare()
                self.assertNotEqual(first.revision, second.revision)

    def test_wrong_stanza_version_and_missing_models_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = StanzaPool(settings(), Path(directory))
            with patch.dict("sys.modules", {"stanza": SimpleNamespace(__version__="wrong")}), \
                 self.assertRaisesRegex(RuntimeError, "version_mismatch"):
                pool.prepare()
            with patch.dict("sys.modules", {"stanza": SimpleNamespace(__version__="1.14.0")}), \
                 self.assertRaisesRegex(RuntimeError, "not_provisioned"):
                pool.prepare()

    def test_process_global_torch_policy_is_applied_once_and_conflicts_rejected(self):
        torch = SimpleNamespace(set_num_threads=Mock(), set_num_interop_threads=Mock())
        with patch.object(linguistic_backend, "_TORCH_THREAD_CONFIG", None), patch.dict("sys.modules", {"torch": torch}):
            linguistic_backend.configure_stanza_torch_threads(4, 1)
            linguistic_backend.configure_stanza_torch_threads(4, 1)
            self.assertEqual(torch.set_num_threads.call_count, 1)
            self.assertEqual(torch.set_num_interop_threads.call_count, 1)
            with self.assertRaisesRegex(RuntimeError, "already"):
                linguistic_backend.configure_stanza_torch_threads(12, 1)
            for values in ((0, 1), (4, 0)):
                with self.assertRaises(ValueError):
                    linguistic_backend.configure_stanza_torch_threads(*values)

    def test_late_torch_configuration_fails_instead_of_silently_continuing(self):
        torch = SimpleNamespace(set_num_threads=Mock(), set_num_interop_threads=Mock(side_effect=RuntimeError("late")))
        with patch.object(linguistic_backend, "_TORCH_THREAD_CONFIG", None), patch.dict("sys.modules", {"torch": torch}):
            with self.assertRaisesRegex(RuntimeError, "before"):
                linguistic_backend.configure_stanza_torch_threads(4, 1)
            self.assertIsNone(linguistic_backend._TORCH_THREAD_CONFIG)

    def test_startup_prepares_compiles_and_builds_matchers_before_returning_service(self):
        f = fixture()
        with tempfile.TemporaryDirectory() as directory, patch("nerdush.app.understanding.StanzaPool", return_value=f.parser):
            service = asyncio.run(prepare_understanding(f.catalog, f.config, Path(directory),
                Path(directory) / "compiled.json", lambda scope: f.snapshot))
            self.assertEqual(set(service._matchers), set(f.parser.languages))
            self.assertEqual(asyncio.run(service.resolve(f.turn, f.f.memory)).kind, "action")
            self.assertTrue(all(s.calls == 0 for s in f.spies))

    def test_second_startup_uses_verified_compiled_catalog_without_recompiling(self):
        f = fixture()
        with tempfile.TemporaryDirectory() as directory, patch(
                "nerdush.app.understanding.StanzaPool", return_value=f.parser):
            cache = Path(directory) / "compiled.json"
            asyncio.run(prepare_understanding(f.catalog, f.config, Path(directory),
                cache, lambda scope: f.snapshot))
            self.assertTrue(f.parser.calls)
            f.parser.calls.clear()
            asyncio.run(prepare_understanding(f.catalog, f.config, Path(directory),
                cache, lambda scope: f.snapshot))
            self.assertEqual(f.parser.calls, [])

    def test_startup_rejects_catalog_policy_mismatch(self):
        f = fixture()
        with self.assertRaisesRegex(ValueError, "policy_mismatch"):
            asyncio.run(prepare_understanding(f.catalog, f.config.model_copy(update={"revision": "different"}),
                Path("/unused"), Path("/unused"), lambda scope: f.snapshot))
