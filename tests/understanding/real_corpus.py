"""Reviewed phrase corpus with inert recipes, not migrated monitoring adapters."""

from dataclasses import replace
import json
from pathlib import Path
from pydantic import Field

from nerdush.capabilities.registration import SchemaBinding
from nerdush.capabilities.runtime import RuntimeCatalog
from nerdush.contracts.base import FrozenValue, Identifier
from nerdush.contracts.catalog_resources import ActionArgument, ActionStepSpec, NlpDatasetSpec
from tests.catalog.fixtures import fixture as catalog_fixture
from tests.understanding.fixtures import HOST, LANGUAGES


class EmptyArgs(FrozenValue):
    pass


class HostArgs(FrozenValue):
    host: Identifier = Field(json_schema_extra=HOST)


class PairArgs(FrozenValue):
    host_a: Identifier = Field(json_schema_extra=HOST)
    host_b: Identifier = Field(json_schema_extra=HOST)


class SelectorArgs(FrozenValue):
    selector: Identifier = Field(json_schema_extra={"x-nerdush-slot": {
        "kind": "asset_selector", "entity_type": "fleet", "max_tokens": 1}})


def corpus_catalog(settings):
    source = Path(__file__).resolve().parents[1] / "fixtures/nlp/reviewed-actions.json"
    corpus = json.loads(source.read_text(encoding="utf-8"))
    f = catalog_fixture()
    inputs = {
        "compare_hosts": PairArgs, "fleet_resources": EmptyArgs, "host_group_report": SelectorArgs,
        "host_logs_today": HostArgs, "host_status": HostArgs, "monitoring_summary": EmptyArgs,
    }
    schemas = f.schemas + tuple(SchemaBinding("monitoring." + name + "-input/v1", model)
                               for name, model in inputs.items())
    action_paths = {
        "compare_hosts": ("monitoring.memory",), "fleet_resources": ("monitoring.fleet",),
        "host_group_report": ("monitoring.fleet",), "host_logs_today": ("monitoring.logs",),
        "host_status": ("monitoring.host_state",), "monitoring_summary": ("monitoring.fleet",),
    }
    paths = tuple(f.path.model_copy(update={"path_id": path, "scope": "collection" if path.endswith(".fleet") else "entity"})
                  for path in sorted({path for paths in action_paths.values() for path in paths}))
    actions = tuple(f.action.model_copy(update={"action_id": "monitoring." + name,
        "description": "NLP regression fixture: " + name,
        "input_schema": "monitoring." + name + "-input/v1", "data_paths": action_paths[name],
        "steps": (ActionStepSpec(step_id="render", kind="renderer", binding_id=f.render.function_id,
                    arguments=(ActionArgument(argument="status", source="literal", literal_json='"test"'),)),)})
        for name in inputs)
    datasets = tuple(NlpDatasetSpec(dataset_id=f"monitoring.{data['action_id']}:{data['language']}",
        group_id="monitoring." + data["action_id"], language=data["language"], kind="action",
        action_id="monitoring." + data["action_id"], phrases=tuple(data["phrases"])) for data in corpus["datasets"])
    # Evidence rules are UD-compiled phrases, not a second raw-lemma detector.
    evidence = {"en": ("system log", "syslog"), "es": ("registro del sistema", "syslog"),
                "he": ("יומן מערכת", "syslog"), "pt": ("log do sistema", "syslog"),
                "ru": ("системный журнал", "syslog")}
    datasets += tuple(NlpDatasetSpec(dataset_id=f"monitoring.logs:{lang}", group_id="monitoring.logs",
        language=lang, kind="evidence", data_paths=("monitoring.logs",), phrases=evidence[lang]) for lang in LANGUAGES)
    resources = f.resources.model_copy(update={"actions": actions, "datasets": datasets, "data_paths": paths,
        "collectors": (f.collector.model_copy(update={"data_paths": tuple(p.path_id for p in paths)}),)})
    policy = f.policy.model_copy(update={"code_revision": "v2-understanding-stage4",
                                        "linguistic_revision": settings.revision})
    return RuntimeCatalog((replace(f.registration, resources=resources, schemas=schemas),), policy)
