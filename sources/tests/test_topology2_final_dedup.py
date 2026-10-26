"""Lossless references across DNS, provider configuration and generated views."""
from copy import deepcopy
from dataclasses import asdict, fields, replace
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from nerdush.topology2 import records, semantic
from nerdush.topology2.class_factory import default_declaration
from nerdush.topology2.configuration_relations import build_relations
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.cypher_graph import GraphSchema
from nerdush.topology2.field_references import bind_fields, compact_storage
from nerdush.topology2.indexes import IndexBuildCancelled
from nerdush.topology2.merge import reindex
from nerdush.topology2.records import DnsNameBinding, DnsResolution, from_mapping, to_mapping
from nerdush.topology2.query_schema import QuerySchema
from nerdush.topology2.schema import Declaration, SchemaError
from test_topology2_field_references import graph, query


def dns_graph():
    snapshot, asset = graph()
    host = snapshot.hosts[asset]
    host.dns_names = {'node.example': DnsNameBinding(addresses=('192.0.2.1',), lookup_keys=('k',),
        observed_at='2026-10-26T00:00:00Z', expires_at='2026-10-26T01:00:00Z', complete=False)}
    snapshot.dns_resolutions = {'node.example': DnsResolution(target='node.example',
        addresses=('192.0.2.1',), lookup_keys=('k',), candidate_assets=(asset,), status='resolved', complete=True)}
    return snapshot, asset


def test_dns_operands_share_resolution_but_keep_binding_coverage_and_expiry():
    snapshot, asset = dns_graph()
    original = to_mapping(snapshot.hosts[asset])
    reindex(snapshot)
    binding = snapshot.hosts[asset].dns_names['node.example']
    assert object.__getattribute__(binding, 'addresses') is None
    assert object.__getattribute__(binding, 'lookup_keys') is None
    assert binding.addresses is snapshot.dns_resolutions['node.example'].addresses
    assert binding.complete is False and snapshot.dns_resolutions['node.example'].complete is True
    assert binding.expires_at == '2026-10-26T01:00:00Z'
    assert to_mapping(snapshot.hosts[asset]) == original
    assert '$field_aliases' not in to_mapping(binding, compact=True)
    cloned = deepcopy(snapshot)
    assert asdict(cloned.hosts[asset].dns_names['node.example']) == asdict(binding)
    assert query(snapshot, 'MATCH (d:DnsNameBinding) RETURN d.key AS name,d.addresses AS ips') == [
        {'name':'node.example','ips':['192.0.2.1']}]


@pytest.mark.parametrize('change', [{'candidate_assets':('foreign',)}, {'candidate_assets':('a','b')},
                                   {'candidate_assets':None}, {'status':'ambiguous'}, {'target':'other.example'}])
def test_dns_reference_must_keep_its_exact_name_and_unique_asset_owner(change):
    snapshot, asset = dns_graph()
    snapshot.dns_resolutions['node.example'] = replace(snapshot.dns_resolutions['node.example'], **change)
    reindex(snapshot)
    binding = snapshot.hosts[asset].dns_names['node.example']
    assert binding._storage_mask == 0 and binding.addresses == ('192.0.2.1',)


def test_dns_replacement_and_disappearance_preserve_old_selected_values():
    snapshot, asset = dns_graph()
    reindex(snapshot)
    old = snapshot.hosts[asset].dns_names['node.example']
    snapshot.dns_resolutions = {'node.example': replace(snapshot.dns_resolutions['node.example'],
        addresses=('192.0.2.2',), lookup_keys=('new',))}
    reindex(snapshot)
    current = snapshot.hosts[asset].dns_names['node.example']
    assert current._storage_mask == 0 and current.addresses == old.addresses == ('192.0.2.1',)
    assert current.lookup_keys == ('k',)
    snapshot.dns_resolutions = {}
    reindex(snapshot)
    assert snapshot.hosts[asset].dns_names['node.example'].addresses == old.addresses


