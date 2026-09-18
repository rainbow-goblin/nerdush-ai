from dataclasses import FrozenInstanceError, dataclass, replace
from typing import Mapping
import unittest

from pydantic import BaseModel

from nerdush.capabilities.compiler import compile_manifest
from nerdush.capabilities.registration import CapabilityRegistration, HandlerBinding, SchemaBinding, dataset_from_json, discover
from nerdush.capabilities.runtime import RuntimeCatalog
from nerdush.contracts.base import FrozenValue, JsonObject
from nerdush.contracts.catalog_resources import CapabilityResources
from tests.catalog.fixtures import HostArgs, fixture


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()

    def test_explicit_discovery_and_compilation(self):
        f = self.f
        result = RuntimeCatalog((f.registration,), f.policy)
        self.assertEqual(result.manifest.summary.capabilities[0].action_ids, (f.action.action_id,))
        self.assertEqual(result.fingerprint, result.manifest.summary.fingerprint())
        self.assertEqual([s.calls for s in f.spies], [0] * len(f.spies))

    def test_empty_discovery_fails_closed(self):
        with self.assertRaises(ValueError):
            discover(())

    def test_discovery_never_accepts_module_names_or_mutable_lists(self):
        for value in (("external.module:factory",), [self.f.registration]):
            with self.subTest(value=type(value)), self.assertRaises(ValueError):
                discover(value)

    def test_duplicate_capability_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate capability"):
            discover((self.f.registration, self.f.registration))

    def test_duplicate_schema_id_rejected(self):
        registration = replace(self.f.registration, schemas=self.f.schemas + self.f.schemas[:1])
        with self.assertRaisesRegex(ValueError, "duplicate_id"):
            compile_manifest((registration,), self.f.policy)

    def test_duplicate_tool_id_rejected(self):
        r = self.f.resources.model_copy(update={"tools": self.f.resources.tools * 2})
        with self.assertRaisesRegex(ValueError, "duplicate_id"):
            compile_manifest((replace(self.f.registration, resources=r),), self.f.policy)

    def test_explicit_schema_declaration_must_match_binding(self):
        other = SchemaBinding("other/v1", HostArgs).describe()
        r = self.f.resources.model_copy(update={"schemas": (other,)})
        with self.assertRaisesRegex(ValueError, "schema declaration"):
            compile_manifest((replace(self.f.registration, resources=r),), self.f.policy)

    def test_explicit_handler_declaration_must_match_binding(self):
        r = self.f.resources.model_copy(update={"handlers": (self.f.specs[0].model_copy(update={"revision": "wrong"}),)})
        with self.assertRaisesRegex(ValueError, "handler declaration"):
            compile_manifest((replace(self.f.registration, resources=r),), self.f.policy)

    def test_schema_binding_requires_immutable_model(self):
        with self.assertRaises(ValueError):
            SchemaBinding("dict/v1", dict)

    def test_mutable_schema_fields_rejected(self):
        class Mutable(FrozenValue):
            values: list[str]
        with self.assertRaisesRegex(ValueError, "immutable"):
            SchemaBinding("mutable/v1", Mutable)

    def test_schema_cannot_disable_strict_frozen_config(self):
        class Mutable(HostArgs):
            model_config = {"frozen": False}
        with self.assertRaises(ValueError):
            SchemaBinding("mutable/v1", Mutable)

    def test_nested_mutable_model_rejected(self):
        class MutableChild(BaseModel):
            value: str
        class Parent(FrozenValue):
            child: MutableChild
        with self.assertRaisesRegex(ValueError, "FrozenValue"):
            SchemaBinding("mutable-nested/v1", Parent)

    def test_abstract_mapping_cannot_hide_mutable_fields(self):
        class Mutable(FrozenValue):
            values: Mapping[str, int]
        with self.assertRaisesRegex(ValueError, "immutable"):
            SchemaBinding("mutable-mapping/v1", Mutable)

    def test_nested_dataclass_cannot_hide_mutable_fields(self):
        @dataclass
        class Child:
            value: str
        class Parent(FrozenValue):
            child: Child
        with self.assertRaisesRegex(ValueError, "FrozenValue"):
            SchemaBinding("mutable-dataclass/v1", Parent)

    def test_handler_requires_real_callable_not_import_string(self):
        with self.assertRaises(ValueError):
            HandlerBinding(self.f.specs[0], "external.module.function")

    def test_registration_binding_tuples_are_immutable(self):
        with self.assertRaises(ValueError):
            CapabilityRegistration(self.f.resources, list(self.f.schemas), self.f.handlers)
        with self.assertRaises(FrozenInstanceError):
            self.f.registration.resources = self.f.resources

    def test_payload_is_validated_against_registered_type(self):
        runtime = RuntimeCatalog((self.f.registration,), self.f.policy)
        payload = JsonObject.from_value("monitoring.args/v1", {"target": "host-1"})
        self.assertEqual(runtime.validate_payload(payload), HostArgs(target="host-1"))
        for value in ({"target": 10}, {"target": "host-1", "extra": True}, {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                runtime.validate_payload(JsonObject.from_value("monitoring.args/v1", value))

    def test_unknown_schema_payload_rejected(self):
        runtime = RuntimeCatalog((self.f.registration,), self.f.policy)
        with self.assertRaises(KeyError):
            runtime.validate_payload(JsonObject.from_value("unknown/v1", {}))

    def test_handler_lookup_does_not_invoke_implementation(self):
        runtime = RuntimeCatalog((self.f.registration,), self.f.policy)
        self.assertIs(runtime.handler(self.f.specs[0].handler_id).implementation, self.f.spies[0])
        self.assertEqual(self.f.spies[0].calls, 0)
        with self.assertRaises(KeyError):
            runtime.handler("unknown")

    def test_unknown_resource_lookup_is_explicit(self):
        runtime = RuntimeCatalog((self.f.registration,), self.f.policy)
        for category, key in (("tools", "absent"), ("absent", "monitoring.collect")):
            with self.subTest(category=category), self.assertRaises(KeyError):
                runtime.lookup(category, key)

    def test_json_dataset_loads_without_yaml_or_python(self):
        value = self.f.datasets[0]
        self.assertEqual(dataset_from_json(value.canonical_json()), value)
        with self.assertRaises(ValueError):
            dataset_from_json('{"language":"en","language":"ru"}')

    def test_new_capability_needs_no_graph_or_router_edit(self):
        extra = CapabilityRegistration(CapabilityResources(capability_id="new_domain", revision="1",
            engines=("conversation",)), schemas=(SchemaBinding("new_domain.args/v1", HostArgs),))
        result = compile_manifest((extra, self.f.registration), self.f.policy)
        self.assertEqual([r.capability_id for r in result.resources], ["monitoring", "new_domain"])
