"""Synthetic UD trees and spy-only capabilities; never infrastructure or models."""

import re
from dataclasses import replace
from types import SimpleNamespace

from nerdush.capabilities.registration import SchemaBinding
from nerdush.capabilities.runtime import RuntimeCatalog
from nerdush.contracts.base import FrozenValue, Identifier, JsonObject
from nerdush.contracts.catalog_resources import (
    ActionArgument,
    ActionStepSpec,
    NlpDatasetSpec,
)
from nerdush.contracts.identity import TargetRef
from nerdush.contracts.policy import OutputPolicy
from nerdush.contracts.understanding import (
    AdaptiveMeaning,
    EntityAlias,
    EntitySnapshot,
    LanguageModel,
    LinguisticSettings,
)
from nerdush.nlp.catalog import compile_catalog
from nerdush.nlp.entities import normalized
from nerdush.nlp.linguistic_backend import AnalysisDocument, AnalyzedToken
from nerdush.turn.understanding import UnderstandingService
from pydantic import Field

from tests.catalog.fixtures import fixture as catalog_fixture
from tests.contracts.fixtures import fixture as contract_fixture

LANGUAGES = ("en", "es", "he", "pt", "ru")
SHOW = dict(zip(LANGUAGES, ("Show", "Muestra", "הצג", "Mostra", "Покажи")))
LOGS = dict(zip(LANGUAGES, ("Logs", "Registros", "לוגים", "Logs", "Логи")))
COMPARE = dict(zip(LANGUAGES, ("Compare", "Compara", "השווה", "Compara", "Сравни")))
HOST = {"x-nerdush-slot": {"kind": "asset_ref", "entity_type": "host", "max_tokens": 1}}


class HostArgs(FrozenValue):
    target: Identifier = Field(json_schema_extra=HOST)


class CompareArgs(FrozenValue):
    first: Identifier = Field(json_schema_extra=HOST)
    second: Identifier = Field(json_schema_extra=HOST)


class EmptyArgs(FrozenValue):
    pass


def settings():
    return LinguisticSettings(revision="test-ud-1", stanza_version="1.14.0", resources_version="1.14.0",
        torch_threads=4, torch_interop_threads=1, language_confidence_floor=0.8,
        adaptive_confidence_floor=0.8, adaptive_timeout_seconds=1,
        languages=tuple(LanguageModel(language=lang, package="default", processors="tokenize,pos,lemma,depparse",
                                     warmup_phrases=(SHOW[lang] + " srv001",)) for lang in LANGUAGES))


def runtime():
    f = catalog_fixture()
    schemas = tuple(SchemaBinding(s.schema_ref, HostArgs) if s.schema_ref == "monitoring.args/v1" else s
                    for s in f.schemas) + (SchemaBinding("monitoring.compare/v1", CompareArgs),
                                           SchemaBinding("monitoring.empty/v1", EmptyArgs))
    compare = f.action.model_copy(update={"action_id": "monitoring.compare", "input_schema": "monitoring.compare/v1",
        "steps": (ActionStepSpec(step_id="render", kind="renderer", binding_id=f.render.function_id,
                    arguments=(ActionArgument(argument="status", source="literal", literal_json='"test"'),)),)})
    summary = f.action.model_copy(update={"action_id": "monitoring.monitoring_summary",
        "input_schema": "monitoring.empty/v1", "data_paths": ("monitoring.overview",),
        "steps": (ActionStepSpec(step_id="render", kind="renderer", binding_id=f.render.function_id,
                    arguments=(ActionArgument(argument="status", source="literal", literal_json='"test"'),)),),
        "result_step": "render"})
    paths = f.resources.data_paths + (f.path.model_copy(update={"path_id": "monitoring.logs"}),
        f.path.model_copy(update={"path_id": "monitoring.overview", "scope": "collection"}))
    collectors = (f.collector.model_copy(update={"data_paths": tuple(p.path_id for p in paths)}),)
    datasets = tuple(NlpDatasetSpec(dataset_id=f"monitoring.host_status:{lang}", group_id=f.action.action_id,
        language=lang, kind="action", action_id=f.action.action_id,
        phrases=((SHOW[lang] + " {target}", "How is {target}")
                 if lang == "en" else (SHOW[lang] + " {target}",)))
        for lang in LANGUAGES)
    datasets += tuple(NlpDatasetSpec(dataset_id=f"monitoring.compare:{lang}", group_id=compare.action_id,
        language=lang, kind="action", action_id=compare.action_id, phrases=(COMPARE[lang] + " {first} {second}",))
        for lang in LANGUAGES)
    datasets += tuple(NlpDatasetSpec(dataset_id=f"monitoring.logs:{lang}", group_id="monitoring.logs",
        language=lang, kind="evidence", data_paths=("monitoring.logs",), phrases=(LOGS[lang],))
        for lang in LANGUAGES)
    datasets += tuple(NlpDatasetSpec(dataset_id=f"monitoring.monitoring_summary:{lang}",
        group_id=summary.action_id, language=lang, kind="action", action_id=summary.action_id,
        phrases=(("Show monitoring summary", "What's up with monitoring?")
                 if lang == "en" else (SHOW[lang] + " monitoring",)))
        for lang in LANGUAGES)
    resources = f.resources.model_copy(update={"actions": (f.action, compare, summary), "data_paths": paths,
                                              "collectors": collectors, "datasets": datasets})
    registration = replace(f.registration, resources=resources, schemas=schemas)
    return RuntimeCatalog((registration,), f.policy), f.spies


