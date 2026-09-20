from tests.redis_support import redis_backend
from pathlib import Path
from types import SimpleNamespace

from nerdush.app.memory import prepare_memory
from nerdush.app.configuration import read_configuration
from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.cache import CacheObservation, CacheReport
from nerdush.contracts.engines import ArtifactWrite
from nerdush.contracts.identity import ArtifactRef
from nerdush.contracts.memory_runtime import (ArchivePassport, CommitContext, ConversationArchive, MemoryCatalog,
    MemoryDynamics, MemoryJob, MemoryRecord, SegmentBudget)
from nerdush.contracts.outcome import ValidatedOutcome
from nerdush.contracts.persistence import TurnCommit
from nerdush.evidence.store import RedisArtifactStore
from tests.contracts.fixtures import NOW, fixture as contract_fixture

ROOT = Path(__file__).resolve().parents[2]


def policy(**changes):
    value = read_configuration(ROOT / 'sources/config.yml').memory
    return value.model_copy(update=changes)


def services(directory, *, config=None, artifacts=None, now=None):
    now = now or [NOW]
    artifacts = artifacts or RedisArtifactStore(redis_backend(Path(directory) / 'evidence.redis'))
    prepared = prepare_memory(storage=redis_backend(Path(directory)), artifacts=artifacts, policy=config or policy(), clock=lambda: now[0])
    return SimpleNamespace(memory=prepared.memory, artifacts=prepared.artifacts, now=now, f=contract_fixture())


async def commit_input(h, snapshot=None, n=0, *, text=None):
    snapshot = snapshot or await h.memory.open(h.f.scope)
    turn = h.f.turn.model_copy(update={'scope': snapshot.scope, 'turn_id': 'memory-turn:' + str(n),
        'request_key': 'memory-request:' + str(n), 'user_text': text or f'Exact question {n}\n',
        'memory_snapshot_digest': snapshot.fingerprint()})
    draft = h.f.draft.model_copy(update={'scope': turn.scope, 'turn_id': turn.turn_id,
        'text': f'Validated answer {n}\n', 'evidence_refs': (), 'attachments': ()})
    verdict = h.f.validation.model_copy(update={'turn_id': turn.turn_id, 'draft_digest': draft.fingerprint()})
    outcome = ValidatedOutcome(draft=draft, validation=verdict)
    commit = TurnCommit(input=turn, outcome=outcome, expected_memory_digest=snapshot.fingerprint())
    intent = h.f.intent.model_copy(update={'scope': turn.scope, 'turn_id': turn.turn_id, 'input_digest': turn.fingerprint()})
    ref = await h.artifacts.retain(ArtifactWrite(scope=turn.scope, operation_key='audit:' + turn.request_key + ':' + turn.fingerprint(),
        data_type='answer_validation', payload=JsonObject.from_value('nerdush.answer-validation-audit/v1', {
            'verdict': verdict.model_dump(mode='json')})))
    return commit, CommitContext(intent=intent, validation_audit=ref)


async def append(h, n=0):
    snapshot = await h.memory.load(h.f.scope)
    commit, context = await commit_input(h, snapshot, n)
    receipt = await h.memory.commit(commit, context=context)
    return await h.memory.load(h.f.scope), receipt


def memory_roots(f):
    archive = ConversationArchive(scope=f.scope, kind='segment', segment_id=f.memory.segment_id,
        closed_at=NOW, turns=f.memory.turns)
    ref = ArtifactRef(scope=f.scope, artifact_id='memory:fixture', data_type='memory_archive',
        schema_ref=archive.schema_id, content_digest=JsonObject.from_value(archive.schema_id, archive.model_dump(mode='json')).fingerprint())
    passport = ArchivePassport(archive=ref, kind='segment', segment_id=archive.segment_id,
        turn_ids=tuple(t.turn_id for t in archive.turns), first_sequence=archive.turns[0].sequence,
        last_sequence=archive.turns[-1].sequence, transcript_digest=digest([t.model_dump(mode='json') for t in archive.turns]))
    record = MemoryRecord(commit=f.commit, receipt=f.persisted,
        context=CommitContext(intent=f.intent, validation_audit=f.ref('audit')))
    budget = SegmentBudget(scope=f.scope, snapshot_digest=f.memory.fingerprint(), provider_id='fixture', model_id='fixture',
        measured_input_tokens=100, input_budget_tokens=1000)
    job = MemoryJob(scope=f.scope, job_id='archive:fixture', kind='archive', payload=JsonObject.from_value('job/v1', {}))
    cache = CacheObservation(operation_key='fixture', attempt=0, lineage=f.prompt.lineage,
        prompt_digest=f.prompt.fingerprint(), logical_prefix_digest=f.prompt.logical_prefix_digest,
        prefix_parts=(digest('A'),), common_prefix_parts=0)
    report = CacheReport(attempts=0, reported_samples=0, unknown_usage_samples=0,
        reported_input_tokens=0, reported_cached_tokens=0, cached_fraction=None)
    return (policy(), record, MemoryDynamics(), MemoryCatalog(scope=f.scope, segment_id=f.memory.segment_id),
            archive, passport, budget, job, cache, report)
