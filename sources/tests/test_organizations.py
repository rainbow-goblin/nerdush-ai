"""Organization boundaries across configured access, native identity and existing services."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fakeredis.aioredis import FakeRedis

from nerdush.bootstrap import build_container
from nerdush.config import OrganizationSettings, TelegramUserSettings
from nerdush.memory.sessions import SessionRepository
from nerdush.network import NetworkDiscoveryService
from nerdush.organization import (
    OrganizationService, organization_id, organization_scope, scoped_job, thread_scope,
)
from nerdush.telegram.access import authorized_update, scoped_handler
from nerdush.telegram.handlers import _conversation_id
from nerdush.topology2.class_factory import default_declaration, from_mapping
from nerdush.topology2.dump import as_tree
from nerdush.topology2.identity import EntityReference
from nerdush.topology2.merge import reindex
from nerdush.topology2.query_common import QueryError
from nerdush.topology2.records import Host, Snapshot
from nerdush.topology2.repository import ResidentGraph

from test_entity_reference_consumers import service
from test_infrastructure_engine import settings as settings
from test_topology2_semantic import asset, host
from test_topology_consistency import graph_view


def multi_settings(settings):
    result = settings.model_copy(deep=True)
    result.organizations['evogene'].telegram.allowed_chat_ids = {11}
    result.telegram.allowed_user_ids = set()
    result.telegram.users = {7: TelegramUserSettings.model_validate({
        'memberships': {'evogene': {}, 'second': {}}})}
    result.organizations['second'] = OrganizationSettings.model_validate({
        'name': 'Second', 'telegram': {'allowed_chat_ids': [22]},
        'infrastructure': {'checkmk': {'livestatus_socket': '/second/live'}, 'topology': {
            'collectors': {'check_mk': True}, 'ansible_inventory_baseline': '/second/hosts',
            'runtime_inventory_path': '/second/ansible-hosts', 'inventory_lock_path': '/second/.ansible-hosts.lock',
        }}})
    result.organization_bindings_are_valid()
    return result


def native_graph(owner='evogene', generation='g1', *, hosts=True):
    data = {
        'organization': {'id': owner, 'name': owner,
            'network_domains': {'lan': {'id': 'lan', 'name': 'LAN', 'kind': 'lan'},
                                'vpc': {'id': 'vpc', 'name': 'VPC', 'kind': 'vpc'}}},
        'network_domain_id': 'lan',
        'hosts': {asset(1): host(1, 'worker', checkmk_address='192.0.2.7',
            network={'interfaces': {'eth0': {'name': 'eth0', 'addresses': {'192.0.2.7': {'prefix': 24}}}}})} if hosts else {},
        'subnets': {domain: {'cidr': '192.0.2.0/24', 'declaration': 'configured',
                    'network_id': domain, 'network_domain_id': domain} for domain in ('lan', 'vpc')},
        'gcp': {'acquisition': {'state': 'ok'}, 'projects': {'p': {'project_number': '42', 'project_id': 'project', 'name': 'project'}},
            'resources': {'vm': {'full_name': '//compute.googleapis.com/projects/project/zones/z/instances/worker',
                'native_id': '900', 'asset_type': 'compute.googleapis.com/Instance', 'name': 'worker'}}},
        'kubernetes': {'acquisition': {'state': 'ok'}, 'clusters': {cluster: {'id': cluster, 'name': cluster, 'objects': {
            'node': {'uid': 'node-uid', 'name': 'worker', 'kind': 'Node'},
            'pod': {'uid': 'pod-uid', 'name': 'workload', 'namespace': 'ns', 'kind': 'Pod'},
        }} for cluster in ('one', 'two')}}}
    snapshot = from_mapping(Snapshot, data)
    reindex(snapshot, generation=generation)
    return snapshot


def token(snapshot, record):
    return snapshot.indexes.entities.tokens_for(record)[0]


@pytest.mark.parametrize('compact', [False, True])
@pytest.mark.parametrize('domain', [None, 'lan', 'vpc'])
def test_dump_roundtrip_preserves_default_routing_scope_and_membership(compact, domain):
    snapshot = native_graph()
    snapshot.network_domain_id = domain
    reindex(snapshot, generation='g1')
    tree = as_tree(snapshot, compact=compact)
    assert ('network_domain_id' in tree['root']) == (domain is not None)
    restored = from_mapping(Snapshot, tree['root'])
    reindex(restored, generation='g1')
    assert restored.network_domain_id == domain
    assert as_tree(restored, compact=compact) == tree
    assert restored.indexes.report()['entities'] == snapshot.indexes.report()['entities']
    assert restored.indexes.report()['semantic'] == snapshot.indexes.report()['semantic']
    view = graph_view(restored)
    assert sum(len(view.neighbors(node, ['IN_SUBNET'], 'out')) for node in view.scan('Interface')) == (0 if domain is None else 1)
    assert ('network_scope_unknown' in {issue['code'] for issue in view.issues}) == (domain is None)


def test_configured_memberships_preserve_evogene_history(settings):
    org = settings.organizations['evogene']
    assert org.conversation_namespace == 'telegram'
    assert not settings.telegram.allowed_user_ids
    assert settings.telegram.users
    assert all(settings.organizations_for_user(user_id) == ['evogene'] for user_id in settings.telegram.users)
    assert not settings.telegram.allowed_chat_ids
    assert settings.organization_for_thread('telegram:11:0:7:session') == 'evogene'


@pytest.mark.parametrize('conflict', ['chat', 'namespace', 'global_owner', 'inventory'])
def test_configuration_rejects_ambiguous_ownership(settings, conflict):
    configured = multi_settings(settings)
    first, second = configured.organizations.values()
    if conflict == 'chat':
        second.telegram.allowed_chat_ids = first.telegram.allowed_chat_ids
    elif conflict == 'namespace':
        second.conversation_namespace = first.conversation_namespace
    elif conflict == 'global_owner':
        second.infrastructure.use_global_configuration = True
    else:
        second.infrastructure.topology.collectors.__pydantic_extra__['ansible_facts'] = True
        second.infrastructure.topology.runtime_inventory_path = configured.topology.runtime_inventory_path
    with pytest.raises(ValueError):
        configured.organization_bindings_are_valid()


def test_private_membership_and_group_binding_control_access(settings):
    configured = multi_settings(settings)
    user = SimpleNamespace(id=7)
    for chat_type, chat_id in (('private', 7), ('supergroup', 11)):
        assert authorized_update(configured, user, SimpleNamespace(id=chat_id, type=chat_type))
        assert not authorized_update(configured, user, SimpleNamespace(id=99, type=chat_type))
    assert not authorized_update(configured, SimpleNamespace(id=8), SimpleNamespace(id=11, type='private'))
    configured.organizations['evogene'].telegram.allowed_chat_ids.clear()
    assert not authorized_update(configured, user, SimpleNamespace(id=11, type='supergroup'))
    assert authorized_update(configured, user, SimpleNamespace(id=7, type='private'))


@pytest.mark.asyncio
async def test_concurrent_updates_and_outbox_restore_scope_without_new_history(settings):
    configured = multi_settings(settings)
    seen = []
    async def callback(update, context):
        await asyncio.sleep(0)
        seen.append((organization_id(), _conversation_id(update)))
    wrapped = scoped_handler(configured, callback)
    def update(chat):
        return SimpleNamespace(effective_user=SimpleNamespace(id=7),
            effective_chat=SimpleNamespace(id=chat, type='supergroup'),
            effective_message=SimpleNamespace(message_thread_id=0), callback_query=None)
    await asyncio.gather(wrapped(update(11), None), wrapped(update(22), None), wrapped(update(99), None))
    assert set(seen) == {('evogene', 'telegram:11:0:7'), ('second', 'second:22:0:7')}
    async def archived(payload):
        return organization_id()
    worker = scoped_job(configured, archived)
    assert await worker({'schema_version': 'v3', 'thread_id': 'telegram:11:0:7:session'}) == 'evogene'
    assert await worker({'schema_version': 'v3', 'thread_id': 'second:22:0:7:session'}) == 'second'
    with pytest.raises(PermissionError), organization_scope('evogene'):
        await worker({'schema_version': 'v3', 'thread_id': 'second:22:0:7:session'})
    with pytest.raises(PermissionError), thread_scope(configured, 'unknown:1:0:7:session'):
        pass
    assert organization_id() is None


@pytest.mark.asyncio
async def test_service_dispatch_and_caches_are_isolated(settings):
    class Source:
        def __init__(self, value):
            self.value = value
        async def read(self):
            await asyncio.sleep(0)
            return self.value
    proxy = OrganizationService({k: SimpleNamespace(source=Source(k)) for k in ('evogene', 'second')}, 'source')
    read = proxy.read  # Register callback before a request scope exists.
    async def request(owner):
        with organization_scope(owner):
            return await read()
    assert await asyncio.gather(request('evogene'), request('second')) == ['evogene', 'second']
    with pytest.raises(PermissionError):
        await read()
    redis = FakeRedis()
    first = NetworkDiscoveryService(redis, settings.network_discovery, organization_id='evogene')
    second = NetworkDiscoveryService(redis, settings.network_discovery, organization_id='second')
    a, b = first._nmap_host_cache_key('NET8', 'fast', '192.0.2.7'), second._nmap_host_cache_key('NET8', 'fast', '192.0.2.7')
    assert a != b
    await redis.set(a, 'first')
    assert await redis.get(b) is None
    moved = settings.network_discovery.model_copy(deep=True)
    for network in moved.networks:
        network.network_domain_id = 'other-routing-domain'
    moved_service = NetworkDiscoveryService(redis, moved, organization_id='evogene')
    assert moved_service._nmap_host_cache_key('NET8', 'fast', '192.0.2.7') != a
    assert moved_service.FPING_CACHE_PREFIX != first.FPING_CACHE_PREFIX
    configured = multi_settings(settings)
    assert configured.for_organization('evogene').topology.redis_prefix != configured.for_organization('second').topology.redis_prefix
    assert configured.for_organization('second').checkmk.livestatus_socket == '/second/live'
    assert not configured.for_organization('second').dns_resolution.enabled
    await redis.aclose()


@pytest.mark.asyncio
async def test_unconfigured_native_domain_is_unknown_not_an_empty_success(settings):
    snapshot = from_mapping(Snapshot, {'organization': {'id': 'evogene', 'name': 'Evogene'}})
    reindex(snapshot, generation='g1')
    infra = service(settings, snapshot, default_declaration())
    result = await infra.query('MATCH (n:KubernetesObject) RETURN count(n) AS objects', scope='turn')
    assert not result['query_complete']
    assert any(issue['source'] == 'kubernetes' and issue['message'] == 'not_configured' for issue in result['issues'])
    # Independent infrastructure queries are not marked failed by an optional domain.
    result = await infra.query('MATCH (h:Host) RETURN count(h) AS hosts', scope='other')
    assert result['query_complete']


@pytest.mark.asyncio
@pytest.mark.parametrize('has_connection', [True, False])
async def test_fresh_checkmk_uses_organization_connection_independently_of_static_switch(settings, monkeypatch, has_connection):
    configured = multi_settings(settings)
    sources = configured.organizations['second'].infrastructure
    sources.topology = configured.topology.model_copy(deep=True, update={
        'ansible_inventory_baseline': '/second/hosts',
        'runtime_inventory_path': '/second/ansible-hosts',
        'inventory_lock_path': '/second/.ansible-hosts.lock',
    })
    sources.topology.collectors.check_mk = False
    sources.topology.network_domain_id = None
    if not has_connection:
        sources.checkmk = None
    configured.agent.context_broker.collector_sources.checkmk = True
    configured.agent.livestatus_query.enabled = True
    configured.organization_bindings_are_valid()
    monkeypatch.setattr('nerdush.bootstrap.secure_private_keys', lambda _: None)
    built = build_container(configured)
    try:
        bundle = built.organizations['second']
        assert bundle.topology2.live_enabled is has_connection
        assert (bundle.infrastructure_service.live is not None) is has_connection
        assert bundle.infrastructure_service.enabled('checkmk') is has_connection
    finally:
        await built.redis.close()


@pytest.mark.asyncio
async def test_native_fields_keep_selected_source_time_and_foreign_links_do_not_bind(settings):
    snapshot, foreign = native_graph(), native_graph('second')
    value = snapshot.kubernetes.clusters['one'].objects['pod']
    from nerdush.topology2.records import Resolution
    resolution = from_mapping(Resolution, {'branches': {'$record': {'origins': {
        'name': {'source': 'kubernetes', 'observed_at': '2026-10-25T01:00:00+00:00', 'state': 'ok'}
    }}}})
    value = replace(value, resolution=resolution,
        node_reference=token(foreign, foreign.kubernetes.clusters['one'].objects['node']))
    snapshot.kubernetes.clusters['one'].objects['pod'] = value
    reindex(snapshot, generation='g1')
    infra = service(settings, snapshot, default_declaration())
    result = await infra.query("MATCH (n:KubernetesObject {kind:'Pod'}) RETURN n.name AS name", scope='turn')
    assert any(group.get('source_observed_at') == '2026-10-25T01:00:00+00:00'
               for group in result['observations']['groups'].values())
    view = graph_view(snapshot)
    pod = next(n for n in view.scan('KubernetesObject') if n.value is value)
    assert view.neighbors(pod, ['SCHEDULED_ON'], 'out') == []
    assert any(issue['code'] == 'unresolved_entity_reference' for issue in view.issues)


@pytest.mark.asyncio
async def test_refresh_failure_keeps_other_organization_available():
    from nerdush.telegram.app import topology_operation
    seen = []
    async def fail():
        seen.append(organization_id())
        raise RuntimeError('source unavailable')
    async def success():
        seen.append(organization_id())
        return 'second generation'
    container = SimpleNamespace(organizations={
        'evogene': SimpleNamespace(topology2=SimpleNamespace(refresh=fail)),
        'second': SimpleNamespace(topology2=SimpleNamespace(refresh=success))})
    assert await topology_operation(container, 'refresh') == ['second generation']
    assert seen == ['evogene', 'second']
    assert organization_id() is None


@pytest.mark.asyncio
async def test_unknown_callback_and_cross_organization_request_fail_before_data_access(settings):
    configured = multi_settings(settings)
    called, answered = AsyncMock(), AsyncMock()
    update = SimpleNamespace(effective_user=SimpleNamespace(id=7),
        effective_chat=SimpleNamespace(id=99, type='private'), callback_query=SimpleNamespace(answer=answered))
    await scoped_handler(configured, called)(update, None)
    called.assert_not_called()
    answered.assert_awaited_once()
    from nerdush.agent.service import AgentService
    agent = object.__new__(AgentService)
    agent.organization_settings = configured
    with pytest.raises(PermissionError), organization_scope('evogene'):
        await agent.respond('second:22:0:7:session', 'test')


def test_cli_requires_selection_only_when_ambiguous(settings):
    from nerdush.organization import operator_scope
    with operator_scope(settings):
        assert organization_id() == 'evogene'
    with pytest.raises(ValueError), operator_scope(multi_settings(settings)):
        pass
    with operator_scope(multi_settings(settings), 'second'):
        assert organization_id() == 'second'


@pytest.mark.asyncio
async def test_two_organizations_share_one_agent_and_keep_separate_repositories(settings, monkeypatch):
    monkeypatch.setattr('nerdush.bootstrap.secure_private_keys', lambda _: None)
    built = build_container(multi_settings(settings))
    try:
        callback = built.topology2.resolve_reference
        for owner, bundle in built.organizations.items():
            snapshot = native_graph(owner)
            bundle.topology2._resident = ResidentGraph(snapshot, 'g1', 'observed')
        with organization_scope('evogene'):
            assert callback('worker') == [asset(1)]
            first = await built.agent.infrastructure_service.query('MATCH (o:Organization) RETURN o.id AS id', scope='same')
        with organization_scope('second'):
            second = await built.agent.infrastructure_service.query('MATCH (o:Organization) RETURN o.id AS id', scope='same')
            with pytest.raises(QueryError, match='result_expired_or_unknown'):
                built.agent.infrastructure_service.result(first['result_ref'], scope='same')
        assert first['rows'] == [{'id': 'evogene'}]
        assert second['rows'] == [{'id': 'second'}]
        assert built.agent.sessions is built.sessions
        assert built.segment_manager.topology is built.topology2
    finally:
        await built.redis.close()


def test_native_identity_separates_organizations_clusters_and_recreation_without_hosts():
    first, second = native_graph(hosts=False), native_graph('second', hosts=False)
    node = first.kubernetes.clusters['one'].objects['node']
    ref = EntityReference.parse(token(first, node))
    assert ref.generation is None
    assert dict(ref.scope) == {'organization_id': 'evogene', 'cluster_id': 'one'}
    assert ref.token != token(first, first.kubernetes.clusters['two'].objects['node'])
    assert not second.indexes.entities.lookup(ref)
    newer = native_graph(generation='g2', hosts=False)
    assert token(newer, newer.kubernetes.clusters['one'].objects['node']) == ref.token
    newer.kubernetes.clusters['one'].objects['node'] = replace(node, uid='recreated')
    reindex(newer, generation='g3')
    assert not newer.indexes.entities.lookup(ref)
    assert len(first.indexes.entities.lookup('worker', kind='KubernetesObject')) == 2
    assert not first.hosts
    assert as_tree(first)['scope'] == {'platform': 'nerdush', 'organization_id': 'evogene'}


@pytest.mark.asyncio
async def test_native_links_reuse_exact_index_and_retain_ambiguity(settings):
    snapshot = native_graph()
    cluster = snapshot.kubernetes.clusters['one']
    node = cluster.objects['node']
    cluster.objects['pod'] = replace(cluster.objects['pod'], node_reference=token(snapshot, node))
    cluster.objects['node'] = replace(node, host_reference=token(snapshot, snapshot.hosts[asset(1)]))
    reindex(snapshot, generation='g1')
    infra = service(settings, snapshot, default_declaration())
    result = await infra.query("MATCH (p:KubernetesObject {kind:'Pod'})-[:SCHEDULED_ON]->(n:KubernetesObject)-[:REPRESENTS_HOST]->(h:Host) RETURN p.name AS pod,h.name AS host", scope='turn')
    assert result['rows'] == [{'pod': 'workload', 'host': 'worker'}]
    assert result['query_complete'] is True
    # Equal native evidence stays ambiguous rather than merging canonical rows.
    cluster.objects['duplicate'] = deepcopy(cluster.objects['node'])
    reindex(snapshot, generation='g1')
    view = graph_view(snapshot)
    pod = next(n for n in view.scan('KubernetesObject') if n.value is cluster.objects['pod'])
    assert view.neighbors(pod, ['SCHEDULED_ON'], 'out') == []
    assert any(issue['code'] == 'ambiguous_entity_reference' for issue in view.issues)


@pytest.mark.parametrize('field,relation', [('node_reference', 'SCHEDULED_ON'), ('owner_references', 'OWNED_BY')])
def test_kubernetes_links_cannot_cross_cluster_boundary(field, relation):
    snapshot = native_graph()
    cluster = snapshot.kubernetes.clusters['one']
    foreign = token(snapshot, snapshot.kubernetes.clusters['two'].objects['node'])
    cluster.objects['pod'] = replace(cluster.objects['pod'], **{field: [foreign] if field == 'owner_references' else foreign})
    reindex(snapshot, generation='g1')
    view = graph_view(snapshot)
    pod = next(n for n in view.scan('KubernetesObject') if n.value is cluster.objects['pod'])
    assert view.neighbors(pod, [relation], 'out') == []
    assert any(issue['code'] == 'entity_reference_scope_mismatch' for issue in view.issues)


def test_overview_keeps_equal_cidrs_in_distinct_routing_domains():
    from nerdush.topology2.context_map import overview
    snapshot = native_graph()
    snapshot.hosts[asset(2)] = from_mapping(Host, host(2, 'cloud-worker', checkmk_address='192.0.2.7', network_domain_id='vpc',
        network={'interfaces': {'eth0': {'name': 'eth0', 'addresses': {'192.0.2.7': {'prefix': 24}}}}}))
    reindex(snapshot, generation='g1')
    table = overview(ResidentGraph(snapshot, 'g1', 'observed'))['subnet_memberships']
    rows = [dict(zip(table['columns'], row)) for row in table['rows']]
    assert {row['network_domain_id'] for row in rows} == {'lan', 'vpc'}
    assert all(row['hosts'] == (['worker'] if row['network_domain_id'] == 'lan' else ['cloud-worker']) for row in rows)
    assert {row['cidr'] for row in rows} == {'192.0.2.0/24'}


def test_network_domains_agree_in_identity_edges_and_semantic_projection():
    snapshot = native_graph()
    view = graph_view(snapshot)
    interface = view.scan('Interface')[0]
    assert [target.key for _, target in view.neighbors(interface, ['IN_SUBNET'], 'out')] == ['lan']
    assert {row.network_domain_id for row in snapshot.indexes.semantic.view.subnets.values()} == {'lan'}
    assert len(snapshot.indexes.entities.lookup('192.0.2.0/24', kind='Subnet', namespace='cidr')) == 2
    assert len(snapshot.indexes.entities.lookup('192.0.2.0/24', kind='Subnet', namespace='cidr', scope={'network_domain_id': 'vpc'})) == 1
    snapshot.network_domain_id = None
    reindex(snapshot, generation='g1')
    view = graph_view(snapshot)
    assert view.neighbors(view.scan('Interface')[0], ['IN_SUBNET'], 'out') == []
    assert any(issue['code'] == 'network_scope_unknown' for issue in view.issues)
    assert not snapshot.indexes.semantic.view.subnets


@pytest.mark.asyncio
async def test_previous_evogene_session_keys_remain_readable(settings):
    redis = FakeRedis(decode_responses=True)
    sessions = SessionRepository(redis, ttl_seconds=settings.redis.session_ttl_seconds,
                                 lifecycle=settings.session_lifecycle)
    original = await sessions.active_thread('telegram:11:0:7')
    with thread_scope(multi_settings(settings), original):
        assert await sessions.current_thread('telegram:11:0:7') == original
        assert await sessions.current_thread('second:11:0:7') is None
    await redis.aclose()
