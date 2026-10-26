"""Verify domain aliases through replacement, public queries and dump import."""
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path

import pytest
import yaml

from nerdush.config import Topology2QuerySettings
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.class_factory import default_declaration
from nerdush.topology2.cypher_graph import GraphSchema
from nerdush.topology2.merge import reindex
from nerdush.topology2.query_language import execute
from nerdush.topology2.query_schema import QuerySchema
from nerdush.topology2.records import Host, RecordError, Snapshot, from_mapping, to_mapping
from nerdush.topology2.schema import Declaration, SchemaError
from test_topology2_field_references import query


def graph(*, context=None, interface=None, aggregate=None):
    shared = {'source_context': context, 'snmp_index': 500, 'members': ['xe-0/0/0', 'xe-0/0/1'],
              'speed_mbps': 20000, 'mtu': 9216, 'description': 'uplink'}
    host = from_mapping(Host, {
        'asset': 'asset:sha256:' + '1' * 64, 'name': 'switch', 'identity_anchor': 'serial',
        'platform': 'junos', 'machine_type': 'physical', 'criticality': 'normal',
        'hardware': {'server': {'model': 'Server'}, 'chassis': {'model': 'Switch', 'serial': 'CH1'}},
        'network': {
            'interfaces': {'ae0.0@re0': {'name': 'ae0', 'kind': 'aggregate', 'addresses': {},
                                        **shared, **(interface or {})}},
            'aggregates': {'ae0.0@re0': {'lacp': 'active', **shared, **(aggregate or {})}},
        },
        'storage': {'mounts': {'/mnt.with.dots': {'kind': 'nfs', 'source': 'server:/export',
            'source_path': '/export', 'source_host': 'server'}}},
        'sources': {'netconf': {'patch': {'network': {
            'aggregates': {'ae0.0@re0': {'lacp': 'active', **shared}}}}}},
    })
    return Snapshot(hosts={host.asset: host}), host.asset


def test_aggregate_keeps_lacp_and_owner_local_queries_read_shared_interface_fields():
    snapshot, asset = graph(context='re0')
    original = to_mapping(snapshot.hosts[asset])
    reindex(snapshot)
    host = snapshot.hosts[asset]
    agg = host.network.aggregates['ae0.0@re0']
    iface = host.network.interfaces['ae0.0@re0']
    assert agg.members is iface.members
    assert object.__getattribute__(agg, 'members') is None
    assert object.__getattribute__(agg, 'mtu') is None
    assert agg.lacp == 'active'
    assert to_mapping(host) == original
    assert host.sources['netconf'].patch.network.aggregates['ae0.0@re0']._storage_mask == 0
    assert query(snapshot, 'MATCH (a:Aggregate) RETURN a.key AS key,a.mtu AS mtu,a.lacp AS lacp') == [
        {'key': 'ae0.0@re0', 'mtu': 9216, 'lacp': 'active'}]
    assert execute(snapshot, 'GET hosts.network.aggregates\nColumns: key, mtu, speed_mbps',
                   QuerySchema(default_catalogue()), Topology2QuerySettings())['rows'] == [
        {'key': 'ae0.0@re0', 'mtu': 9216, 'speed_mbps': 20000}]


@pytest.mark.parametrize('difference', [{'kind': 'physical'}, {'source_context': 're1'}, {'snmp_index': 501}])
def test_aggregate_does_not_bind_a_different_interface_context_or_role(difference):
    snapshot, asset = graph(interface=difference)
    reindex(snapshot)
    assert snapshot.hosts[asset].network.aggregates['ae0.0@re0']._storage_mask == 0


def test_aggregate_conflicts_and_new_targets_never_replace_old_observations():
    snapshot, asset = graph(aggregate={'mtu': 1500})
    reindex(snapshot)
    host = snapshot.hosts[asset]
    agg = host.network.aggregates['ae0.0@re0']
    assert object.__getattribute__(agg, 'mtu') == 1500
    assert agg.speed_mbps == 20000
    changed = replace(host.network.interfaces['ae0.0@re0'], speed_mbps=10000, members=('other',))
    snapshot.hosts = {asset: replace(host, network=replace(host.network, interfaces={'ae0.0@re0': changed}))}
    reindex(snapshot)
    new = snapshot.hosts[asset].network.aggregates['ae0.0@re0']
    assert new.mtu == 1500 and new.speed_mbps == 20000 and new.members == ('xe-0/0/0', 'xe-0/0/1')
    assert object.__getattribute__(new, 'speed_mbps') == 20000
    assert agg.speed_mbps == 20000


def test_aggregate_compact_wire_uses_literal_keys_and_restores_without_changing_input():
    snapshot, asset = graph(context='re0')
    reindex(snapshot)
    host = snapshot.hosts[asset]
    wire = to_mapping(host, compact=True)
    alias = wire['network']['aggregates']['ae0.0@re0']['$field_aliases']
    assert alias['target'] == ['network', 'interfaces', 'ae0.0@re0']
    before = deepcopy(wire)
    restored = from_mapping(Host, wire)
    assert wire == before and to_mapping(restored) == to_mapping(host)
    assert restored.network.aggregates['ae0.0@re0'].members is restored.network.interfaces['ae0.0@re0'].members
    assert to_mapping(deepcopy(restored)) == to_mapping(restored)
    wire['network']['interfaces']['ae0.0@re0']['kind'] = 'physical'
    with pytest.raises(RecordError, match='role'):
        from_mapping(Host, wire)


