from dataclasses import replace
import unittest

from nerdush.capabilities.compiler import CatalogError, RESOURCE_IDS, _has_path, compile_manifest
from nerdush.capabilities.registration import CapabilityRegistration, HandlerBinding
from nerdush.contracts.catalog_resources import ActionArgument, CapabilityResources
from tests.catalog.fixtures import change, fixture


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()

    def reject(self, registration, code, policy=None):
        with self.assertRaises(CatalogError) as caught:
            compile_manifest((registration,), policy or self.f.policy)
        self.assertEqual(caught.exception.code, code)
        self.assertTrue(caught.exception.location)
        self.assertTrue(all(spy.calls == 0 for spy in self.f.spies))

    def resources(self, **updates):
        return replace(self.f.registration, resources=self.f.resources.model_copy(update=updates))

    def action_steps(self, steps, **updates):
        return self.resources(actions=(self.f.action.model_copy(update={"steps": steps, **updates}),))

    def test_duplicates_in_every_resource_namespace(self):
        for category in RESOURCE_IDS:
            with self.subTest(category=category):
                if category in {"schemas", "handlers"}:
                    values = getattr(self.f.registration, category)
                    candidate = replace(self.f.registration, **{category: values + values[:1]})
                else:
                    values = getattr(self.f.resources, category)
                    candidate = self.resources(**{category: values + values[:1]})
                self.reject(candidate, "duplicate_id")

    def test_unknown_resource_references(self):
        cases = (("tools", "handler_id", "missing"), ("tools", "input_schema", "missing/v1"),
                 ("tools", "output_schema", "missing/v1"), ("tools", "permission_ids", ("missing",)),
                 ("tools", "retry_policy_id", "missing"), ("tools", "internal_tools", ("missing",)),
                 ("data_types", "schema_ref", "missing/v1"), ("data_paths", "type_id", "missing"),
                 ("data_paths", "freshness_policy_id", "missing"), ("collectors", "tool_id", "missing"),
                 ("collectors", "data_paths", ("missing",)), ("functions", "handler_id", "missing"),
                 ("actions", "input_schema", "missing/v1"), ("actions", "data_paths", ("missing",)),
                 ("datasets", "action_id", "missing"), ("datasets", "data_paths", ("missing",)),
                 ("rag_collections", "handler_id", "missing"),
                 ("rag_collections", "freshness_policy_id", "missing"),
                 ("rag_collections", "retry_policy_id", "missing"),
                 ("rag_collections", "permission_ids", ("missing",)))
        for category, field, value in cases:
            with self.subTest(category=category, field=field):
                self.reject(change(self.f, category, **{field: value}), "missing_reference")

    def test_missing_capability(self):
        self.reject(self.resources(requires=("absent",)), "missing_capability")

    def test_duplicate_ids_across_different_owners_rejected(self):
        extra = CapabilityRegistration(CapabilityResources(capability_id="extension", revision="1",
            engines=("conversation",), permissions=self.f.resources.permissions[:1]))
        with self.assertRaisesRegex(CatalogError, "duplicate_id"):
            compile_manifest((self.f.registration, extra), self.f.policy)

    def test_cross_capability_reference_requires_declared_dependency(self):
        extra = CapabilityRegistration(CapabilityResources(capability_id="extension", revision="1",
            engines=("evidence_query",), data_types=(self.f.resources.data_types[0].model_copy(
                update={"type_id": "extension.state"}),)))
        with self.assertRaisesRegex(CatalogError, "undeclared_dependency"):
            compile_manifest((self.f.registration, extra), self.f.policy)
        explicit = replace(extra, resources=extra.resources.model_copy(update={"requires": ("monitoring",)}))
        compile_manifest((self.f.registration, explicit), self.f.policy)

    def test_capability_dependency_cycle(self):
        base = self.resources(requires=("extension",))
        extra = CapabilityRegistration(CapabilityResources(capability_id="extension", revision="1",
            engines=("conversation",), requires=("monitoring",)))
        with self.assertRaisesRegex(CatalogError, "dependency_cycle"):
            compile_manifest((base, extra), self.f.policy)

    def test_path_without_any_provider_rejected(self):
        self.reject(self.resources(collectors=()), "missing_provider")

    def test_hidden_collector_cannot_be_model_visible(self):
        self.reject(change(self.f, "collectors", tool_id=self.f.inspect.tool_id), "collector_visibility")

    def test_handler_signature_checked(self):
        self.reject(change(self.f, "tools", input_schema="monitoring.query/v1"), "handler_signature")
        self.reject(change(self.f, "functions", handler_id=self.f.specs[0].handler_id), "handler_signature")
        self.reject(change(self.f, "rag_collections", handler_id=self.f.specs[0].handler_id), "handler_signature")

    def test_missing_and_orphan_handler_binding(self):
        self.reject(replace(self.f.registration, handlers=self.f.handlers[1:]), "missing_reference")
        orphan = HandlerBinding(self.f.specs[0].model_copy(update={"handler_id": "orphan"}), self.f.spies[0])
        self.reject(replace(self.f.registration, handlers=self.f.handlers + (orphan,)), "orphan_handler")

    def test_permission_effect_and_retry_safety(self):
        self.reject(change(self.f, "tools", effect="mutate"), "permission_effect")
        self.reject(change(self.f, "tools", idempotent=False), "unsafe_retry")
        self.reject(change(self.f, "tools", permission_ids=("monitoring.knowledge",)), "permission_escalation")

    def test_non_idempotent_mutation_can_declare_one_attempt(self):
        f = self.f
        write = f.resources.permissions[1].model_copy(update={"permission_id": "monitoring.write", "effect": "mutate"})
        single = f.resources.retries[0].model_copy(update={"policy_id": "single", "max_attempts": 1})
        tool = f.inspect.model_copy(update={"effect": "mutate", "idempotent": False, "retry_policy_id": "single",
                                           "permission_ids": ("monitoring.read", "monitoring.write")})
        candidate = self.resources(permissions=f.resources.permissions + (write,), retries=f.resources.retries + (single,),
                                   tools=(tool, f.collect))
        manifest = compile_manifest((candidate,), f.policy)
        self.assertEqual(manifest.summary.capabilities[0].mutating_tools, (tool.tool_id,))

    def test_model_surface_cannot_target_non_executing_engines(self):
        for engine in ("conversation", "clarification", "provenance"):
            with self.subTest(engine=engine), self.assertRaises(ValueError):
                self.f.inspect.model_copy(update={"model_engines": (engine,)})

    def test_model_surface_is_subset_of_owner_engines(self):
        self.reject(self.resources(engines=("action",)), "model_visibility")

    def test_tool_dependency_cycle(self):
        self.reject(change(self.f, "tools", index=1, internal_tools=(self.f.inspect.tool_id,)), "dependency_cycle")

    def test_rag_cannot_use_mutation_permissions(self):
        self.reject(change(self.f, "permissions", index=1, effect="mutate"), "rag_permission")
        with self.assertRaises(ValueError):
            self.f.rag.model_copy(update={"trust": "instructions"})

    def test_action_requires_owning_engine(self):
        self.reject(self.resources(engines=("evidence_query", "investigation", "consultation")), "action_engine")

    def test_unknown_action_step_binding_and_wrong_function_kind(self):
        self.reject(self.action_steps((self.f.steps[0].model_copy(update={"binding_id": "absent"}),)
                                     + self.f.steps[1:]), "missing_reference")
        self.reject(self.action_steps((self.f.steps[0], self.f.steps[1].model_copy(update={"kind": "renderer"}),
                                      self.f.steps[2])), "function_kind")

    def test_unknown_or_missing_action_arguments(self):
        for arguments in ((), (ActionArgument(argument="absent", source="slot", slot="target"),)):
            with self.subTest(arguments=arguments):
                self.reject(self.action_steps((self.f.steps[0].model_copy(update={"arguments": arguments}),)
                                             + self.f.steps[1:]), "action_arguments")

    def test_action_slot_and_nested_path_references(self):
        for slot, path, code in (("absent", (), "missing_slot"), ("target", ("absent",), "argument_path")):
            arguments = (ActionArgument(argument="target", source="slot", slot=slot, path=path),)
            self.reject(self.action_steps((self.f.steps[0].model_copy(update={"arguments": arguments}),)
                                         + self.f.steps[1:]), code)
        bad = self.f.steps[1].arguments[0].model_copy(update={"path": ("absent",)})
        self.reject(self.action_steps((self.f.steps[0], self.f.steps[1].model_copy(update={"arguments": (bad,)}),
                                      self.f.steps[2])), "argument_path")

    def test_literal_arguments_use_actual_registered_validator(self):
        for literal, valid in (('"host-1"', True), ("42", False), ("null", False)):
            arg = ActionArgument(argument="target", source="literal", literal_json=literal)
            candidate = self.action_steps((self.f.steps[0].model_copy(update={"arguments": (arg,)}),)
                                          + self.f.steps[1:])
            if valid:
                compile_manifest((candidate,), self.f.policy)
            else:
                self.reject(candidate, "action_literal")

    def test_action_result_schema_must_match(self):
        self.reject(change(self.f, "actions", output_schema="monitoring.status/v1"), "action_output")

    def test_nested_actions_cannot_cycle(self):
        step = self.f.steps[0].model_copy(update={"kind": "action", "binding_id": self.f.action.action_id})
        self.reject(self.action_steps((step,), result_step="collect"), "dependency_cycle")

    def test_action_step_structure_is_not_executable_python(self):
        for updates in ({"kind": "python"}, {"depends_on": ("later",)}, {"step_id": "render"}):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                self.action_steps((self.f.steps[0].model_copy(update=updates),) + self.f.steps[1:])
        with self.assertRaises(ValueError):
            ActionArgument(argument="target", source="slot", slot="target", literal_json='"other"')

    def test_missing_nlp_translation_and_unsupported_language(self):
        self.reject(self.resources(datasets=self.f.resources.datasets[1:]), "missing_language")
        self.reject(change(self.f, "datasets", language="fr"), "unsupported_language")
        self.reject(self.resources(datasets=self.f.evidence), "missing_language")

    def test_disabled_action_cannot_have_dataset(self):
        self.reject(change(self.f, "actions", nlp_enabled=False), "nlp_disabled_action")

    def test_dataset_placeholder_contract(self):
        for phrase, code in (("Show {absent}", "dataset_slots"), ("Show status", "dataset_slots"),
                             ("Show {target.name}", "invalid_placeholder"), ("Show {target!r}", "invalid_placeholder"),
                             ("Show {target:>10}", "invalid_placeholder"), ("Show {", "invalid_placeholder")):
            with self.subTest(phrase=phrase):
                self.reject(change(self.f, "datasets", phrases=(phrase,)), code)

    def test_duplicate_dataset_language_and_action(self):
        extra = self.f.datasets[0].model_copy(update={"dataset_id": "extra"})
        self.reject(self.resources(datasets=self.f.resources.datasets + (extra,)), "duplicate_action_dataset")
        extra = self.f.evidence[0].model_copy(update={"dataset_id": "extra"})
        self.reject(self.resources(datasets=self.f.resources.datasets + (extra,)), "duplicate_dataset_language")

    def test_translations_cannot_change_evidence_output(self):
        self.reject(change(self.f, "datasets", data_paths=(self.f.path.path_id,)), "dataset_outputs")

    def test_same_phrase_cannot_target_different_actions(self):
        action = self.f.action.model_copy(update={"action_id": "second"})
        extra = tuple(d.model_copy(update={"dataset_id": "second:" + d.language, "group_id": "second",
                                         "action_id": "second"}) for d in self.f.datasets)
        self.reject(self.resources(actions=(self.f.action, action), datasets=self.f.resources.datasets + extra),
                    "ambiguous_phrase")

    def test_non_nlp_actions_need_no_dataset(self):
        candidate = self.resources(actions=(self.f.action.model_copy(update={"nlp_enabled": False}),),
                                   datasets=self.f.evidence)
        compile_manifest((candidate,), self.f.policy)

    def test_invalid_policy_bounds_and_empty_dataset(self):
        for value, updates in ((self.f.policy, {"required_languages": ()}),
                               (self.f.resources.retries[0], {"max_backoff_ms": 0}),
                               (self.f.resources.retries[0], {"retryable_codes": ()}),
                               (self.f.resources.freshness[0], {"max_age_seconds": 0}),
                               (self.f.datasets[0], {"phrases": ()}), (self.f.collect, {"permission_ids": ()})):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                value.model_copy(update=updates)

    def test_generated_schema_path_addressability(self):
        doc = {"$defs": {"row": {"properties": {"name": {"type": "string"}}}},
               "properties": {"rows": {"type": "array", "items": {"$ref": "#/$defs/row"}},
                              "optional": {"anyOf": [{"type": "null"}, {"$ref": "#/$defs/row"}]},
                              "pair": {"type": "array", "prefixItems": [{"type": "string"}], "maxItems": 1}}}
        for path in (("rows", 0, "name"), ("optional", "name"), ("pair", 0)):
            self.assertTrue(_has_path(doc, path), path)
        for path in (("rows", 0, "absent"), ("pair", 1), ("optional", "absent")):
            self.assertFalse(_has_path(doc, path), path)