def test_cancellation_after_dns_binding_work_does_not_publish_partial_owners():
    snapshot, _asset = dns_graph()
    original = snapshot.hosts
    class Cancelled:
        calls = 0
        def is_set(self):
            self.calls += 1
            return self.calls > 3
    with pytest.raises(IndexBuildCancelled):
        compact_storage(snapshot, default_declaration(), cancel=Cancelled())
    assert snapshot.hosts is original


def test_provider_dns_records_are_pinned_independently_and_other_roles_do_not_alias():
    snapshot, asset = graph()
    base = to_mapping(snapshot.hosts[asset])
    base['sources']['pfsense_config'] = {'patch': {'services': {'dns': {
        'kind':'dns','source':'pfsense_config','dns': {'records': [
            {'name':'service.example','record_type':'A','value':'192.0.2.1'}]}}}}}
    first = from_mapping(records.Host, base)
    second = from_mapping(records.Host, {**base, 'asset':'asset:sha256:'+'2'*64, 'name':'provider2'})
    snapshot.hosts = {first.asset:first, second.asset:second}
    relations, _origins = build_relations(snapshot)
    dns = {r.provider:r for r in relations.values() if r.relation=='dns_record'}
    assert len(dns) == 2
    for host in (first, second):
        relation = dns[host.name]
        record = host.sources['pfsense_config'].patch.services['dns'].dns.records[0]
        assert relation.address == '192.0.2.1' and object.__getattribute__(relation, 'address') is None
        assert relation._storage_target[0] is record
    assert dns[first.name]._storage_target[0] is not dns[second.name]._storage_target[0]
    changed_record = replace(first.sources['pfsense_config'].patch.services['dns'].dns.records[0], value='192.0.2.2')
    independent = records.ConfiguredRelation('provider','proxy_backend','path','192.0.2.2',name='service.example')
    assert bind_fields(independent, changed_record)._storage_mask == 0
    pinned = dns[first.name]
    assert bind_fields(pinned, changed_record).address == '192.0.2.1'
    assert bind_fields(pinned, records.DnsRecord(value='192.0.2.1'))._storage_mask == 0


def test_every_semantic_runtime_type_is_the_schema_generated_class():
    names = ['SemanticView','SemanticHost','SemanticStorageFact','SemanticNfsMount','SemanticNfsExport',
             'SemanticGpu','SemanticPlacement','SemanticDependency','SemanticLink','SemanticSubnetAttachment']
    for name in names:
        assert getattr(semantic,name) is getattr(records,name)
    assert semantic.ConfiguredRelation is records.ConfiguredRelation
    view = semantic.SemanticView({}, {}, {}, {}, {}, {}, {}, {}, {}, configured_relations={})
    assert view.configured_relations == {}
    assert next(f for f in fields(view) if f.name=='configured_relations').kw_only is True


def test_configured_dns_intent_does_not_replace_a_different_observed_dns_answer():
    snapshot, asset = dns_graph()
    provider = snapshot.hosts[asset]
    observed = from_mapping(records.Host, {**to_mapping(provider),
        'asset':'asset:sha256:'+'3'*64, 'name':'observed-host'})
    provider.network.interfaces['eno2'] = replace(provider.network.interfaces['eno2'],
        addresses={'192.0.2.1':records.Address(prefix=24,dns_names=())})
    observed.network.interfaces['eno2'] = replace(observed.network.interfaces['eno2'],
        addresses={'192.0.2.2':records.Address(prefix=24,dns_names=())})
    patch = from_mapping(records.SourcePatch, {'services': {'dns': {
        'kind':'dns','source':'pfsense_config','dns':{'records':[
            {'name':'node.example','record_type':'A','value':'192.0.2.1'}]}}}})
    provider.sources['pfsense_config'] = records.SourceEvidence(patch=patch)
    provider.dns_names = {}
    observed.dns_names = {'node.example':records.DnsNameBinding(addresses=('192.0.2.2',),
        lookup_keys=('lookup',),observed_at='2026-10-26T00:00:00Z',expires_at='2099-01-01T00:00:00Z',complete=True)}
    snapshot.hosts[observed.asset] = observed
    snapshot.dns_lookups = {'lookup':records.DnsLookup(query_name='node.example',record_type='A',
        resolver='192.0.2.53',addresses=('192.0.2.2',),status='ok',complete=True)}
    snapshot.dns_resolutions = {'node.example':records.DnsResolution(target='node.example',
        candidate_assets=(observed.asset,),addresses=('192.0.2.2',),lookup_keys=('lookup',),status='resolved',complete=True)}
    reindex(snapshot)
    configured = next(r for r in snapshot.semantic.configured_relations.values() if r.relation=='dns_record')
    assert configured.address == '192.0.2.1' and configured.target_hosts == (provider.name,)
    assert snapshot.dns_lookups['lookup'].addresses == ('192.0.2.2',)
    assert snapshot.hosts[observed.asset].dns_names['node.example'].addresses == ('192.0.2.2',)
    assert configured._storage_target[0] is patch.services['dns'].dns.records[0]
    assert query(snapshot, "MATCH (r:ConfiguredRelation) RETURN r.address AS configured_ip") == [
        {'configured_ip':'192.0.2.1'}]


