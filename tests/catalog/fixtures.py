"""Synthetic monorepo capability; deliberately no live infrastructure adapters."""

from dataclasses import replace
from types import SimpleNamespace

from nerdush.capabilities.registration import CapabilityRegistration, HandlerBinding, SchemaBinding
from nerdush.contracts.base import FrozenValue, Identifier, Text
from nerdush.contracts.catalog_resources import (
    ActionArgument, ActionSpec, ActionStepSpec, CapabilityResources, CatalogBuildPolicy, CollectorSpec,
    DataPathSpec, DataTypeSpec, FreshnessPolicySpec, FunctionSpec, HandlerSpec, NlpDatasetSpec,
    PermissionSpec, RagCollectionSpec, RetryPolicySpec, ToolSpec,
)


class HostArgs(FrozenValue):
    target: Identifier


class Status(FrozenValue):
    status: Text


class Report(FrozenValue):
    text: Text


class Query(FrozenValue):
    query: Text


class Document(FrozenValue):
    excerpt: Text


class Spy:
    def __init__(self):
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        raise AssertionError("catalog construction must never execute handlers")


def fixture():
    languages = ("en", "es", "he", "pt", "ru")
    policy = CatalogBuildPolicy(code_revision="test-code-1", linguistic_revision="test-ud-1",
                                required_languages=languages)
    schemas = tuple(SchemaBinding(f"monitoring.{name}/v1", model) for name, model in (
        ("args", HostArgs), ("status", Status), ("report", Report), ("query", Query), ("document", Document)))
    specs = (
        HandlerSpec(handler_id="monitoring.collect_handler", kind="tool", input_schema="monitoring.args/v1",
                    output_schema="monitoring.status/v1", revision="test-1"),
        HandlerSpec(handler_id="monitoring.inspect_handler", kind="tool", input_schema="monitoring.args/v1",
                    output_schema="monitoring.status/v1", revision="test-1"),
        HandlerSpec(handler_id="monitoring.reduce_handler", kind="function", input_schema="monitoring.status/v1",
                    output_schema="monitoring.status/v1", revision="test-1"),
        HandlerSpec(handler_id="monitoring.render_handler", kind="function", input_schema="monitoring.status/v1",
                    output_schema="monitoring.report/v1", revision="test-1"),
        HandlerSpec(handler_id="monitoring.retrieve_handler", kind="retrieval", input_schema="monitoring.query/v1",
                    output_schema="monitoring.document/v1", revision="test-1"),
    )
    spies = tuple(Spy() for _ in specs)
    handlers = tuple(HandlerBinding(spec, spy) for spec, spy in zip(specs, spies))
    collect = ToolSpec(tool_id="monitoring.collect", description="Internal status collector",
        handler_id=specs[0].handler_id, input_schema=specs[0].input_schema, output_schema=specs[0].output_schema,
        permission_ids=("monitoring.read",), effect="read", idempotent=True, retry_policy_id="monitoring.retry",
        timeout_ms=5000, resource_lane="monitoring")
    inspect = collect.model_copy(update={"tool_id": "monitoring.inspect", "handler_id": specs[1].handler_id,
        "description": "High-level host inspection", "model_visible": True,
        "model_engines": ("evidence_query", "investigation", "consultation"), "internal_tools": (collect.tool_id,)})
    collector = CollectorSpec(collector_id="monitoring.state_collector", tool_id=collect.tool_id,
                               data_paths=("monitoring.host_state",))
    path = DataPathSpec(path_id="monitoring.host_state", type_id="monitoring.state",
                         freshness_policy_id="monitoring.live", scope="entity")
    reduce = FunctionSpec(function_id="monitoring.reduce", kind="reducer", handler_id=specs[2].handler_id,
                           input_schema=specs[2].input_schema, output_schema=specs[2].output_schema)
    render = FunctionSpec(function_id="monitoring.render", kind="renderer", handler_id=specs[3].handler_id,
                           input_schema=specs[3].input_schema, output_schema=specs[3].output_schema)
    steps = (
        ActionStepSpec(step_id="collect", kind="collector", binding_id=collector.collector_id,
            arguments=(ActionArgument(argument="target", source="slot", slot="target"),)),
        ActionStepSpec(step_id="reduce", kind="reducer", binding_id=reduce.function_id, depends_on=("collect",),
            arguments=(ActionArgument(argument="status", source="step", step_id="collect", path=("status",)),)),
        ActionStepSpec(step_id="render", kind="renderer", binding_id=render.function_id, depends_on=("reduce",),
            arguments=(ActionArgument(argument="status", source="step", step_id="reduce", path=("status",)),)),
    )
    action = ActionSpec(action_id="monitoring.host_status", description="Host status report",
                          input_schema="monitoring.args/v1", output_schema="monitoring.report/v1",
                          steps=steps, result_step="render", data_paths=(path.path_id,))
    texts = ("Show {target}", "Muestra {target}", "הצג {target}", "Mostra {target}", "Покажи {target}")
    datasets = tuple(NlpDatasetSpec(dataset_id=f"monitoring.host_status:{lang}", group_id=action.action_id,
                        language=lang, kind="action", action_id=action.action_id, phrases=(text,))
                     for lang, text in zip(languages, texts))
    evidence = tuple(NlpDatasetSpec(dataset_id=f"monitoring.evidence:{lang}", group_id="monitoring.evidence",
                        language=lang, kind="evidence", data_paths=(path.path_id,), slot_schema="monitoring.args/v1",
                        phrases=("Evidence {target}",)) for lang in languages)
    rag = RagCollectionSpec(collection_id="monitoring.runbooks", description="Scoped test runbooks",
        handler_id=specs[4].handler_id, input_schema=specs[4].input_schema, output_schema=specs[4].output_schema,
        authority="documentation", permission_ids=("monitoring.knowledge",), freshness_policy_id="monitoring.docs",
        retry_policy_id="monitoring.retry", timeout_ms=5000)
    resources = CapabilityResources(capability_id="monitoring", revision="test-1",
        engines=("action", "evidence_query", "investigation", "consultation"),
        permissions=(PermissionSpec(permission_id="monitoring.read", effect="read", description="Read monitoring"),
                     PermissionSpec(permission_id="monitoring.knowledge", effect="read", description="Read scoped runbooks")),
        retries=(RetryPolicySpec(policy_id="monitoring.retry", max_attempts=2, initial_backoff_ms=100,
                                max_backoff_ms=1000, retryable_codes=("source_timeout",)),),
        freshness=(FreshnessPolicySpec(policy_id="monitoring.live", max_age_seconds=60, cacheable=True),
                   FreshnessPolicySpec(policy_id="monitoring.docs", max_age_seconds=86400, cacheable=True)),
        tools=(inspect, collect), data_types=(DataTypeSpec(type_id="monitoring.state", schema_ref="monitoring.status/v1"),),
        data_paths=(path,), collectors=(collector,), functions=(reduce, render), actions=(action,),
        datasets=datasets + evidence, rag_collections=(rag,))
    registration = CapabilityRegistration(resources, schemas, handlers)
    return SimpleNamespace(**locals())


def change(f, category, index=0, **updates):
    values = list(getattr(f.resources, category))
    values[index] = values[index].model_copy(update=updates)
    return replace(f.registration, resources=f.resources.model_copy(update={category: tuple(values)}))
