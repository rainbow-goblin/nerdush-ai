"""Explicit V2 composition root. Construction never polls Telegram or deploys."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nerdush.capabilities.infrastructure.catalog import registration, LANGUAGES
from nerdush.capabilities.infrastructure.commands import COMMANDS, command_intent
from nerdush.capabilities.infrastructure.views import TABLE_BINDINGS
from nerdush.capabilities.runtime import RuntimeCatalog
from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.catalog_resources import CatalogBuildPolicy
from nerdush.contracts.composition import AnswerDocument, SemanticReview, TextOutputBinding
from nerdush.contracts.memory_runtime import SegmentBudget
from nerdush.contracts.planning import PlanningAuthority, BaselineRule
from nerdush.contracts.prompting import CacheLineage, DynamicBlock, PromptAssembly
from nerdush.models.providers import UnderstandingHTTPClient
from nerdush.models.understanding import StructuredUnderstanding
from nerdush.turn.checkpoints import SqliteCheckpointer
from nerdush.turn.graph import LifecyclePorts
from .acquisition import acquisition_policy, prepare_acquisition
from .composition import composition_policy, prepare_answers
from .engines import engine_policy, prepare_engines
from .knowledge import knowledge_policy, prepare_knowledge, connect_knowledge
from nerdush.capabilities.knowledge import registration as knowledge_registration
from .lifecycle import lifecycle_policy, prepare_turn_lifecycle
from .memory import memory_policy, prepare_memory
from .planning import planning_policy, prepare_plan_compiler
from .telegram import prepare_telegram
from .understanding import linguistic_settings, prepare_understanding


class InventoryAuthority:
    def __init__(self, domain, catalog, policy, *, clock):
        self.domain, self.catalog, self.policy, self.clock = domain, catalog, policy, clock
        self.revoked = set()

    async def current(self, scope, actor_id):
        now = self.clock()
        # Stable grant during its explicit 24h epoch; an epoch change revokes in-flight approval.
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        allowed = (scope.tenant_id == self.policy.tenant_id and
            actor_id in {'telegram:user:' + str(n) for n in self.policy.allowed_user_ids} and actor_id not in self.revoked)
        return PlanningAuthority(revision='inventory-read-v2:' + digest([sorted(self.revoked), self.catalog.fingerprint]),
            scope=scope, actor_id=actor_id, catalog_digest=self.catalog.fingerprint, valid_from=start,
            expires_at=start + timedelta(days=1), permission_ids=('infrastructure.read','knowledge.read') if allowed else (),
            capability_ids=('infrastructure','knowledge') if allowed else (), engines=('conversation', 'action', 'evidence_query',
                'investigation', 'consultation', 'provenance', 'clarification') if allowed else ('clarification',),
            consultation_levels=('E2', 'E3', 'E4') if allowed else (), targets=self.domain.targets if allowed else ())


class CommandUnderstanding:
    def __init__(self, understanding, domain):
        self.understanding, self.domain = understanding, domain

    async def understand(self, turn, memory, **options):
        explicit = command_intent(turn, self.domain)
        return explicit if explicit is not None else await self.understanding.understand(turn, memory, **options)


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
        with store.connect() as db:
            keys = [r[0] for r in db.execute("SELECT key FROM telegram_inbox_v1 WHERE status IN ('running','unknown','waiting_approval')")]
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
            report.append({'request_key': key, 'status': item.status, 'receipt': item.receipt is not None})
        return tuple(report)


async def prepare_application(*, directory, config_root, model_dir, domain, providers, profiles,
        classifier_candidates, telegram_policy, token=None, api=None, understanding=None, embeddings=None, clock=lambda: datetime.now(timezone.utc)):
    directory, config_root = Path(directory), Path(config_root)
    if not directory.is_absolute() or not config_root.is_absolute() or not telegram_policy.allowed_user_ids:
        raise ValueError('explicit_runtime_directory_config_and_authorization_required')
    if domain.tenant_id != telegram_policy.tenant_id:
        raise ValueError('runtime_domain_tenant_mismatch')
    settings = linguistic_settings(config_root / 'linguistics.json')
    knowledge = prepare_knowledge(directory=directory, policy=knowledge_policy(config_root / 'knowledge.json'), embeddings=embeddings, clock=clock)
    catalog = RuntimeCatalog((registration(domain, config_root / 'infra-nlp.json'), knowledge_registration(knowledge.source)), CatalogBuildPolicy(
        code_revision='v2-integration-13', linguistic_revision=settings.revision, required_languages=LANGUAGES))
    authority = InventoryAuthority(domain, catalog, telegram_policy, clock=clock)
    acquisition = prepare_acquisition(catalog, directory=directory, authority=authority,
        policy=acquisition_policy(config_root / 'acquisition.json'), clock=clock)
    connect_knowledge(catalog, acquisition=acquisition, clock=clock)
    memory = prepare_memory(directory=directory, artifacts=acquisition.artifacts, policy=memory_policy(config_root / 'memory.json'), clock=clock)
    policy = composition_policy(config_root / 'composition.json').model_copy(update={'profiles': tuple(profiles),
        'table_outputs': TABLE_BINDINGS,
        'text_outputs': tuple(TextOutputBinding(schema_ref='infrastructure.report/v1', language=lang, text_pointer='/' + lang) for lang in LANGUAGES)})
    planning = planning_policy(config_root / 'planning.json')
    expected = {(p.model.profile_class, p.model.consultation_level) for p in planning.engines if p.model.mode == 'plain'}
    if {(p.profile_class, p.consultation_level) for p in policy.profiles} != expected:
        raise ValueError('runtime_profiles_do_not_cover_engine_policy')
    for profile in policy.profiles:
        required = next(p.model.max_output_tokens for p in planning.engines if (p.model.profile_class, p.model.consultation_level) ==
            (profile.profile_class, profile.consultation_level))
        if any(c.output_tokens < required for c in profile.candidates):
            raise ValueError('runtime_candidate_output_insufficient')
    answers = prepare_answers(catalog, artifacts=memory.artifacts, directory=directory, providers=providers, policy=policy, clock=clock)
    if understanding is None:
        adaptive = StructuredUnderstanding(UnderstandingHTTPClient(classifier_candidates, providers))
        understanding = await prepare_understanding(catalog, settings, Path(model_dir), directory / 'understanding.json',
            domain.entities, adaptive=adaptive, default_collection_id=domain.fleet.target_id)
    compiler = prepare_plan_compiler(catalog, planning)
    engines = prepare_engines(catalog, acquisition=acquisition.broker, tools=acquisition.tools,
        artifacts=memory.artifacts, policy=engine_policy(config_root / 'engines.json'), clock=clock)
    lifecycle = prepare_turn_lifecycle(LifecyclePorts(memory.memory, CommandUnderstanding(understanding, domain), compiler,
        engines, answers.composer, answers.validator), catalog=catalog.manifest.summary, planning_policy=planning,
        policy=lifecycle_policy(config_root / 'lifecycle.json'), checkpointer=SqliteCheckpointer(directory / 'graph.sqlite3'), clock=clock)
    telegram = prepare_telegram(directory=directory, policy=telegram_policy, memory=memory.memory, artifacts=memory.artifacts,
        lifecycle=lifecycle, catalog_digest=catalog.fingerprint, authority=authority, budgets=AdmissionBudgets(policy, providers, memory.artifacts),
        api=api, token=token, clock=clock)
    telegram.transport.intake.turn_commands = COMMANDS
    telegram.transport.intake.system_notice = lambda command: (
        'V2 ready; catalog ' + catalog.fingerprint if command == 'system_health' else
        '\n'.join(t.tool_id for r in catalog.manifest.resources for t in r.tools) if command == 'system_tools' else
        '\n'.join(p.profile_class + ': ' + ', '.join(c.model_id for c in p.candidates) for p in policy.profiles))
    return Application(catalog, domain, authority, memory.memory, acquisition, answers, lifecycle, telegram, knowledge)
