"""Synthetic capability metadata, not migrated monitoring implementations."""

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from pydantic import Field

from nerdush.app.planning import planning_policy
from nerdush.capabilities.registration import CapabilityRegistration, SchemaBinding
from nerdush.capabilities.runtime import RuntimeCatalog
from nerdush.contracts.base import FrozenValue, Identifier, JsonObject
from nerdush.contracts.catalog_resources import (
    ActionArgument, ActionSpec, ActionStepSpec, CollectorSpec, DataPathSpec,
    NlpDatasetSpec,
)
from nerdush.contracts.identity import TargetRef, TimeWindow
from nerdush.contracts.intent import ActionRequest
from nerdush.contracts.planning import BaselineRule, PlanningAuthority
from nerdush.planning.compiler import PlanCompiler
from tests.catalog.fixtures import fixture as capability_fixture
from tests.contracts.fixtures import ENGINES, fixture as contract_fixture


class HostArgs(FrozenValue):
    target: Identifier = Field(json_schema_extra={
        "x-nerdush-slot": {"kind": "asset_ref", "entity_type": "host"},
        "x-nerdush-bind": {"source": "canonical_name"}})
    window: TimeWindow | None = Field(default=None, json_schema_extra={
        "x-nerdush-bind": {"source": "window", "omit_if_missing": True}})


class FleetArgs(FrozenValue):
    target: Identifier = Field(json_schema_extra={
        "x-nerdush-slot": {"kind": "asset_selector", "entity_type": "fleet"},
        "x-nerdush-bind": {"source": "target_id"}})


class CompareArgs(FrozenValue):
    left: Identifier = Field(json_schema_extra={"x-nerdush-slot": {"kind": "asset_ref", "entity_type": "host"}})
    right: Identifier = Field(json_schema_extra={"x-nerdush-slot": {"kind": "asset_ref", "entity_type": "host"}})


class Query(FrozenValue):
    query: str = Field(min_length=1, json_schema_extra={"x-nerdush-bind": {"source": "objective"}})


