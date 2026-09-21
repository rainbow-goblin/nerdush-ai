"""Explicit V2 composition root. Construction never polls Telegram or deploys."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nerdush.capabilities.infrastructure.catalog import registration, LANGUAGES
from nerdush.capabilities.infrastructure.commands import FAST_COMMANDS, fast_command
from nerdush.capabilities.infrastructure.views import TABLE_BINDINGS
from nerdush.capabilities.infrastructure.query import InfrastructureQueries
from nerdush.capabilities.infrastructure.snapshots import SnapshotStore
from nerdush.capabilities.runtime import RuntimeCatalog
from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.catalog_resources import CatalogBuildPolicy
from nerdush.contracts.composition import AnswerDocument, TextOutputBinding
from nerdush.contracts.memory_runtime import SegmentBudget
from nerdush.contracts.planning import PlanningAuthority
from nerdush.contracts.prompting import CacheLineage, DynamicBlock, PromptAssembly
from nerdush.models.providers import UnderstandingHTTPClient
from nerdush.models.understanding import StructuredUnderstanding
from nerdush.nlp.language import LanguageDetector
from nerdush.turn.checkpoints import RedisCheckpointer
from nerdush.turn.graph import LifecyclePorts
from .acquisition import prepare_acquisition
from .composition import prepare_answers
from .engines import prepare_engines
from .knowledge import prepare_knowledge, connect_knowledge
from nerdush.capabilities.knowledge import registration as knowledge_registration
from .lifecycle import prepare_turn_lifecycle
from .memory import prepare_memory
from .planning import prepare_plan_compiler
from .telegram import prepare_telegram
from .understanding import prepare_understanding


class InventoryAuthority:
    def __init__(self, domain, catalog, policy, *, clock, web=False):
        self.domain, self.catalog, self.policy, self.clock = domain, catalog, policy, clock
        self.web = web
        self.revoked = set()

    async def current(self, scope, actor_id):
        now = self.clock()
        # Stable grant during its explicit 24h epoch; an epoch change revokes in-flight approval.
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        allowed = (scope.tenant_id == self.policy.tenant_id and
            actor_id in {'telegram:user:' + str(n) for n in self.policy.allowed_user_ids} and actor_id not in self.revoked)
        return PlanningAuthority(revision='inventory-read-v2:' + digest([sorted(self.revoked), self.catalog.fingerprint,
            [t.model_dump(mode='json') for t in self.domain.targets]]),
            scope=scope, actor_id=actor_id, catalog_digest=self.catalog.fingerprint, valid_from=start,
            expires_at=start + timedelta(days=1), permission_ids=('infrastructure.read','knowledge.read',*(('knowledge.web',) if self.web else ())) if allowed else (),
            capability_ids=('infrastructure','knowledge') if allowed else (), engines=('conversation', 'action', 'evidence_query',
                'investigation', 'consultation', 'provenance', 'clarification') if allowed else ('clarification',),
            consultation_levels=('E2', 'E3', 'E4') if allowed else (), targets=self.domain.targets if allowed else ())


class CommandUnderstanding:
    def __init__(self, understanding, domain):
        self.understanding, self.domain = understanding, domain

    async def understand(self, turn, memory, **options):
        return await self.understanding.understand(turn, memory, **options)


class AdmissionBudgets:
    """Same provider serialization for A/C/D/E, plus an explicit dynamic reserve.

    Full evidence/plan/schema preflight still runs in the common prompt assembler.
    Rollover cannot delete raw data or make an oversized single request fit.
    """
    def __init__(self, policy, providers, artifacts, *, suffix_reserve=8192):
        self.policy, self.providers, self.artifacts, self.reserve = policy, providers, artifacts, suffix_reserve

    async def measure(self, message, snapshot):
        values = []
        candidates = {}
        for profile in self.policy.profiles:
            for c in profile.candidates:
                key = (c.provider_id, c.model_id)
                if key not in candidates or c.input_tokens < candidates[key].input_tokens:
                    candidates[key] = c
        stable = '' if snapshot.stable_catalog is None else (await self.artifacts.read(snapshot.scope, snapshot.stable_catalog)).encoded
        schema = JsonObject.from_value('nerdush.answer-document/v1', AnswerDocument.model_json_schema())
        for candidate in candidates.values():
            prompt = PromptAssembly(turn_id='admission:' + digest(message.request_key),
                lineage=CacheLineage(scope=snapshot.scope, provider_id=candidate.provider_id, model_id=candidate.model_id,
                    system_version=self.policy.system_version, tool_surface_version='answer-none-v1', segment_id=snapshot.segment_id,
                    stable_snapshot_id=snapshot.stable_snapshot_id), system_text=self.policy.system_text,
                stable_catalog_text=stable, history=snapshot.turns,
                current_user_text=message.user_text, dynamic_suffix=(DynamicBlock(kind='memory', text=snapshot.dynamic_state.encoded),),
                estimated_input_tokens=0, input_budget_tokens=candidate.input_tokens, output_budget_tokens=candidate.output_tokens,
                context_window_tokens=candidate.context_tokens)
            measured = self.providers[candidate.provider_id].count_input(prompt, schema) + self.reserve
            values.append(SegmentBudget(scope=snapshot.scope, snapshot_digest=snapshot.fingerprint(),
                provider_id=candidate.provider_id, model_id=candidate.model_id, measured_input_tokens=measured, input_budget_tokens=candidate.input_tokens))
        return tuple(values)


@dataclass(frozen=True)
class Application:
    catalog: object
    domain: object
    authority: object
    memory: object
    acquisition: object
    answers: object
    lifecycle: object
    telegram: object
    knowledge: object

    async def recover(self):
        """Receipt/pending-interrupt reconciliation only; no uncertain action replay."""
        store = self.telegram.transport.store
        keys = store.recoverable()
        from nerdush.transport.telegram.service import identity
        report = []
        for key in keys:
            item = await self.telegram.transport.recover_committed(key)
            if item.request is not None and item.receipt is None:
                try:
                    # run() returns an existing terminal/paused checkpoint; it refuses running state.
                    state = await self.lifecycle.inspect(identity(item))
                    if state is not None and state.status == 'waiting_approval':
                        state = await self.lifecycle.run(item.request)
                        item = await self.telegram.transport._result(item, state)
                except ValueError:
                    pass
            if item.status in {'running', 'unknown'}:
                item = await self.telegram.transport.reconcile_unresolved(key)
            report.append({'request_key': key, 'status': item.status, 'receipt': item.receipt is not None})
        return tuple(report)


async def prepare_application(*, storage, directory, model_dir,
        nlp_actions_directory, nlp_datasets_directory, nlp_evidence_directory,
        nlp_tool_catalog_file, nlp_compiled_catalog_file,
        domain, providers, profiles, classifier_candidates, telegram_policy,
        acquisition_policy, composition_policy, engine_policy, knowledge_policy,
        lifecycle_policy, memory_policy, planning_policy, linguistic_settings,
        profiling, token=None, api=None, understanding=None, embeddings=None,
        web_search=None, classifier_comparison_candidates=(),
        classifier_comparison_max_pending=1, classifier_context_policy=None,
        classifier_semantic_cache_enabled=False, classifier_semantic_cache_policy=None,
        clock=lambda: datetime.now(timezone.utc)):
    from nerdush.storage.redis import RedisBackend, RedisBackends
    if isinstance(storage, RedisBackend):
        # Test/application embedding may deliberately share one isolated DB.
        storage = RedisBackends(storage, storage, storage, storage, storage)
    if not isinstance(storage, RedisBackends):
        raise ValueError('explicit_role_redis_backends_required')
    directory = Path(directory)
    nlp_paths = tuple(Path(value) for value in (nlp_actions_directory,
        nlp_datasets_directory, nlp_evidence_directory, nlp_tool_catalog_file,
        nlp_compiled_catalog_file))
    if (not directory.is_absolute() or not Path(model_dir).is_absolute()
            or any(not path.is_absolute() for path in nlp_paths)
            or not telegram_policy.allowed_user_ids):
        raise ValueError('explicit_runtime_nlp_paths_and_authorization_required')
    if domain.tenant_id != telegram_policy.tenant_id:
        raise ValueError('runtime_domain_tenant_mismatch')
    if domain.queries is None:
        domain.queries = InfrastructureQueries(domain,SnapshotStore(storage.runtime.child('infrastructure'),domain.tenant_id))
    retained = domain.queries.store.read(domain.tenant_id)
    if retained:
        from nerdush.capabilities.infrastructure.protocols import Asset
        # Explicit credentials/locators still come from current operator configuration.
        # Snapshots restore observations, not retired secrets or access configuration.
        from dataclasses import replace
        previous = {a['name']:a for a in retained['assets']}
        restored = tuple(replace(a,hardware=previous[a.name]['hardware'],observed_at=previous[a.name]['observed_at'])
            if a.name in previous and previous[a.name]['observed_at'] > a.observed_at else a for a in domain.assets.values())
        monitored = tuple(Asset(a['name'],address=a['address'],groups=tuple(a['groups'])) for a in previous.values()
            if a['name'] not in domain.assets and a['platform']=='checkmk')
        domain.replace_assets((*restored,*monitored))
    settings = linguistic_settings
    knowledge = prepare_knowledge(storage=storage.vector, policy=knowledge_policy,
                                  embeddings=embeddings, clock=clock)
    catalog = RuntimeCatalog((registration(domain,
        actions_directory=nlp_paths[0], datasets_directory=nlp_paths[1],
        evidence_directory=nlp_paths[2], tool_catalog_file=nlp_paths[3]),
        knowledge_registration(knowledge.source,web_search)), CatalogBuildPolicy(
        code_revision='v2-main', linguistic_revision=settings.revision,
        required_languages=LANGUAGES))
    authority = InventoryAuthority(domain, catalog, telegram_policy, clock=clock,web=web_search is not None)
    acquisition = prepare_acquisition(catalog, storage=storage.runtime,
        authority=authority, policy=acquisition_policy, clock=clock)
    connect_knowledge(catalog, acquisition=acquisition, clock=clock)
    memory = prepare_memory(storage=storage.memory, artifacts=acquisition.artifacts,
                            policy=memory_policy, clock=clock)
    if embeddings is not None and knowledge.source.policy.search.embedding is not None:
        from .archive_search import ArchiveSearch
        memory.memory.archive_search = ArchiveSearch(storage.vector,
            policy=knowledge.source.policy, embeddings=embeddings, clock=clock)
    policy = composition_policy.model_copy(update={'profiles': tuple(profiles),
        'table_outputs': TABLE_BINDINGS,
        'text_outputs': tuple(TextOutputBinding(schema_ref='infrastructure.report/v1', language=lang, text_pointer='/' + lang) for lang in LANGUAGES)})
    planning = planning_policy
    expected = {(p.model.profile_class, p.model.consultation_level) for p in planning.engines if p.model.mode == 'plain'}
    if {(p.profile_class, p.consultation_level) for p in policy.profiles} != expected:
        raise ValueError('runtime_profiles_do_not_cover_engine_policy')
    for profile in policy.profiles:
        required = next(p.model.max_output_tokens for p in planning.engines if (p.model.profile_class, p.model.consultation_level) ==
            (profile.profile_class, profile.consultation_level))
        if any(c.output_tokens < required for c in profile.candidates):
            raise ValueError('runtime_candidate_output_insufficient')
    answers = prepare_answers(catalog, artifacts=memory.artifacts,
        storage=storage.runtime, providers=providers, policy=policy, clock=clock)
    if understanding is None:
        semantic_cache = None
        if classifier_semantic_cache_enabled:
            if embeddings is None or classifier_semantic_cache_policy is None:
                raise ValueError('classifier_semantic_cache_requires_embeddings_and_policy')
            from nerdush.models.semantic_cache import SemanticMeaningCache
            semantic_cache = SemanticMeaningCache(
                storage.vector.child('classifier-meaning-cache'), embeddings,
                classifier_semantic_cache_policy)
        adaptive = StructuredUnderstanding(UnderstandingHTTPClient(classifier_candidates, providers,
            comparison_candidates=classifier_comparison_candidates,
            comparison_max_pending=classifier_comparison_max_pending,
            history_turns=(3 if classifier_context_policy is None
                           else classifier_context_policy.history_turns),
            assistant_text_limit_chars=(512 if classifier_context_policy is None
                                        else classifier_context_policy.assistant_text_limit_chars),
            semantic_cache=semantic_cache))
        understanding = await prepare_understanding(catalog, settings, Path(model_dir), nlp_paths[4],
            domain.entities, adaptive=adaptive, default_collection_id=domain.fleet.target_id)
    compiler = prepare_plan_compiler(catalog, planning)
    engines = prepare_engines(catalog, acquisition=acquisition.broker, tools=acquisition.tools,
        artifacts=memory.artifacts, policy=engine_policy, clock=clock)
    lifecycle = prepare_turn_lifecycle(LifecyclePorts(memory.memory, CommandUnderstanding(understanding, domain), compiler,
        engines, answers.composer, answers.validator), catalog=catalog.manifest.summary, planning_policy=planning,
        policy=lifecycle_policy,
        checkpointer=RedisCheckpointer(storage.checkpoint.child('graph')), clock=clock)
    telegram = prepare_telegram(storage=storage.session, policy=telegram_policy,
        memory=memory.memory, artifacts=memory.artifacts,
        lifecycle=lifecycle, catalog_digest=catalog.fingerprint, authority=authority, budgets=AdmissionBudgets(policy, providers, memory.artifacts),
        api=api, token=token, clock=clock,
        language_detector=LanguageDetector(settings))
    telegram.transport.intake.turn_commands = frozenset()
    telegram.transport.intake.fast_commands = FAST_COMMANDS | {"hello"}
    telegram.transport.intake.fast_command = lambda command, argument, language: fast_command(
        command, argument, language, domain)
    from nerdush.observability.profiling import ProfilerService
    from nerdush.observability.requests import RequestTimings
    from .profiling import ProfileCommand
    timings = RequestTimings(storage.runtime.child('timings'))
    telegram.transport.timings = timings
    telegram.transport.model_cache = answers.models.journal.cache
    telegram.transport.intake.profile_command = ProfileCommand(ProfilerService(
        enabled=profiling['enabled'], output_dir=profiling['output_dir'],
        default_clock=profiling['default_clock'], default_top=profiling['default_top']), timings)
    return Application(catalog, domain, authority, memory.memory, acquisition, answers, lifecycle, telegram, knowledge)
