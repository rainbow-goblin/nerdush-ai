from tests.redis_support import redis_backend
from pathlib import Path
from types import SimpleNamespace

from nerdush.app.runtime import prepare_application
from nerdush.app.configuration import read_configuration
from nerdush.capabilities.infrastructure.catalog import Infrastructure
from nerdush.capabilities.infrastructure.protocols import Asset, CheckmkReader, SSHReader, NetworkReader
from nerdush.contracts.composition import ModelCandidate, ModelProfile
from tests.transport.fixtures import API, policy
from tests.contracts.fixtures import NOW

ROOT = Path(__file__).resolve().parents[2]


class Checkmk:
    def __init__(self, count=2):
        self.names = ['host-' + str(n) for n in range(count)]
        self.calls = []
        self.fail = None

    @staticmethod
    def safe_value(value):
        if '\n' in value:
            raise ValueError('invalid_filter')
        return value

    async def query(self, table, columns, filters=None, **kwargs):
        self.calls.append((table, tuple(columns), tuple(filters or ()), kwargs))
        if filters and not filters[0].startswith(('name = ', 'host_name = ')):
            return []
        name = filters[0].split(' = ', 1)[1]
        if name == self.fail:
            raise OSError('fixture_unavailable')
        values = {'name': name, 'host_name': name, 'alias': name, 'address': '192.0.2.1', 'state': 0,
            'state_type': 1, 'groups': ['test'], 'parents': [], 'plugin_output': 'OK', 'long_plugin_output': '',
            'last_check': int(NOW.timestamp()), 'last_state_change': int(NOW.timestamp()), 'acknowledged': 0,
            'scheduled_downtime_depth': 0, 'description': 'Memory',
            'perf_data': 'mem_used_percent=40%;80;90;0;100 mem_available=6000B mem_total=10000B swap_total=0B'}
        return [{key: values[key] for key in columns}] if name in self.names else []


class NoModel:
    def count_input(self, prompt, schema):
        return 100

    async def complete(self, *args):
        raise AssertionError('deterministic path must not call a model')


class NoUnderstanding:
    async def understand(self, *args, **kwargs):
        raise AssertionError('explicit command must not call adaptive understanding')


async def application(directory, count=2, *, assets=None, provider=None,
                      planning_override=None, web_search=None):
    configured = read_configuration(ROOT / 'sources/config.yml')
    knowledge = configured.knowledge.model_copy(update={"search":
        configured.knowledge.search.model_copy(update={"mode": "lexical",
            "semantic_weight": 0.0, "embedding": None})})
    source, api, provider = Checkmk(count), API(), provider or NoModel()
    assets = assets or tuple(Asset(name, platform='linux', address='192.0.2.1', ssh_user='reader',
        known_hosts='/fixture/known_hosts') for name in source.names)
    domain = Infrastructure(assets, checkmk=CheckmkReader(source),
        ssh=SSHReader(), network=NetworkReader(), tenant_id='test-tenant', clock=lambda: NOW)
    c = ModelCandidate(candidate_id='fixture', provider_id='fixture', model_id='fixture-model', context_tokens=1000000,
        input_tokens=900000, output_tokens=16384, timeout_ms=1000)
    profiles = tuple(ModelProfile(profile_class=name, consultation_level=level, candidates=(c,)) for name, level in (
        ('conversation', None), ('evidence_answer', None), ('investigation', None),
        ('consultation.E2', 'E2'), ('consultation.E3', 'E3'), ('consultation.E4', 'E4')))
    app = await prepare_application(storage=redis_backend(Path(directory)),
        directory=Path(directory), model_dir=ROOT,
        nlp_actions_directory=ROOT / 'resources/nlp/actions',
        nlp_datasets_directory=ROOT / 'resources/nlp/datasets',
        nlp_evidence_directory=ROOT / 'resources/nlp/evidence',
        nlp_tool_catalog_file=ROOT / 'resources/nlp/tool-catalog.v1.yml',
        nlp_compiled_catalog_file=Path(directory) / 'compiled/understanding.json',
        domain=domain, providers={'fixture': provider}, profiles=profiles, classifier_candidates=(c,),
        telegram_policy=policy(), api=api, understanding=NoUnderstanding(),
        web_search=web_search, clock=lambda: NOW,
        acquisition_policy=configured.acquisition,
        composition_policy=configured.composition,
        engine_policy=configured.engines,
        knowledge_policy=knowledge,
        lifecycle_policy=configured.lifecycle,
        memory_policy=configured.memory,
        planning_policy=planning_override or configured.planning,
        linguistic_settings=configured.linguistics,
        profiling={**configured.values['profiling'],
                   "output_dir": str(Path(directory) / 'profiles')})
    return SimpleNamespace(app=app, source=source, api=api, provider=provider, domain=domain)
