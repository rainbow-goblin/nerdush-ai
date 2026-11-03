"""Cross-layer regressions for the extended, schema-declared identity contract."""
from copy import deepcopy

import pytest

from nerdush.config import Topology2QuerySettings
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.class_factory import default_declaration, factory_for, from_mapping
from nerdush.topology2.cypher_graph import GraphSchema, GraphView
from nerdush.topology2.context_map import overview
from nerdush.topology2.identity import EntityReference
from nerdush.topology2.merge import reindex
from nerdush.topology2.query_common import WorkBudget
from nerdush.topology2.query_schema import QuerySchema
from nerdush.topology2.records import Snapshot
from nerdush.topology2.repository import ResidentGraph
from nerdush.topology2.schema import Declaration

from test_entity_reference_consumers import service
from test_infrastructure_engine import settings as settings
from test_topology2_entity_identity import declaration_document
from test_topology2_semantic import asset, host
from test_graph_enrichment_provenance import engine, CAPTURED


def graph_view(snapshot):
    return GraphView(snapshot, GraphSchema(QuerySchema(default_catalogue())),
                     WorkBudget(Topology2QuerySettings()))


@pytest.mark.asyncio
async def test_nested_native_entities_keep_original_scopes_after_retention_and_replacement(settings):
    document = declaration_document()
    document['kinds']['FixtureContainer'] = {'fields': {
        'children': {'type': 'map[str -> FixtureObject]', 'default': {}}}}
    document['kinds']['Snapshot']['fields']['containers'] = {
        'type': 'map[str -> FixtureContainer]', 'default': {}}
    document['indexing']['scopes'].append('containers.children')
    document['identity']['entities']['containers.children'] = deepcopy(
        document['identity']['entities']['objects'])
    declaration = Declaration(document)
    factory = factory_for(declaration)
    data = {'containers': {'parent': {'children': {
        'one.with.dots': {'cluster': 'one', 'uid': 'original', 'name': 'worker'},
        'two': {'cluster': 'two', 'uid': 'original', 'name': 'worker'}}}}}
    snapshot = from_mapping(factory.classes['Snapshot'], data)
    reindex(snapshot, declaration, generation='g1')
    expected = {ref.token for ref in snapshot.indexes.entities.by_address.values()}
    infra = service(settings, snapshot, declaration)
    saved = await infra.query('MATCH (c:FixtureContainer) RETURN c AS parent', scope='turn')
    full = infra.result(saved['result_ref'], scope='turn')
    assert set(full['entity_references']) == expected
    from fakeredis.aioredis import FakeRedis
    from nerdush.memory.selections import SelectionArchive
    archive = SelectionArchive(Topology2QuerySettings(), FakeRedis())
    assert await archive.save('thread', {saved['result_ref']: full}, {})
    restored = await archive.load('thread')
    replacement = deepcopy(data)
    for child in replacement['containers']['parent']['children'].values():
        child['uid'] = 'replacement'
    newer = from_mapping(factory.classes['Snapshot'], replacement)
    reindex(newer, declaration, generation='g2')
    infra = service(settings, newer, declaration)
    infra.graph.begin_scope('turn', inherited=restored['results'])
    reused = await infra.query('CALL topology.result($saved) YIELD row '
        'UNWIND row.parent.children AS child RETURN child.key AS key,infra.entityRef(child) AS ref',
        parameters={'saved': saved['result_ref']}, scope='turn')
    assert {row['ref'] for row in reused['rows']} == expected
    assert {row['key'] for row in reused['rows']} == {'one.with.dots', 'two'}
    assert all([(await infra.repository.resolve_entity_identity(token))['status'] == 'not_found'
                for token in expected])
    again = await infra.query('CALL topology.result($saved) YIELD row RETURN row.parent AS parent',
        parameters={'saved': saved['result_ref']}, scope='turn')
    assert set(infra.result(again['result_ref'], scope='turn')['entity_references']) == expected
    corrupted = deepcopy(full)
    corrupted['graph_entity_references']['0'][0]['reference'] = EntityReference(
        'Host', (), (('asset', asset(1)),)).token
    infra.graph.begin_scope('tampered', inherited={saved['result_ref']: corrupted})
    invalid = await infra.query('CALL topology.result($saved) YIELD row '
        'UNWIND row.parent.children AS child RETURN infra.entityRef(child) AS ref',
        parameters={'saved': saved['result_ref']}, scope='tampered')
    assert invalid['execution_status'] == 'failed'
    assert 'invalid_retained_entity_reference' in str(invalid['issues'])


