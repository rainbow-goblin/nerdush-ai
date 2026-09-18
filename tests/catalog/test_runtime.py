from dataclasses import FrozenInstanceError, replace
import unittest

from nerdush.capabilities.registration import CapabilityRegistration, HandlerBinding, SchemaBinding
from nerdush.capabilities.runtime import RuntimeCatalog
from nerdush.contracts.base import FrozenValue
from nerdush.contracts.catalog_resources import CapabilityResources
from tests.catalog.fixtures import change, fixture


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()
        self.catalog = RuntimeCatalog((self.f.registration,), self.f.policy)

    def build(self, registration=None, policy=None):
        return RuntimeCatalog((registration or self.f.registration,), policy or self.f.policy)

    def test_model_visibility_does_not_remove_internal_resources(self):
        catalog = self.catalog
        visible = catalog.visible_tools("evidence_query", frozenset({"monitoring.read"}))
        self.assertEqual([t.tool_id for t in visible], [self.f.inspect.tool_id])
        self.assertEqual(catalog.lookup("tools", self.f.collect.tool_id), self.f.collect)
        self.assertEqual(catalog.collectors_for(self.f.path.path_id), (self.f.collector,))
        self.assertEqual(catalog.required_permissions("tools", self.f.inspect.tool_id), frozenset({"monitoring.read"}))

    def test_model_surface_requires_grants_and_appropriate_engine(self):
        self.assertEqual(self.catalog.visible_tools("evidence_query", frozenset()), ())
        for engine in ("conversation", "clarification", "provenance", "action"):
            self.assertEqual(self.catalog.visible_tools(engine, frozenset({"monitoring.read"})), ())
        with self.assertRaises(TypeError):
            self.catalog.visible_tools("evidence_query", {"monitoring.read"})

    def test_permission_closure_includes_action_collectors_and_retrieval(self):
        self.assertEqual(self.catalog.required_permissions("actions", self.f.action.action_id),
                         frozenset({"monitoring.read"}))
        self.assertEqual(self.catalog.required_permissions("rag_collections", self.f.rag.collection_id),
                         frozenset({"monitoring.knowledge"}))
        self.assertEqual(self.catalog.required_permissions("functions", self.f.render.function_id), frozenset())
        with self.assertRaises(ValueError):
            self.catalog.required_permissions("data_paths", self.f.path.path_id)

    def test_catalog_metadata_indexes_and_bindings_are_immutable(self):
        with self.assertRaises(FrozenInstanceError):
            self.catalog.manifest = self.catalog.manifest
        with self.assertRaises(ValueError):
            self.catalog.manifest.policy.code_revision = "changed"
        with self.assertRaises(TypeError):
            self.catalog._indexes["tools"][self.f.collect.tool_id] = self.f.inspect
        with self.assertRaises(TypeError):
            self.catalog._indexes["tools"] = {}
        with self.assertRaises(FrozenInstanceError):
            self.catalog.handler(self.f.specs[0].handler_id).implementation = lambda: None
        detached = self.catalog.lookup("schemas", "monitoring.args/v1").document.unpack()
        detached["properties"].clear()
        self.assertIn("target", self.catalog.lookup("schemas", "monitoring.args/v1").document.unpack()["properties"])

    def test_planning_projection_cannot_be_replaced_or_forged(self):
        manifest = self.catalog.manifest
        with self.assertRaises(ValueError):
            manifest.model_copy(update={"summary": manifest.summary.model_copy(update={"revision": "unbound"})})
        with self.assertRaises(ValueError):
            manifest.model_copy(update={"resources": ()})

    def test_resource_registration_order_is_not_a_cache_input(self):
        f = self.f
        resources = f.resources.model_copy(update={name: tuple(reversed(getattr(f.resources, name)))
            for name in ("tools", "functions", "permissions", "freshness", "datasets")})
        reordered = replace(f.registration, resources=resources, schemas=f.schemas[::-1], handlers=f.handlers[::-1])
        self.assertEqual(self.build(reordered).fingerprint, self.catalog.fingerprint)
        extra = CapabilityRegistration(CapabilityResources(capability_id="extra", revision="1", engines=("conversation",)))
        self.assertEqual(RuntimeCatalog((extra, f.registration), f.policy).fingerprint,
                         RuntimeCatalog((f.registration, extra), f.policy).fingerprint)

    def test_schema_policy_dataset_action_and_visibility_changes_invalidate_catalog(self):
        changes = (
            change(self.f, "freshness", max_age_seconds=120),
            change(self.f, "retries", max_backoff_ms=2000),
            change(self.f, "permissions", description="Changed access contract"),
            change(self.f, "datasets", phrases=("Inspect {target}",)),
            change(self.f, "actions", description="Changed deterministic report"),
            change(self.f, "tools", model_visible=False, model_engines=()),
            change(self.f, "rag_collections", authority="historical_record"),
        )
        for value in changes:
            with self.subTest(value=value.resources):
                self.assertNotEqual(self.build(value).fingerprint, self.catalog.fingerprint)
        for field in ("code_revision", "linguistic_revision"):
            self.assertNotEqual(self.build(policy=self.f.policy.model_copy(update={field: "new"})).fingerprint,
                                self.catalog.fingerprint)
        class OptionalHost(FrozenValue):
            target: str
            optional: str = ""
        schemas = (SchemaBinding("monitoring.args/v1", OptionalHost),) + self.f.schemas[1:]
        self.assertNotEqual(self.build(replace(self.f.registration, schemas=schemas)).fingerprint,
                            self.catalog.fingerprint)

    def test_handler_revision_invalidates_planning_identity(self):
        h = self.f.handlers[0]
        changed = HandlerBinding(h.spec.model_copy(update={"revision": "2"}), h.implementation)
        generation = self.build(replace(self.f.registration, handlers=(changed,) + self.f.handlers[1:]))
        self.assertNotEqual(generation.fingerprint, self.catalog.fingerprint)
        # Handler revisions do not change UD inputs. The full catalog still changes.
        self.assertEqual(generation.manifest.summary.nlp_catalog_digest,
                         self.catalog.manifest.summary.nlp_catalog_digest)

    def test_nlp_digest_tracks_linguistic_inputs(self):
        for generation in (self.build(change(self.f, "datasets", phrases=("Inspect {target}",))),
                           self.build(policy=self.f.policy.model_copy(update={"linguistic_revision": "new"})),
                           self.build(change(self.f, "freshness", max_age_seconds=120))):
            self.assertNotEqual(generation.manifest.summary.nlp_catalog_digest,
                                self.catalog.manifest.summary.nlp_catalog_digest)

    def test_alternate_provider_requires_no_edit_to_base_capability(self):
        f = self.f
        base = f.registration.declaration().canonical_json()
        handler = f.specs[0].model_copy(update={"handler_id": "extension.collect_handler"})
        tool = f.collect.model_copy(update={"tool_id": "extension.collect", "handler_id": handler.handler_id})
        collector = f.collector.model_copy(update={"collector_id": "extension.collector", "tool_id": tool.tool_id})
        extension = CapabilityRegistration(CapabilityResources(capability_id="extension", revision="1",
            engines=("evidence_query",), requires=("monitoring",), tools=(tool,), collectors=(collector,)),
            handlers=(HandlerBinding(handler, f.spies[0]),))
        runtime = RuntimeCatalog((f.registration, extension), f.policy)
        self.assertEqual(f.registration.declaration().canonical_json(), base)
        self.assertEqual([c.collector_id for c in runtime.collectors_for(f.path.path_id)],
                         ["extension.collector", "monitoring.state_collector"])
        self.assertEqual(len(runtime.visible_tools("evidence_query", frozenset({"monitoring.read"}))), 1)
        self.assertTrue(all(spy.calls == 0 for spy in f.spies))
        with self.assertRaises(KeyError):
            runtime.collectors_for("missing")

    def test_nested_action_permission_closure(self):
        f = self.f
        step = f.steps[0].model_copy(update={"kind": "action", "binding_id": f.action.action_id})
        outer = f.action.model_copy(update={"action_id": "outer", "steps": (step,), "result_step": "collect",
                                           "nlp_enabled": False})
        runtime = self.build(replace(f.registration, resources=f.resources.model_copy(update={"actions": (f.action, outer)})))
        self.assertEqual(runtime.required_permissions("actions", "outer"), frozenset({"monitoring.read"}))