def fixture():
    f, cap = contract_fixture(), capability_fixture()
    schemas = tuple(SchemaBinding(s.schema_ref,
        HostArgs if s.schema_ref == "monitoring.args/v1" else Query if s.schema_ref == "monitoring.query/v1" else s.model)
        for s in cap.schemas)
    schemas += (SchemaBinding("monitoring.fleet-args/v1", FleetArgs), SchemaBinding("monitoring.compare-args/v1", CompareArgs))
    fleet_tool = cap.collect.model_copy(update={"tool_id": "monitoring.collect_fleet", "handler_id": "monitoring.fleet_handler",
                                               "input_schema": "monitoring.fleet-args/v1"})
    from nerdush.capabilities.registration import HandlerBinding
    fleet_handler = HandlerBinding(cap.handlers[0].spec.model_copy(update={"handler_id": "monitoring.fleet_handler",
                                  "input_schema": "monitoring.fleet-args/v1"}), cap.spies[0])
    paths = (cap.path,
        cap.path.model_copy(update={"path_id": "monitoring.logs"}),
        cap.path.model_copy(update={"path_id": "monitoring.fleet_state", "scope": "collection"}))
    collectors = (cap.collector.model_copy(update={"data_paths": ("monitoring.host_state", "monitoring.logs")}),
        CollectorSpec(collector_id="monitoring.fleet_collector", tool_id=fleet_tool.tool_id, data_paths=(paths[2].path_id,)))
    status = cap.action
    logs = status.model_copy(update={"action_id": "monitoring.host_logs_today", "nlp_enabled": False,
                                     "data_paths": ("monitoring.logs",)})
    fleet_step = cap.steps[0].model_copy(update={"binding_id": collectors[1].collector_id})
    fleet_actions = tuple(status.model_copy(update={"action_id": "monitoring." + name,
        "input_schema": "monitoring.fleet-args/v1", "steps": (fleet_step, *cap.steps[1:]),
        "data_paths": ("monitoring.fleet_state",), "nlp_enabled": False})
        for name in ("fleet_resources", "host_group_report", "monitoring_summary"))
    compare = ActionSpec(action_id="monitoring.compare_hosts", description="Comparison metadata fixture",
        input_schema="monitoring.compare-args/v1", output_schema=status.output_schema, nlp_enabled=False,
        steps=tuple(ActionStepSpec(step_id=name, kind="action", binding_id=status.action_id,
            arguments=(ActionArgument(argument="target", source="slot", slot=name),)) for name in ("left", "right")),
        result_step="right", data_paths=("monitoring.host_state",))
    resources = cap.resources.model_copy(update={"engines": ENGINES, "tools": (*cap.resources.tools, fleet_tool),
        "data_paths": paths, "collectors": collectors, "actions": (status, logs, *fleet_actions, compare)})
    registration = CapabilityRegistration(resources, schemas, (*cap.handlers, fleet_handler))
    catalog = RuntimeCatalog((registration,), cap.policy)
    turn = f.turn.model_copy(update={"catalog_digest": catalog.fingerprint})
    fleet = TargetRef(target_id="fleet:all", entity_type="fleet", kind="collection", canonical_name="monitoring.host_state",
        identity_source="test-registry", selector=JsonObject.from_value("monitoring.selector/v1", {"path": "monitoring.host_state"}))
    targets = (*f.targets, fleet)
    policy = planning_policy(Path(__file__).resolve().parents[2] / "config/v2/planning.json")
    policy = policy.model_copy(update={"baselines": (
        BaselineRule(rule_id="monitoring.host_baseline", engines=("evidence_query", "investigation", "consultation"),
            entity_type="host", target_kind="entity", data_paths=("monitoring.host_state",)),
        BaselineRule(rule_id="monitoring.fleet_baseline", engines=("evidence_query", "investigation", "consultation"),
            entity_type="fleet", target_kind="collection", data_paths=("monitoring.fleet_state",)))})
    authority = PlanningAuthority(revision="grant-1", scope=turn.scope, actor_id=turn.actor_id,
        catalog_digest=catalog.fingerprint, valid_from=turn.received_at - timedelta(minutes=1),
        expires_at=turn.received_at + timedelta(hours=1), permission_ids=("monitoring.read", "monitoring.knowledge"),
        capability_ids=("monitoring",), engines=ENGINES, consultation_levels=("E2", "E3", "E4"), targets=targets)
    intent = f.intent.model_copy(update={"input_digest": turn.fingerprint(), "obligations": (), "source": "explicit",
        "analysis_id": None, "analysis_digest": None, "matched_rule_ids": (), "targets": f.targets})
    compiler = PlanCompiler(catalog, policy)
    return SimpleNamespace(**locals())


def action_intent(f, name="host_status", values=None, targets=None):
    name = "monitoring." + name
    spec = f.catalog.lookup("actions", name)
    if values is None:
        values = {"target": "A"}
    return f.intent.model_copy(update={"kind": "action", "targets": f.f.targets[:1] if targets is None else targets,
        "actions": (ActionRequest(action_id=name, arguments=JsonObject.from_value(spec.input_schema, values)),)})


def with_engine_policy(policy, engine, level=None, **changes):
    return policy.model_copy(update={"engines": tuple(
        p.model_copy(update=changes) if (p.engine, p.model.consultation_level) == (engine, level) else p
        for p in policy.engines)})


def changed_catalog(f, resources=None, schemas=None, handlers=None):
    reg = replace(f.registration,
        resources=resources if resources is not None else f.registration.resources,
        schemas=schemas if schemas is not None else f.registration.schemas,
        handlers=handlers if handlers is not None else f.registration.handlers)
    catalog = RuntimeCatalog((reg,), f.cap.policy)
    turn = f.turn.model_copy(update={"catalog_digest": catalog.fingerprint})
    intent = f.intent.model_copy(update={"input_digest": turn.fingerprint()})
    authority = f.authority.model_copy(update={"catalog_digest": catalog.fingerprint})
    return catalog, turn, intent, authority