def duplicate_owner_graph():
    return from_mapping(Snapshot, {'hosts': {asset(i): host(i, 'Node1',
        hardware={'gpus': {'pci': {'pci_address': '0000:01:00.0', 'model': f'GPU-{i}'}}},
        storage={'mounts': {'/same': {'kind': 'nfs', 'source': f'store{i}:/same',
                                    'source_path': '/same'}}})
        for i in (1, 2)}})


def test_semantic_projections_do_not_collapse_equal_names_from_distinct_assets():
    snapshot = duplicate_owner_graph()
    reindex(snapshot)
    assert len(snapshot.semantic.hosts) == 2
    assert len(snapshot.semantic.gpus) == len(snapshot.semantic.nfs_mounts) == 2
    assert {row.asset for row in snapshot.semantic.hosts.values()} == set(snapshot.hosts)
    assert 'node1' not in snapshot.indexes.semantic.aliases
    assert {node.host.asset for node in graph_view(snapshot).scan('SemanticGpu')} == set(snapshot.hosts)


def test_semantic_owner_binding_preserves_case_and_exact_asset():
    snapshot = duplicate_owner_graph()
    del snapshot.hosts[asset(2)]
    reindex(snapshot)
    nodes = graph_view(snapshot).scan('SemanticGpu')
    assert len(nodes) == 1 and nodes[0].host is snapshot.hosts[asset(1)]
    view = graph_view(snapshot)
    semantic = view.property(view.root, 'semantic')
    assert view.property(semantic, 'gpus') == view.scan('SemanticGpu')


def test_overview_and_compatibility_views_keep_equal_named_owners():
    data = {'hosts': {asset(i): host(i, 'same',
        storage={'mounts': {'/same': {'kind': 'nfs', 'source': 'store:/same', 'source_path': '/same'}}},
        checkmk_address=f'192.0.2.{i}',
        network={'interfaces': {'eth0': {'addresses': {f'192.0.2.{i}': {'prefix': 24}}}}},
        sources={'ansible_facts': {'metadata': {'observed_at': CAPTURED, 'state': 'ok'},
            'coverage': {'network': {'state': 'ok', 'complete': True}}, 'patch': {'network': {}}}},
        resolution={'branches': {'network': {'origins': {
            f'interfaces.eth0.addresses.192.0.2.{i}.prefix': {'source': 'ansible_facts', 'observed_at': CAPTURED}}}}})
        for i in (1, 2)}}
    data["subnets"] = {"lab": {"cidr": "192.0.2.0/24", "declaration": "configured"}}
    snapshot = from_mapping(Snapshot, data)
    snapshot._inventory_origins = snapshot._inventory_observations = None
    reindex(snapshot)
    assert len(snapshot.inventory_origins) == len(snapshot.inventory_observations) == 2
    assert {key[0] for key in snapshot.inventory_origins} == set(snapshot.hosts)
    assert not snapshot.host_names()
    data = overview(ResidentGraph(snapshot, 'g1', CAPTURED))
    def rows(table):
        return [dict(zip(data[table]['columns'], row)) for row in data[table]['rows']]
    owners = {f'h:{i}': row[0] for i, row in enumerate(data['hosts']['rows'])}
    assert rows('nfs_mounts')[0]['clients'] == ['same', 'same']
    assert {owners[key] for key in rows('nfs_mounts')[0]['client_owners']} == set(snapshot.hosts)
    assert {owners[key] for key in rows('subnet_memberships')[0]['host_owners']} == set(snapshot.hosts)
    assert {owners[row['owner']] for row in rows('source_coverage')} == set(snapshot.hosts)