def test_nfs_view_references_original_mount_without_losing_parsed_dimensions_or_old_readers():
    snapshot, asset = graph()
    reindex(snapshot)
    host = snapshot.hosts[asset]
    fact = snapshot.semantic.nfs_mounts['switch|/mnt.with.dots']
    for field in ('source', 'source_path', 'source_host'):
        assert object.__getattribute__(fact, field) is None
    assert fact.authority == 'server' and fact.authority_type == 'short_name'
    assert asdict(fact)['source_path'] == '/export'
    assert query(snapshot, "MATCH (m:SemanticNfsMount) RETURN m.host AS host,m.mount AS mount,m.source_path AS path") == [
        {'host': 'switch', 'mount': '/mnt.with.dots', 'path': '/export'}]
    changed = replace(host.storage.mounts['/mnt.with.dots'], source='other:/new', source_path='/new')
    host.storage.mounts = {'/mnt.with.dots': changed}
    assert fact.source == 'server:/export' and fact.source_path == '/export'
    reindex(snapshot)
    assert snapshot.semantic.nfs_mounts['switch|/mnt.with.dots'].authority == 'other'
    assert fact.source_path == '/export'


def test_nfs_derived_or_trimmed_fields_do_not_alias_a_different_original_value():
    snapshot, asset = graph()
    host = snapshot.hosts[asset]
    host.storage.mounts['/mnt.with.dots'] = replace(host.storage.mounts['/mnt.with.dots'],
                                                 source=' server:/export ', source_path='', source_host=None)
    reindex(snapshot)
    fact = snapshot.semantic.nfs_mounts['switch|/mnt.with.dots']
    assert fact.source == 'server:/export' and fact.source_path == '/export' and fact.source_host == ''
    assert fact._storage_mask == 0


def test_hardware_fallbacks_select_each_immutable_leaf_in_declared_order():
    snapshot, asset = graph()
    reindex(snapshot)
    host = snapshot.hosts[asset]
    profile = snapshot.semantic.hosts[host.name]
    assert profile.hardware_model == 'Server' and profile.hardware_serial == 'CH1'
    assert object.__getattribute__(profile, 'hardware_model') is None
    assert object.__getattribute__(profile, 'hardware_serial') is None
    host.hardware.chassis = replace(host.hardware.chassis, serial='CH2')
    assert profile.hardware_serial == 'CH1'
    host.hardware.server = replace(host.hardware.server, model=None)
    reindex(snapshot)
    current = snapshot.semantic.hosts[host.name]
    assert current.hardware_model == 'Switch' and current.hardware_serial == 'CH2'
    assert object.__getattribute__(current, 'hardware_model') is None
    assert profile.hardware_model == 'Server'


def test_model_catalogue_explains_sharing_and_fallbacks_without_hiding_fields():
    schema = GraphSchema(QuerySchema(default_catalogue()))
    catalogue = schema.catalogue()
    assert 'shared_when_equal=Interface.mtu' in catalogue
    assert 'shared_when_equal=Mount.source_path' in catalogue
    assert 'first_present(Host.hardware.server.model, Host.hardware.chassis.model)' in catalogue
    assert 'Host.network.aggregates[key] -> Host.network.interfaces[same key]' in catalogue
    assert 'target role: kind=aggregate' in catalogue
    for owner in ('Port', 'Interface', 'Aggregate', 'SemanticNfsMount'):
        assert set(default_declaration().kinds[owner]['fields']) <= set(schema.document([owner])['kinds'][owner]['fields'])


@pytest.mark.parametrize('paths', [[], ['hardware.server.model', 'hardware.server.model'],
    ['hardware.server.model', 'hardware.chassis.serial'], ['hardware.server.model', 'missing.model'],
    ['hardware.server.model', 'hardware.memory.usable_bytes']])
def test_invalid_fallback_paths_cannot_enter_the_schema(paths):
    document = yaml.safe_load((Path(__file__).parents[1] / 'YAML/schema.yml').read_text())
    document['kinds']['SemanticHost']['storage_aliases']['fields']['hardware_model'] = paths
    with pytest.raises(SchemaError):
        Declaration(document)


@pytest.mark.parametrize('guard', [None, {}, {'missing': 'aggregate'}, {'kind': 'not_a_kind'}, {'kind': 1}])
def test_invalid_target_role_guards_cannot_enter_the_schema(guard):
    document = yaml.safe_load((Path(__file__).parents[1] / 'YAML/schema.yml').read_text())
    document['storage_links'][1]['target_values'] = guard
    with pytest.raises(SchemaError):
        Declaration(document)
