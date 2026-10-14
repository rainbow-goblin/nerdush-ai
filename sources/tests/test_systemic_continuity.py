"""Behavioral regressions from the topology100 and inventory42 incidents."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from nerdush.agent.answer_contract import unsupported_numeric_claims
from nerdush.memory.outbox import PersistenceWorker
from nerdush.observability.request_timing import RequestTimingRegistry
from nerdush.telegram.app import schedule_poll
from nerdush.telegram.paging import _compact_grid
from nerdush.topology2.merge import reindex
from nerdush.infrastructure_query.requirements import infer_requirements, requirement_errors

from test_cypher import service as service
from test_infrastructure_engine import settings as settings
from test_topology2_query import environment as environment
from test_topology2_semantic import semantic_graph
from test_agent_service import runtime as runtime


async def test_late_poll_executes_and_reschedules_exactly_once():
    """A real scheduler must execute a poll delayed beyond the old grace period."""
    scheduler = AsyncIOScheduler()
    completed = asyncio.Event()
    class Queue:
        def get_jobs_by_name(self, name):
            return [job for job in scheduler.get_jobs() if job.name == name]
        def run_once(self, callback, *, when, name, job_kwargs):
            scheduler.add_job(callback, 'date', run_date=datetime.now(UTC)+timedelta(seconds=when),
                              name=name, **job_kwargs)
    application = SimpleNamespace(job_queue=Queue())
    async def poll():
        assert schedule_poll(application, poll, when=100, name='persistence-outbox')
        assert not schedule_poll(application, poll, when=100, name='persistence-outbox')
        completed.set()
    schedule_poll(application, poll, when=-2, name='persistence-outbox')
    scheduler.start()
    try:
        await asyncio.wait_for(completed.wait(), 2)
        assert len(application.job_queue.get_jobs_by_name('persistence-outbox')) == 1
    finally:
        scheduler.shutdown(wait=False)


async def test_worker_recovery_cannot_duplicate_active_poll():
    started, release = asyncio.Event(), asyncio.Event()
    async def claim(*args, **kwargs):
        started.set()
        await release.wait()
        return []
    outbox = SimpleNamespace(claim=AsyncMock(side_effect=claim))
    worker = PersistenceWorker(outbox, {}, batch_size=4, reclaim_idle_seconds=30, max_attempts=3)
    task = asyncio.create_task(worker.run_once())
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert worker.health()['running']
        assert (await worker.run_once())['claimed'] == 0
        assert outbox.claim.await_count == 1
    finally:
        release.set()
        await asyncio.wait_for(task, 1)
    assert not worker.health()['running'] and worker.health()['last_completed_at']


def draft(text):
    return SimpleNamespace(content=SimpleNamespace(paragraphs=[text]))


def test_os_number_cannot_confirm_cpu_count_or_another_hosts_count():
    result = {'rows':[{'host':'first', 'os_version':'13', 'cpu_cores':32},
                      {'host':'second', 'cpu_cores':13}]}
    assert unsupported_numeric_claims(draft('first has 13 CPU cores.'), {'r':result})
    assert not unsupported_numeric_claims(draft('first has 32 CPU cores.'), {'r':result})


def test_request_threshold_os_major_and_coverage_are_valid_in_their_own_roles():
    result = {'rows':[{'host':'unit', 'os':'CentOS', 'version':'6.6', 'disks':143}],
              'coverage':{'unknown_filters':13}}
    assert not unsupported_numeric_claims(draft('These servers have more than 50 disks.'), {'r':result},
                                         user_text='Find servers with more than 50 disks.')
    assert not unsupported_numeric_claims(draft('CentOS 6.'), {'r':result})
    assert not unsupported_numeric_claims(draft('13 unknown filters.'), {'r':result})
    assert unsupported_numeric_claims(draft('These servers have 50 disks.'), {'r':result},
                                     user_text='Find servers with more than 50 disks.')


async def test_public_cypher_resolves_host_alias_literals_parameters_and_properties(service, environment):
    host = next(iter(environment[2].hosts.values()))
    host.aliases = ['ceph-node3']
    reindex(environment[2])
    for query, parameters in [
        ("MATCH (h:Host) WHERE h.name='ceph-node3' RETURN h.name AS host", {}),
        ("MATCH (h:Host) WHERE h.name IN $hosts RETURN h.name AS host", {'hosts':['ceph-node3']}),
        ("MATCH (h:Host {name:'ceph-node3'}) RETURN h.name AS host", {}),
    ]:
        result = await service.query(query, parameters=parameters, scope='alias')
        assert result['rows'] == [{'host':host.name}]


def test_monitoring_word_is_contextual_and_target_kind_is_enforced(environment):
    host = next(iter(environment[2].hosts.values()))
    host.aliases = ['monitoring']
    reindex(environment[2])
    repository = environment[0].repository
    assert not infer_requirements('Check monitoring problems across the infrastructure', repository)['target_assets']
    requirements = infer_requirements('Show monitoring’s interfaces', repository)
    assert requirements['target_assets'] == {host.name:host.asset}
    result = {'target_coverage':[host.name], 'column_semantics':{'name':{'owner_kinds':['MonitoringTarget']}}}
    assert 'resolved_host_requires_host_selection' in requirement_errors(requirements, {'r':result}, SimpleNamespace())


def test_semantic_profile_preserves_reported_cpu_unknown_topology_and_network_serial():
    graph = semantic_graph()
    host = next(iter(graph.hosts.values()))
    from nerdush.topology2.records import Cpu, Chassis
    host.hardware.cpu = Cpu(vcpus=80)
    host.hardware.chassis = Chassis(serial='network-serial')
    reindex(graph)
    profile = graph.indexes.semantic.view.hosts[host.name]
    assert profile.reported_logical_cpus == 80
    assert profile.physical_cores is None and profile.logical_threads is None
    assert profile.hardware_serial == 'network-serial'
    assert graph.indexes.semantic.view.hosts['node3'].os_major == 13


def test_interface_subnets_survive_missing_network_id_and_ambiguous_lldp_alias():
    graph = semantic_graph()
    first, second = list(graph.hosts.values())[:2]
    first.aliases = second.aliases = ['ambiguous-peer']
    from nerdush.topology2.class_factory import from_mapping
    first.network = from_mapping(type(first.network), {'interfaces':{'eno1':{'name':'eno1','addresses':{'192.0.2.12':{'prefix':24}}}}})
    reindex(graph)
    assert 'ambiguous-peer' not in graph.indexes.semantic.aliases
    rows = [row for row in graph.indexes.semantic.view.subnets.values() if row.interface == 'eno1']
    assert [(row.address, row.cidr, row.source) for row in rows] == [('192.0.2.12','192.0.2.0/24','interface_address_prefix')]


async def test_budget_failure_after_acquisition_delivers_verified_rows(runtime, monkeypatch):
    agent, model, _, _ = runtime
    model.query = True
    original = type(model)._generate
    attempts = 0
    def generate(self, *args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            from nerdush.agent.budget_middleware import ModelInputBudgetExceeded
            raise ModelInputBudgetExceeded('exhausted after acquisition')
        return original(self, *args, **kwargs)
    monkeypatch.setattr(type(model), '_generate', generate)
    answer = await agent.respond('budget:retained', 'Show hosts in a table', request_id='retained-budget')
    assert all(host in answer for host in ('alpha','beta','gamma'))
    assert sum(table.rows for table in answer.tables) == 3
    assert agent.request_timings.thread_summary('budget:retained')['contract_failed'] == 0


def test_category_count_cannot_be_confirmed_by_a_cpu_count():
    result = {'rows':[{'device_type':'switch','cpu_cores':5}, {'device_type':'switch','cpu_cores':8}],
              'query_complete':True}
    assert unsupported_numeric_claims(draft('There are 5 switches.'), {'r':result})
    assert not unsupported_numeric_claims(draft('There are 2 switches.'), {'r':result})


async def test_semantic_query_retains_canonical_target_coverage(service):
    from nerdush.topology2.repository import ResidentGraph
    service.repository._resident = ResidentGraph(semantic_graph(), 'semantic-scope', '2026-10-14T00:00:00Z')
    result = await service.query("MATCH (s:SemanticStorageFact) WHERE s.host='pve1' RETURN s.host AS host,s.kind AS kind", scope='semantic')
    assert result['target_coverage'] == ['pve1']
    assert result['column_semantics']['host']['owner_kinds'] == ['Host']
    assert len(result['rows']) == 2


async def test_group_count_keeps_entity_grain_instead_of_counting_display_groups(service):
    from nerdush.topology2.repository import ResidentGraph
    graph = semantic_graph()
    for host in graph.hosts.values():
        host.device_type = 'server'
    reindex(graph)
    service.repository._resident = ResidentGraph(graph, 'group-count', '2026-10-14T00:00:00Z')
    result = await service.query('MATCH (h:Host) RETURN h.device_type AS device_type,count(h) AS count', scope='count')
    assert result['rows'] == [{'device_type':'server','count':4}]
    assert result['column_semantics']['count']['aggregation']['kind'] == 'Host'
    assert not unsupported_numeric_claims(draft('There are 4 servers.'), {'r':result})
    assert unsupported_numeric_claims(draft('There is 1 server.'), {'r':result})


def test_failed_request_usage_is_included_once_in_existing_registry():
    registry = RequestTimingRegistry()
    registry.start('failed', 'thread')
    registry.finish('failed', success=False, usage={'calls':2, 'total_tokens':110595})
    assert registry.finish('failed', success=False, usage={'calls':2, 'total_tokens':110595}) is None
    assert registry.thread_usage('thread') == {'calls':2, 'total_tokens':110595}


def test_compact_comparison_never_turns_model_names_into_indistinguishable_prefixes():
    assert _compact_grid(['Host','Hardware model'], [['a','RS720-E9-RS24-U'],['b','RS700-E9-RS12']], 12) is None