@pytest.mark.asyncio
async def test_shared_record_under_different_native_scopes_keeps_two_graph_locations(settings):
    document = declaration_document()
    document['kinds']['FixtureContainer'] = {'fields': {
        'children': {'type': 'map[str -> FixtureObject]', 'default': {}}}}
    document['kinds']['Snapshot']['fields']['containers'] = {
        'type': 'map[str -> FixtureContainer]', 'default': {}}
    document['indexing']['scopes'].append('containers.children')
    document['identity']['entities']['containers.children'] = {
        'key': ['uid'], 'scope': {'container': 'parent.key'}, 'stability': 'native', 'locators': {}}
    declaration = Declaration(document)
    factory = factory_for(declaration)
    snapshot = from_mapping(factory.classes['Snapshot'], {'containers': {
        key: {'children': {'same': {'uid': 'uid', 'name': 'worker'}}} for key in ('a.b', 'a')}})
    snapshot.containers['a'].children['same'] = snapshot.containers['a.b'].children['same']
    reindex(snapshot, declaration, generation='g1')
    refs = {ref.token for ref in snapshot.indexes.entities.by_address.values()}
    infra = service(settings, snapshot, declaration)
    for query in ('MATCH (n:FixtureObject) RETURN DISTINCT infra.entityRef(n) AS ref',
                  'MATCH (c:FixtureContainer) UNWIND c.children AS n RETURN DISTINCT infra.entityRef(n) AS ref'):
        result = await infra.query(query, scope='turn')
        assert {row['ref'] for row in result['rows']} == refs
    data = overview(ResidentGraph(snapshot, 'g1', CAPTURED))
    scopes = [dict(zip(data['identity_scopes']['columns'], row)) for row in data['identity_scopes']['rows']]
    assert scopes == [{'path': 'containers.children', 'kind': 'FixtureObject',
                       'records': 2, 'distinct_references': 2}]
    from nerdush.topology2.dump import as_tree
    restored = from_mapping(factory.classes['Snapshot'], as_tree(snapshot, declaration, compact=True)['root'])
    reindex(restored, declaration, generation='g1')
    assert {ref.token for ref in restored.indexes.entities.by_address.values()} == refs


@pytest.mark.parametrize('network_id', [None, 'project-a'])
def test_overlapping_subnets_require_exact_binding_and_preserve_reverse_ambiguity(network_id):
    snapshot = from_mapping(Snapshot, {'hosts': {asset(1): host(1, 'unit', network={'interfaces': {
        'eth0': {'network_id': network_id, 'addresses': {'192.0.2.1': {'prefix': 24}}}}})},
        'subnets': {key: {'network_id': key, 'cidr': '192.0.2.0/24', 'declaration': 'configured'}
                    for key in ('project-a', 'project-b')}})
    reindex(snapshot, generation='g1')
    view = graph_view(snapshot)
    interface = view.scan('Interface')[0]
    edges = view.neighbors(interface, ['IN_SUBNET'], 'out')
    assert [node.key for _, node in edges] == ([network_id] if network_id else [])
    assert len(snapshot.indexes.entities.lookup('192.0.2.0/24', kind='Subnet', namespace='cidr')) == 2
    assert bool(view.issues) is (network_id is None)
    reverse = graph_view(snapshot)
    for subnet in reverse.scan('Subnet'):
        found = reverse.neighbors(subnet, ['IN_SUBNET'], 'in')
        assert len(found) == int(subnet.key == network_id)
    assert bool(reverse.issues) is (network_id is None)


@pytest.mark.parametrize('conflict', [False, True])
def test_semantic_lldp_uses_the_same_locator_intersection_as_graph_edges(conflict):
    snapshot = from_mapping(Snapshot, {'hosts': {
        asset(1): host(1, 'local', hardware={'ports': {'eth0': {'name': 'eth0',
            'lldp_neighbors': [{'system': 'other' if conflict else 'NIC product',
                               'management_address': '192.0.2.2', 'port': 'eth0'}]}}}),
        asset(2): host(2, 'peer', checkmk_address='192.0.2.2',
                      hardware={'ports': {'eth0': {'name': 'eth0'}}}),
        asset(3): host(3, 'other', checkmk_address='192.0.2.3')}})
    reindex(snapshot)
    link = next(iter(snapshot.semantic.links.values()))
    assert link.resolved is (not conflict)
    assert link.remote_host == ('' if conflict else 'peer')
    view = graph_view(snapshot)
    local = next(node for node in view.scan('Port') if node.host.asset == asset(1))
    edges = view.neighbors(local, ['LLDP'], 'out')
    assert {node.host.asset for _, node in edges} == (set() if conflict else {asset(2)})
    from test_topology2_entity_identity import repository
    repo = repository(snapshot, default_declaration())
    assert repo.links(asset(1)) == repo.links('LOCAL') == (link,)


def test_equal_named_configuration_providers_keep_distinct_rows_and_edges():
    snapshot = from_mapping(Snapshot, {'hosts': {asset(i): host(i, 'provider',
        sources={'pfsense_config': {'metadata': {'observed_at': CAPTURED, 'state': 'ok'},
            'patch': {'services': {'dns': {'kind': 'dns', 'source': 'pfsense_config', 'dns': {
                'records': [{'name': 'target.example', 'value': '192.0.2.9'}]}}}}}})
        for i in (1, 2)}})
    reindex(snapshot)
    assert len(snapshot.semantic.configured_relations) == 2
    view = graph_view(snapshot)
    for node in view.scan('Host'):
        rows = view.neighbors(node, ['PROVIDES_CONFIG'], 'out')
        assert len(rows) == 1 and rows[0][1].host is node.value