class FakeParser:
    """Tiny controlled test trees, explicitly NOT a fallback linguistic backend."""
    languages = LANGUAGES
    ready = True
    revision = "test-ud-1"

    def __init__(self):
        self.calls = []
        self.documents = {}

    def prepare(self):
        self.ready = True

    def parse(self, language, text):
        self.calls.append((language, text))
        if (language, text) in self.documents:
            return self.documents[language, text]
        text = normalized(text, language)
        words = list(re.finditer(r"\w+|[^\w\s]", text))
        verbs = {v.casefold() for v in (*SHOW.values(), *COMPARE.values(), "reboot", "get")}
        negatives = {"not", "не", "no", "não", "לא"}
        roots = [i for i, word in enumerate(words) if word.group().casefold() in verbs]
        root = roots[0] if roots else 0
        tokens = []
        for i, word in enumerate(words):
            value = word.group()
            is_verb = value.casefold() in verbs
            neg = value.casefold() in negatives
            upos = "VERB" if is_verb else "PART" if neg else "NOUN"
            head = max((p for p in roots if p <= i), default=root) + 1
            relation = "conj" if is_verb and i != root else "advmod" if neg else "obj"
            if i == root:
                head, relation = 0, "root"
            elif is_verb:
                head = root + 1
            tokens.append(AnalyzedToken(text=value, lemma=value.casefold(), upos=upos, head=head, deprel=relation,
                feats="Polarity=Neg" if neg else "", start=word.start(), end=word.end()))
        return AnalysisDocument(language=language, text=text, normalized_text=text, backend="test",
                                model="synthetic", processors="test", tokens=tuple(tokens))


class AdaptiveSpy:
    def __init__(self, meaning=None):
        self.calls = []
        self.meaning = meaning

    async def understand_request(self, request):
        self.calls.append(request)
        if isinstance(self.meaning, Exception):
            raise self.meaning
        if callable(self.meaning):
            return self.meaning(request)
        output = request.explicit.output or (request.prior_intent.output if request.prior_intent
                                            else OutputPolicy(language=request.turn.language))
        return self.meaning or AdaptiveMeaning(status="resolved", kind="conversation", objective="Greeting",
                                               confidence=1.0, output=output)


def fixture(adaptive=None, aliases=()):
    catalog, spies = runtime()
    f = contract_fixture()
    first = TargetRef(target_id="host:A", entity_type="host", identity_source="test", canonical_name="node1")
    second = first.model_copy(update={"target_id": "host:B", "canonical_name": "node2"})
    collection = TargetRef(target_id="fleet:all", kind="collection", entity_type="fleet",
        identity_source="test", canonical_name="all hosts", selector=JsonObject.from_value("monitoring.selector/v1", {}))
    snapshot = EntitySnapshot(scope=f.scope, revision="test", aliases=(
        EntityAlias(alias="node1", target=first), EntityAlias(alias="A", target=first),
        EntityAlias(alias="node2", target=second), EntityAlias(alias="B", target=second),
        EntityAlias(alias="all hosts", target=collection), *aliases))
    parser = FakeParser()
    compiled = compile_catalog(catalog.manifest, parser)
    parser.calls.clear()
    config = settings()
    service = UnderstandingService(catalog.manifest, compiled, parser, config, lambda scope: snapshot,
                                   catalog.validate_payload, adaptive=adaptive,
                                   default_collection_id=collection.target_id)
    turn = f.turn.model_copy(update={"user_text": "Show node1", "catalog_digest": catalog.fingerprint})
    return SimpleNamespace(**locals())