def test_unchanged_host_tuples_are_shared_but_later_header_updates_do_not_change_a_view():
    snapshot, asset = graph()
    host = snapshot.hosts[asset]
    host.aliases = ('alias',)
    host.checkmk_groups = ('linux',)
    host.checkmk_parents = ('parent',)
    reindex(snapshot)
    host = snapshot.hosts[asset]
    view = snapshot.semantic.hosts[host.name]
    for field in ('aliases','checkmk_groups','checkmk_parents'):
        assert getattr(view,field) is getattr(host,field)
    host.aliases = ('new',)
    assert view.aliases == ('alias',)
    host.checkmk_groups = [' linux ', 'linux']
    reindex(snapshot)
    assert snapshot.semantic.hosts[host.name].checkmk_groups == ('linux',)


@pytest.mark.parametrize('condition', [{}, {'missing':'dns_record'}, {'relation':True}, None])
def test_invalid_source_conditions_cannot_enter_reference_policies(condition):
    document = yaml.safe_load((Path(__file__).parents[1]/'YAML/schema.yml').read_text())
    document['kinds']['ConfiguredRelation']['storage_aliases']['when'] = condition
    with pytest.raises(SchemaError):
        Declaration(document)


def test_reviewed_inventory_covers_every_model_field_and_preserves_its_contract():
    sources = Path(__file__).parents[1]
    audit = yaml.safe_load((sources/'docs/deduplication-audit.yml').read_text())
    document = yaml.safe_load((sources/'YAML/schema.yml').read_text())
    kinds = GraphSchema(QuerySchema(default_catalogue())).document()['kinds']
    assert audit['schema_version'] == document['version']
    assert audit['reviewed_links'] == default_declaration().storage_links
    assert set(audit['reviewed']) == set(kinds)
    for kind, definition in kinds.items():
        reviewed = audit['reviewed'][kind]
        assert set(reviewed['fields']) == set(definition['fields']), kind
        assert audit['groups'][reviewed['group']]['reason']
    keys=('type','unit','ref','alias_of','storage_alias_of','storage_alias_when','virtual')
    contract={k:{n:{a:s[a] for a in keys if a in s} for n,s in d['fields'].items()} for k,d in kinds.items()}
    fingerprint=hashlib.sha256(json.dumps(contract,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    assert fingerprint == audit['contract_sha256']
    assert audit['types'] == len(kinds)
    assert audit['fields'] == sum(len(d['fields']) for d in kinds.values())


def test_transient_metric_adapters_match_schema_and_indexes_reuse_occurrences():
    from nerdush.topology2 import metrics
    declaration = default_declaration()
    for name in ('Metric','Threshold','LiveSource','SensorReading'):
        assert {f.name for f in fields(getattr(metrics,name))} == set(declaration.kinds[name]['fields'])
    parsed = metrics.parse_metrics('x=1 x=2 precise=0.12345678901234567890123456789')
    assert parsed['precise'] is parsed.observations[2]
    assert len(parsed.observations) == 3
    with pytest.raises(ValueError, match='ambiguous'):
        parsed['x']