def test_dump_round_trip_keeps_schema_declared_root_without_hosts():
    from test_topology2_entity_identity import graph
    from nerdush.topology2.dump import as_tree
    snapshot, declaration = graph({'slot': {'cluster': 'one', 'uid': 'uid', 'name': 'worker'}})
    tree = as_tree(snapshot, declaration, compact=True)
    assert tree['root']['objects']['slot']['uid'] == 'uid'
    restored = from_mapping(type(snapshot), tree['root'])
    reindex(restored, declaration, generation='g1')
    assert restored.indexes.entities.by_address == snapshot.indexes.entities.by_address


def test_late_reindex_failure_keeps_canonical_roots_and_indexes_together(monkeypatch):
    from nerdush.topology2 import semantic
    snapshot = from_mapping(Snapshot, {'hosts': {asset(1): host(1, 'unit',
        hardware={'ports': {'eth0': {'name': 'eth0', 'mac': '02:00:00:00:00:01'}}},
        network={'interfaces': {'eth0': {'name': 'eth0', 'mac': '02:00:00:00:00:01',
            'addresses': {'192.0.2.1': {'prefix': 24}}}}})}})
    from nerdush.topology2.records import Subnet
    snapshot.subnets["lab"] = Subnet(cidr="192.0.2.0/24", declaration="configured")
    old_hosts, old_subnets, old_names, old_indexes = snapshot.hosts, snapshot.subnets, snapshot.by_name, snapshot.indexes
    staged_checks = []

    def fail(staged, **kwargs):
        staged_checks.append(bool(staged.subnets and staged.indexes and staged.hosts is not old_hosts))
        raise RuntimeError('late semantic failure')

    monkeypatch.setattr(semantic, 'build_semantic_indexes', fail)
    with pytest.raises(RuntimeError, match='late semantic failure'):
        reindex(snapshot)
    assert snapshot.hosts is old_hosts and snapshot.subnets is old_subnets
    assert snapshot.by_name is old_names and snapshot.indexes is old_indexes
    assert staged_checks == [True]


@pytest.mark.asyncio
async def test_retained_path_nodes_keep_original_references(settings):
    snapshot = from_mapping(Snapshot, {'hosts': {asset(1): host(1, 'unit',
        hardware={'ports': {'eth0': {'name': 'eth0'}}})}})
    reindex(snapshot, generation='g1')
    infra = service(settings, snapshot, default_declaration())
    saved = await infra.query('MATCH p=(h:Host)-[:HAS_PORT]->(n:Port) RETURN p AS path', scope='turn')
    full = infra.result(saved['result_ref'], scope='turn')
    expected = {ref.token for ref in snapshot.indexes.entities.by_address.values()}
    assert set(full['entity_references']) == expected
    reused = await infra.query('CALL topology.result($saved) YIELD row UNWIND row.path.nodes AS n '
        'RETURN infra.entityRef(n) AS ref', parameters={'saved': saved['result_ref']}, scope='turn')
    assert {row['ref'] for row in reused['rows']} == expected


@pytest.mark.asyncio
async def test_configured_subnet_has_the_same_reference_in_scan_edges_and_resolver(settings):
    data = {'hosts': {asset(1): host(1, 'unit', network={'interfaces': {'eth0': {
        'name': 'eth0', 'addresses': {'192.0.2.7': {'prefix': 27}}}}})},
        'subnets': {'lab': {'cidr': '192.0.2.0/27', 'declaration': 'configured'}}}
    snapshot = from_mapping(Snapshot, data)
    reindex(snapshot, generation='g1')
    infra = service(settings, snapshot, default_declaration())
    result = await infra.query('MATCH (i:Interface)-[:IN_SUBNET]->(s:Subnet) '
        'WITH infra.entityRef(s) AS ref CALL topology.resolveIdentity(ref) YIELD row '
        'RETURN ref,row.status AS status,row.entity_kind AS kind', scope='turn')
    assert len(result['rows']) == 1
    row = result['rows'][0]
    assert row['status'] == 'verified' and row['kind'] == 'Subnet'
    assert EntityReference.parse(row['ref']).generation == 'g1'


