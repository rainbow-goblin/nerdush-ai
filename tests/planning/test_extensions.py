"""Catalog extensions, typed binding, and mutation authority regressions."""

from datetime import timedelta
import unittest

from pydantic import Field

from nerdush.capabilities.registration import CapabilityRegistration, HandlerBinding, SchemaBinding
from nerdush.capabilities.runtime import RuntimeCatalog
from nerdush.contracts.base import FrozenValue, Identifier, JsonObject
from nerdush.contracts.catalog_resources import (
    ActionArgument, ActionSpec, ActionStepSpec, CapabilityResources, PermissionSpec,
)
from nerdush.contracts.evidence import EvidenceKey, EvidenceRequirement
from nerdush.contracts.identity import TimeWindow
from nerdush.contracts.intent import ActionRequest
from nerdush.contracts.planning import CollectorPreference
from nerdush.planning.compiler import PlanCompiler
from nerdush.planning.metadata import PlanningConfigurationError
from tests.planning.fixtures import action_intent, changed_catalog, fixture


class ExtensionsTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()

    def test_extension_provider_borrows_base_schemas_without_core_edit(self):
        f = self.f
        before = f.registration.declaration().canonical_json()
        handler = f.registration.handlers[0].spec.model_copy(update={"handler_id": "extension.handler"})
        tool = f.cap.collect.model_copy(update={"tool_id": "extension.collect", "handler_id": handler.handler_id})
        collector = f.cap.collector.model_copy(update={"collector_id": "extension.provider", "tool_id": tool.tool_id})
        extension = CapabilityRegistration(CapabilityResources(capability_id="extension", revision="1",
            engines=("evidence_query",), requires=("monitoring",), tools=(tool,), collectors=(collector,)),
            handlers=(HandlerBinding(handler, f.cap.spies[0]),))
        catalog = RuntimeCatalog((f.registration, extension), f.cap.policy)
        turn = f.turn.model_copy(update={"catalog_digest": catalog.fingerprint})
        intent = f.intent.model_copy(update={"input_digest": turn.fingerprint()})
        authority = f.authority.model_copy(update={"catalog_digest": catalog.fingerprint,
                                                  "capability_ids": ("monitoring", "extension")})
        policy = f.policy.model_copy(update={"collector_preferences": (
            CollectorPreference(data_path=f.cap.path.path_id, collector_ids=(collector.collector_id,)),)})
        plan = PlanCompiler(catalog, policy).compile(turn, intent, f.f.memory, authority)
        self.assertEqual(plan.decision, "ready")
        self.assertEqual(plan.capability_ids, ("extension", "monitoring"))
        self.assertEqual(plan.permitted_tools, (tool.tool_id,))
        self.assertTrue(all(s.binding_id == tool.tool_id for s in plan.steps))
        self.assertEqual(before, f.registration.declaration().canonical_json())
        self.assertTrue(all(s.calls == 0 for s in f.cap.spies))
        # The policy's preferred provider cannot be replaced silently when the
        # actor lacks that capability, even though another provider exists.
        denied = PlanCompiler(catalog, policy).compile(turn, intent, f.f.memory,
            authority.model_copy(update={"capability_ids": ("monitoring",)}))
        self.assertEqual(denied.decision, "denied")
        self.assertEqual(denied.problems[0].code, "preferred_collector_unavailable")

    def test_schema_and_handler_owners_are_part_of_nested_metadata_closure(self):
        # Resource owners can differ without introducing a top-level tool.
        f = self.f
        shared = CapabilityRegistration(CapabilityResources(capability_id="schemas", revision="1",
            engines=f.authority.engines), schemas=f.registration.schemas, handlers=f.registration.handlers)
        base = CapabilityRegistration(f.resources.model_copy(update={"requires": ("schemas",)}))
        catalog = RuntimeCatalog((base, shared), f.cap.policy)
        turn = f.turn.model_copy(update={"catalog_digest": catalog.fingerprint})
        intent = action_intent(f, "compare_hosts", {"left": "A", "right": "B"}, f.f.targets).model_copy(
            update={"input_digest": turn.fingerprint()})
        authority = f.authority.model_copy(update={"catalog_digest": catalog.fingerprint,
                                                  "capability_ids": ("monitoring", "schemas")})
        plan = PlanCompiler(catalog, f.policy).compile(turn, intent, f.f.memory, authority)
        self.assertEqual(plan.decision, "ready")
        self.assertEqual(plan.capability_ids, ("monitoring", "schemas"))
        self.assertEqual(plan.permitted_tools, ("monitoring.collect",))

    def test_collector_without_explicit_target_binding_cannot_guess_a_field(self):
        class Unannotated(FrozenValue):
            target: Identifier

        f = self.f
        schemas = tuple(SchemaBinding(s.schema_ref, Unannotated if s.schema_ref == "monitoring.args/v1" else s.model)
                        for s in f.registration.schemas)
        catalog, turn, intent, authority = changed_catalog(f, schemas=schemas)
        plan = PlanCompiler(catalog, f.policy).compile(turn, intent, f.f.memory, authority)
        self.assertEqual(plan.problems[0].code, "collector_argument_binding_failed")
        self.assertEqual(plan.steps, ())

    def test_collector_cannot_drop_time_window(self):
        f = self.f
        window = TimeWindow(start=f.turn.received_at - timedelta(hours=1), end=f.turn.received_at)
        requirement = EvidenceRequirement(requirement_id="fleet:past", max_age_seconds=60,
            key=EvidenceKey(target_id=f.fleet.target_id, data_path="monitoring.fleet_state", window=window))
        intent = f.intent.model_copy(update={"targets": (f.fleet,), "obligations": (requirement,)})
        plan = f.compiler.compile(f.turn, intent, f.f.memory, f.authority)
        self.assertEqual(plan.problems[0].code, "collector_argument_binding_failed")
        self.assertIn(requirement, plan.suspended_evidence)
        self.assertEqual(plan.steps, ())

    def test_collector_can_bind_exact_window_bounds(self):
        from nerdush.contracts.base import Timestamp

        class Bounded(FrozenValue):
            target: Identifier = Field(json_schema_extra={"x-nerdush-bind": {"source": "target_id"}})
            start: Timestamp | None = Field(default=None, json_schema_extra={
                "x-nerdush-bind": {"source": "window_start", "omit_if_missing": True}})
            end: Timestamp | None = Field(default=None, json_schema_extra={
                "x-nerdush-bind": {"source": "window_end", "omit_if_missing": True}})

        f = self.f
        schemas = tuple(SchemaBinding(s.schema_ref, Bounded if s.schema_ref == "monitoring.args/v1" else s.model)
                        for s in f.registration.schemas)
        catalog, turn, intent, authority = changed_catalog(f, schemas=schemas)
        window = TimeWindow(start=turn.received_at - timedelta(hours=1), end=turn.received_at)
        requirement = EvidenceRequirement(requirement_id="past:A", max_age_seconds=60,
            key=EvidenceKey(target_id="host:A", data_path="monitoring.host_state", window=window))
        intent = intent.model_copy(update={"obligations": (requirement,)})
        plan = PlanCompiler(catalog, f.policy).compile(turn, intent, f.f.memory, authority)
        step = next(s for s in plan.steps if requirement.requirement_id in s.requirement_ids)
        self.assertEqual(step.arguments.unpack(), {"target": "host:A", **window.model_dump(mode="json")})

    def mutation_case(self):
        f = self.f
        permission = PermissionSpec(permission_id="monitoring.change", effect="mutate", description="Change host")
        mutate = f.cap.collect.model_copy(update={"tool_id": "monitoring.mutate", "effect": "mutate",
                                                   "permission_ids": (permission.permission_id,)})
        inner = ActionSpec(action_id="monitoring.change_host", description="Synthetic mutation",
            input_schema="monitoring.args/v1", output_schema="monitoring.status/v1", nlp_enabled=False,
            steps=(ActionStepSpec(step_id="change", kind="tool", binding_id=mutate.tool_id,
                arguments=(ActionArgument(argument="target", source="slot", slot="target"),)),), result_step="change")
        outer = inner.model_copy(update={"action_id": "monitoring.change_wrapper", "steps": (
            ActionStepSpec(step_id="change", kind="action", binding_id=inner.action_id,
                arguments=(ActionArgument(argument="target", source="slot", slot="target"),)),)})
        resources = f.resources.model_copy(update={"permissions": (*f.resources.permissions, permission),
            "tools": (*f.resources.tools, mutate), "actions": (*f.resources.actions, inner, outer)})
        catalog, turn, _, authority = changed_catalog(f, resources=resources)
        intent = action_intent(f).model_copy(update={"input_digest": turn.fingerprint(), "actions": (
            ActionRequest(action_id=outer.action_id, arguments=JsonObject.from_value(inner.input_schema, {"target": "A"})),)})
        authority = authority.model_copy(update={"permission_ids": (*authority.permission_ids, permission.permission_id)})
        return catalog, turn, intent, authority, f.policy

    def test_nested_mutation_requires_operator_and_actor_authority(self):
        catalog, turn, intent, authority, policy = self.mutation_case()
        for policy_allow, actor_allow in ((False, False), (False, True), (True, False)):
            with self.subTest(policy=policy_allow, actor=actor_allow):
                plan = PlanCompiler(catalog, policy.model_copy(update={"allow_mutations": policy_allow})).compile(
                    turn, intent, self.f.f.memory, authority.model_copy(update={"allow_mutations": actor_allow}))
                self.assertEqual((plan.decision, plan.problems[0].code), ("denied", "mutation_not_authorized"))
                self.assertEqual(plan.permitted_tools, ())

    def test_permitted_nested_mutation_still_requires_hitl_approval(self):
        catalog, turn, intent, authority, policy = self.mutation_case()
        plan = PlanCompiler(catalog, policy.model_copy(update={"allow_mutations": True})).compile(
            turn, intent, self.f.f.memory, authority.model_copy(update={"allow_mutations": True}))
        self.assertEqual(plan.decision, "ready")
        self.assertEqual(plan.mutating_tools, ("monitoring.mutate",))
        self.assertTrue(plan.approval_required)
        self.assertEqual(plan.model.mode, "forbidden")
        self.assertTrue(all(s.calls == 0 for s in self.f.cap.spies))

    def test_unknown_policy_resource_fails_at_construction(self):
        policy = self.f.policy.model_copy(update={"collector_preferences": (
            CollectorPreference(data_path="missing", collector_ids=("missing",)),)})
        with self.assertRaises(PlanningConfigurationError):
            PlanCompiler(self.f.catalog, policy)

    def test_invalid_binding_annotation_is_configuration_error(self):
        class InvalidBinding(FrozenValue):
            target: Identifier = Field(json_schema_extra={"x-nerdush-bind": {"source": "guess_hostname"}})

        f = self.f
        schemas = tuple(SchemaBinding(s.schema_ref, InvalidBinding if s.schema_ref == "monitoring.args/v1" else s.model)
                        for s in f.registration.schemas)
        catalog, _, _, _ = changed_catalog(f, schemas=schemas)
        with self.assertRaisesRegex(PlanningConfigurationError, "invalid x-nerdush-bind"):
            PlanCompiler(catalog, f.policy)

    def test_preference_must_actually_supply_its_path(self):
        policy = self.f.policy.model_copy(update={"collector_preferences": (
            CollectorPreference(data_path="monitoring.logs", collector_ids=("monitoring.fleet_collector",)),)})
        with self.assertRaisesRegex(PlanningConfigurationError, "does not provide"):
            PlanCompiler(self.f.catalog, policy)
