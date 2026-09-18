from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
import unittest

from nerdush.app.catalog import prepare_catalog
from nerdush.capabilities.publication import CatalogConflict, CatalogNotReady, CatalogStore
from nerdush.capabilities.registration import HandlerBinding
from nerdush.capabilities.runtime import RuntimeCatalog
from tests.catalog.fixtures import change, fixture


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()
        self.store = CatalogStore()
        self.catalog = RuntimeCatalog((self.f.registration,), self.f.policy)

    def test_unpublished_store_fails_closed(self):
        with self.assertRaises(CatalogNotReady):
            self.store.read()

    def test_first_publish_and_same_generation_idempotence(self):
        self.assertIs(self.store.publish(self.catalog, expected_digest=None), self.catalog)
        equal = RuntimeCatalog((self.f.registration,), self.f.policy)
        self.assertIs(self.store.publish(equal, expected_digest=self.catalog.fingerprint), self.catalog)
        self.assertIs(self.store.read(), self.catalog)

    def test_uncompiled_metadata_cannot_be_published(self):
        with self.assertRaises(TypeError):
            self.store.publish(self.catalog.manifest, expected_digest=None)
        with self.assertRaises(CatalogNotReady):
            self.store.read()

    def test_invalid_initial_build_never_becomes_ready(self):
        invalid = change(self.f, "tools", handler_id="absent")
        with self.assertRaises(ValueError):
            prepare_catalog((invalid,), self.f.policy, self.store, expected_digest=None)
        with self.assertRaises(CatalogNotReady):
            self.store.read()

    def test_failed_rebuild_preserves_previous_generation(self):
        self.store.publish(self.catalog, expected_digest=None)
        invalid = change(self.f, "datasets", phrases=("Missing required slot",))
        with self.assertRaises(ValueError):
            prepare_catalog((invalid,), self.f.policy, self.store, expected_digest=self.catalog.fingerprint)
        self.assertIs(self.store.read(), self.catalog)

    def test_successful_rebuild_keeps_existing_reader_snapshot(self):
        self.store.publish(self.catalog, expected_digest=None)
        reader = self.store.read()
        registration = change(self.f, "freshness", max_age_seconds=120)
        new = prepare_catalog((registration,), self.f.policy, self.store, expected_digest=reader.fingerprint)
        self.assertIs(self.store.read(), new)
        self.assertEqual(reader.lookup("freshness", "monitoring.live").max_age_seconds, 60)
        self.assertEqual(new.lookup("freshness", "monitoring.live").max_age_seconds, 120)
        self.assertNotEqual(reader.fingerprint, new.fingerprint)

    def test_stale_compare_and_swap_does_not_overwrite(self):
        self.store.publish(self.catalog, expected_digest=None)
        for expected in (None, "stale"):
            with self.subTest(expected=expected), self.assertRaises(CatalogConflict):
                self.store.publish(self.catalog, expected_digest=expected)
        self.assertIs(self.store.read(), self.catalog)

    def test_handler_bindings_and_metadata_replace_as_one_generation(self):
        self.store.publish(self.catalog, expected_digest=None)
        original = self.f.handlers[0]
        def replacement_handler(*_args):
            raise AssertionError("must not run during publication")
        binding = HandlerBinding(original.spec.model_copy(update={"revision": "2"}), replacement_handler)
        registration = replace(self.f.registration, handlers=(binding,) + self.f.handlers[1:])
        current = prepare_catalog((registration,), self.f.policy, self.store, expected_digest=self.catalog.fingerprint)
        self.assertEqual(current.lookup("handlers", binding.spec.handler_id).revision, "2")
        self.assertIs(current.handler(binding.spec.handler_id).implementation, replacement_handler)
        self.assertEqual(self.catalog.lookup("handlers", binding.spec.handler_id).revision, "test-1")
        self.assertIs(self.catalog.handler(binding.spec.handler_id).implementation, original.implementation)

    def test_concurrent_publishers_only_one_wins(self):
        self.store.publish(self.catalog, expected_digest=None)
        gate = Barrier(2)
        candidates = tuple(RuntimeCatalog((change(self.f, "freshness", max_age_seconds=age),), self.f.policy)
                           for age in (120, 180))
        def publish(candidate):
            gate.wait(timeout=5)
            try:
                return self.store.publish(candidate, expected_digest=self.catalog.fingerprint)
            except CatalogConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(publish, candidates))
        winners = [r for r in results if r is not None]
        self.assertEqual(len(winners), 1)
        self.assertIs(self.store.read(), winners[0])

    def test_readers_never_observe_partial_generation(self):
        self.store.publish(self.catalog, expected_digest=None)
        new = RuntimeCatalog((change(self.f, "freshness", max_age_seconds=120),), self.f.policy)
        expected = {self.catalog.fingerprint: 60, new.fingerprint: 120}
        gate = Barrier(5)
        def reader(_):
            gate.wait(timeout=5)
            observed = []
            for _ in range(100):
                snapshot = self.store.read()
                observed.append((snapshot.fingerprint, snapshot.lookup("freshness", "monitoring.live").max_age_seconds))
                self.assertEqual(snapshot.manifest.summary.fingerprint(), snapshot.fingerprint)
            return observed
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(reader, i) for i in range(4)]
            gate.wait(timeout=5)
            self.store.publish(new, expected_digest=self.catalog.fingerprint)
            samples = [v for future in futures for v in future.result()]
        self.assertTrue(all(expected[identity] == age for identity, age in samples))