def test_reindex_retires_discovered_subnets_from_restored_graph():
    snapshot = from_mapping(Snapshot, {'hosts': {asset(1): host(1, 'unit', network={'interfaces': {
        'eth0': {'addresses': {'192.0.2.7': {'prefix': 24}}}}})}, 'subnets': {
            'configured': {'cidr': '198.51.100.0/24', 'declaration': 'configured'},
            '192.0.2.0/24': {'cidr': '192.0.2.0/24', 'declaration': 'discovered'}}})
    old_roots = dict(snapshot.subnets)
    reindex(snapshot, generation='g1')
    assert set(snapshot.subnets) == {'configured'}
    assert snapshot.subnets['configured'].cidr == old_roots['configured'].cidr
    assert '192.0.2.0/24' in old_roots
    snapshot.hosts[asset(1)].network.interfaces.clear()
    reindex(snapshot)
    assert set(snapshot.subnets) == {'configured'}
    assert not snapshot.indexes.entities.lookup('192.0.2.0/24', kind='Subnet', namespace='cidr')


def test_configured_subnet_roots_exclude_local_bridge_and_loopback_prefixes_across_views():
    snapshot = from_mapping(Snapshot, {'hosts': {asset(1): host(1, 'unit', network={'interfaces': {
        'eno1': {'name': 'eno1', 'kind': 'physical', 'addresses': {'192.168.52.10': {'prefix': 22}}},
        'br-a8adaac6435b': {'name': 'br-a8adaac6435b', 'kind': 'bridge',
                             'addresses': {'172.20.0.1': {'prefix': 16}}},
        'lo': {'name': 'lo', 'kind': 'virtual', 'addresses': {'127.0.0.1': {'prefix': 8}}},
    }})}, 'subnets': {'NET52': {'network_id': 'NET52', 'cidr': '192.168.52.0/22',
                                'declaration': 'configured'}}})
    reindex(snapshot, generation='g1')
    assert list(snapshot.subnets) == ['NET52']
    assert {node.key for node in graph_view(snapshot).scan('Subnet')} == {'NET52'}
    assert not snapshot.indexes.entities.lookup('172.20.0.0/16', kind='Subnet', namespace='cidr')
    assert {row.interface for row in snapshot.indexes.semantic.view.subnets.values()
            if row.interface} == {'eno1'}
    assert snapshot.hosts[asset(1)].network.interfaces['br-a8adaac6435b'].addresses['172.20.0.1'].prefix == 16
    view = graph_view(snapshot)
    edges = {(node.key, target.key) for node in view.scan('Interface')
             for _, target in view.neighbors(node, ['IN_SUBNET'], 'out')}
    assert edges == {('eno1', 'NET52')}


@pytest.mark.asyncio
@pytest.mark.parametrize('projection,dns_selected', [
    ('RETURN i.name AS interface', False),
    ('UNWIND i.addresses AS a RETURN a.key AS ip', False),
    ('UNWIND i.addresses AS a RETURN a.dns_names AS names', True),
    ('RETURN i AS interface', True),
])
async def test_container_traversal_keeps_only_consumed_leaf_evidence(settings, projection, dns_selected):
    snapshot = from_mapping(Snapshot, {'hosts': {asset(1): host(1, 'unit', network={'interfaces': {
        'eth0': {'name': 'eth0', 'addresses': {'192.0.2.7': {'prefix': 24, 'dns_names': ['unit.example']}}}}})}})
    snapshot.inventory_origins = {('unit', 'network'): {
        path: {'source': source, 'observed_at': CAPTURED, 'attempted_at': CAPTURED, 'state': 'ok'}
        for path, source in [('interfaces.eth0.name', 'ansible_facts'),
            ('interfaces.eth0.addresses.192.0.2.7.prefix', 'ansible_facts'),
            ('interfaces.eth0.addresses.192.0.2.7.dns_names', 'dns')]}}
    reindex(snapshot)
    infra = engine(settings, snapshot)
    result = await infra.query('MATCH (h:Host) WHERE h.name="unit" '
        'WITH h.network.interfaces AS interfaces UNWIND interfaces AS i ' + projection, scope='provenance')
    assert 'result_ref' in result, str(result)
    full = infra.result(result['result_ref'], scope='provenance')
    from nerdush.observations.lineage import selected_evidence
    selected = selected_evidence(full['observations'], len(full['rows']))
    sources = {full['observations']['groups'][key]['source'] for key in selected}
    assert ('dns' in sources) is dns_selected
