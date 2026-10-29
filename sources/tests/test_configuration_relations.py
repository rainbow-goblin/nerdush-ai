"""Exercise configured references, independent DNS failures and safe acquisition offline."""
from types import SimpleNamespace

import pytest

from nerdush.config import DnsResolutionSettings, NetworkDiscoverySettings
from nerdush.dns_resolution import DnsResolutionService
from nerdush.discovery.linux_openssh import LinuxTarget
from nerdush.discovery import pfsense_config as transport
from nerdush.topology2 import dns_enrichment
from nerdush.topology2.build import build
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.dump import as_tree
from nerdush.topology2.merge import reindex
from test_dns_resolution import reply
from test_graph_enrichment_provenance import engine
import test_pfsense_topology as fixture_data
from test_pfsense_topology import acquired, raw, settings as settings


def extended_xml():
    """Supply real pfSense action/VIP selectors and distinct inactive intent."""
    return fixture_data.XML.replace(
        '<vhid>3</vhid>', '<uniqid>examplevip</uniqid><vhid>3</vhid>').replace(
        '<active_interface>lan,opt1</active_interface>',
        '<active_interface>lan,opt1,_vipexamplevip</active_interface>').replace(
        '192.168.55.250 2001:db8::250', '192.168.55.230').replace(
        '<address>192.168.55.161</address>', '<address>192.168.55.235</address>').replace(
        '<backend_serverpool>pool</backend_serverpool>',
        '<secondary>no</secondary><backend_serverpool>pool</backend_serverpool>'
        '<ha_acls><item><name>site</name><expression>host_starts_with</expression><value>api.</value></item></ha_acls>'
        '<a_actionitems><item><action>use_backend</action><use_backendbackend>pool</use_backendbackend>'
        '<acl>site</acl></item></a_actionitems>').replace(
        '<name>servers</name><type>host</type><address>192.168.55.161 192.168.55.162</address>',
        '<name>servers</name><type>host</type><address>198.51.100.234</address>')


async def test_provider_target_reverse_links_preserve_shared_ips_and_rebuild(settings, monkeypatch, tmp_path):
    """Query both directions; removing an asset must remove its old postings."""
    monkeypatch.setattr(fixture_data, 'XML', extended_xml())
    snapshot, _, _ = await acquired(settings, monkeypatch, tmp_path)
    relations = snapshot.semantic.configured_relations
    dns = [r for r in relations.values() if r.relation == 'dns_record']
    assert dns and all(r.binding == 'ambiguous' and r.target_hosts == ('pf01', 'pf02') for r in dns)
    backends = [r for r in relations.values() if r.relation == 'proxy_backend']
    assert backends and all(r.target_hosts == ('pf02',) for r in backends)
    routes = [r for r in relations.values() if r.relation == 'proxy_route']
    assert any(r.condition == 'site' and r.frontend == 'api' and r.name == 'pool'
               and r.port == 6443 and r.listener_port == 443 for r in routes)
    assert not any('firewall' in r.source_path or 'aliases' in r.source_path for r in relations.values())
    assert as_tree(snapshot)['derived']['configured_relations']
    service = engine(settings, snapshot)
    result = await service.query(
        "MATCH (h:Host)<-[:CONFIGURED_FOR]-(r:ConfiguredRelation) WHERE h.name='pf02' "
        "AND r.relation='proxy_backend' RETURN r.provider AS provider,r.port AS port ORDER BY provider", scope='provenance')
    assert len(service.result(result['result_ref'], scope='provenance')['rows']) == 3
    result = await service.query(
        "MATCH (h:Host)-[:PROVIDES_CONFIG]->(r:ConfiguredRelation) WHERE h.name='pf01' "
        "AND r.relation='proxy_backend' RETURN r.target_hosts AS hosts", scope='provenance')
    assert service.result(result['result_ref'], scope='provenance')['rows'][0]['hosts'] == ['pf02']
    removed = next(a for a, h in snapshot.hosts.items() if h.name == 'pf02')
    snapshot.hosts.pop(removed)
    reindex(snapshot)
    assert all('pf02' not in r.target_hosts for r in snapshot.semantic.configured_relations.values())
    assert all(r.target_hosts == ('pf02',) for r in backends)


async def test_dns_comparison_collects_providers_without_merging_different_names(settings, monkeypatch, tmp_path):
    xml = fixture_data.XML.replace('192.168.55.250 2001:db8::250', '192.168.55.235').replace(
        '<host>dns</host><domain>other.internal</domain></item>',
        '<host>dns</host><domain>other.internal</domain></item>'
        '<item><host>HOST-only</host><domain>example.test</domain></item>')
    monkeypatch.setattr(fixture_data, 'XML', xml)
    snapshot, _, _ = await acquired(settings, monkeypatch, tmp_path)
    service = engine(settings, snapshot)
    result = await service.query(
        "MATCH (h:Host)<-[:CONFIGURED_FOR]-(r:ConfiguredRelation) WHERE h.name=$host AND r.relation='dns_record' "
        "AND r.provider IN $providers RETURN r.name AS dns_name,r.address AS address,collect(DISTINCT r.provider) AS providers "
        "ORDER BY address,dns_name", parameters={'host': 'pf02', 'providers': ['pf01', 'pf02']}, scope='dns-comparison')
    rows = service.result(result['result_ref'], scope='dns-comparison')['rows']
    assert rows == [
        {'dns_name': 'dns.other.internal', 'address': '192.168.55.235', 'providers': ['pf01', 'pf02']},
        {'dns_name': 'pf01-only.example.test', 'address': '192.168.55.235', 'providers': ['pf01']},
        {'dns_name': 'pf02-only.example.test', 'address': '192.168.55.235', 'providers': ['pf02']},
        {'dns_name': 'pf1.evogrid.internal', 'address': '192.168.55.235', 'providers': ['pf01', 'pf02']},
    ]


async def test_vip_bindings_and_passive_rules_do_not_become_dns_targets(settings, monkeypatch, tmp_path):
    """Map original VIP selectors without probing passive firewall alias operands."""
    monkeypatch.setattr(fixture_data, 'XML', extended_xml())
    snapshot, _, _ = await acquired(settings, monkeypatch, tmp_path)
    host = next(h for h in snapshot.hosts.values() if h.name == 'pf01')
    dns = host.services['pfsense_config:dns'].dns
    assert '_vipexamplevip' in dns.configured_listen_interfaces
    assert '_vipexamplevip' not in dns.listen_interfaces
    assert '192.168.55.230' in dns.listen_addresses
    assert '192.168.55.251' in dns.listen_addresses
    assert host.sources['pfsense_config'].raw.complete
    references, _ = dns_enrichment.discover(snapshot, settings.dns_resolution)
    assert '198.51.100.234' not in references


async def test_first_failed_unregistered_capture_remains_diagnosable(settings, monkeypatch, tmp_path):
    """A failed first read is not a fabricated asset or an invisible attempt."""
    snapshot, _, _ = await acquired(settings, monkeypatch, tmp_path, fail=True)
    assert {h.name for h in snapshot.hosts.values()} == {'pf01', 'pf02'}
    pending = snapshot.monitoring_targets['pf1.evogrid.internal']
    evidence = pending.sources['pfsense_config']
    assert evidence.metadata.state == 'failed' and evidence.metadata.reason == 'RuntimeError'
    assert evidence.metadata.observed_at is None
    assert evidence.coverage['services'].state == 'failed'
    assert not pending.services
    service = engine(settings, snapshot)
    result = await service.query('MATCH (r:ConfiguredRelation) RETURN count(r) AS records', scope='provenance')
    assert not result['query_complete']


async def test_successful_dns_binding_does_not_inherit_independent_failure(settings, monkeypatch):
    """Successful question coverage is separate from discovery and remote failures."""
    snapshot = build(raw())
    asset = next(a for a, h in snapshot.hosts.items() if h.name == 'pf01')
    refs = {'good.example': [{'host_asset': asset, 'host_name': 'pf01', 'path': 'name'}],
            'bad.example': [{'host_asset': asset, 'host_name': 'pf01', 'path': 'network'}]}
    monkeypatch.setattr(dns_enrichment, 'discover', lambda *_: (refs, ['dns_reference_limit:unrelated-host']))

    async def transport_call(server, name, kind):
        if name == 'bad.example':
            raise TimeoutError()
        return reply(name, kind, ['192.168.55.251'] if name == 'good.example' and kind == 'A' else [])

    resolver = DnsResolutionService(DnsResolutionSettings(servers=['192.0.2.53']),
                                    NetworkDiscoverySettings(), transport=transport_call)
    await dns_enrichment.enrich(snapshot, resolver, default_catalogue().declaration)
    host = snapshot.hosts[asset]
    assert host.dns_names['good.example'].complete
    assert not snapshot.dns_resolutions['good.example'].issues
    assert not snapshot.dns_resolutions['bad.example'].complete
    service = engine(settings, snapshot)
    snapshot.source_failures['pfsense_config:unrelated-target'] = 'failed'
    result = await service.query("MATCH (h:Host) WHERE h.name='pf01' RETURN h.name AS host", scope='provenance')
    assert result['query_complete']
    result = await service.query(
        "MATCH (h:Host)-[:HAS_DNS_NAMES]->(d:DnsNameBinding) WHERE h.name='pf01' "
        "RETURN d.key AS name,d.complete AS complete", scope='provenance')
    assert result['query_complete']


def test_transport_failure_uses_safe_specific_diagnosis(settings, monkeypatch, tmp_path):
    """Only a safe error category crosses the graph acquisition boundary."""
    known = tmp_path / 'known_hosts'
    known.write_text('trusted-key\n')
    settings.topology.pfsense_known_hosts_path = str(known)
    monkeypatch.setattr(transport.subprocess, 'run', lambda *a, **kw: SimpleNamespace(
        returncode=1, stderr=b'Permission denied: secret-private-material', stdout=b''))
    with pytest.raises(transport.PfSenseAcquisitionError) as error:
        transport._read_config_via_scp(LinuxTarget('device', '192.0.2.1', user='root'),
            settings=settings.topology, timeout_seconds=5, max_output_bytes=4096)
    assert error.value.safe_reason == 'pfsense_scp_authentication_failed'
    assert 'secret-private-material' not in str(error.value)


def test_ordinary_dns_table_keeps_metadata_retained_without_empty_disclosures(settings):
    """A useful compact view does not expose timestamp/expiry/owner-only details."""
    from nerdush.presentation.answer import render_answer
    from test_presentation import Results
    rows = [{'host': 'node1', 'name': f'node1-{i}.example', 'addresses': ['192.0.2.1'],
             'observed_at': '2026-10-17T02:52:54+00:00', 'expires_at': '2026-10-17T03:52:54+00:00',
             'complete': True} for i in range(2)]
    service = Results(rows)
    draft = settings.agent.interface_standard.normalize_answer({
        'content': {}, 'presentation': {'kind': 'table', 'purpose': 'list', 'include_rows': True,
        'result_refs': ['result'], 'show_references': True, 'columns': [
            {'key': 'name', 'label': 'DNS name'}, {'key': 'addresses', 'label': 'Address'},
            {'key': 'observed_at', 'label': 'Observed (UTC)'},
            {'key': 'expires_at', 'label': 'Expires (UTC)'}, {'key': 'complete', 'label': 'Lookup complete'}]}})
    answer = render_answer(draft, service, scope='turn', settings=settings.agent.e0.presentation,
        declaration=settings.agent.e0_declaration, language='en')
    assert 'Observed (UTC)' not in answer and 'Expires (UTC)' not in answer
    assert 'Lookup complete' not in answer
    assert all(not table.detail_headers for table in answer.tables)
    assert service.payload['rows'][0]['observed_at'] == rows[0]['observed_at']


def test_proxy_acl_credentials_are_not_retained():
    """Adding ACL routing support must not expose authentication comparison values."""
    payload = transport.parse_pfsense_config(extended_xml().replace(
        '<expression>host_starts_with</expression><value>api.</value>',
        '<expression>http_auth</expression><value>never-retain-credential</value>'))
    acl = payload['haproxy']['frontends'][0]['acls'][0]
    assert acl['redacted'] and acl['value'] is None
    assert 'never-retain-credential' not in str(payload)


async def test_configured_operands_use_provider_patch_when_canonical_values_differ(settings, monkeypatch, tmp_path):
    """Source-owned configuration never borrows a preferred collector's values."""
    snapshot, _, _ = await acquired(settings, monkeypatch, tmp_path)
    host = next(h for h in snapshot.hosts.values() if h.name == 'pf01')
    captured_at = host.sources['pfsense_config'].raw.observed_at
    host.network.dns_servers = ['203.0.113.53']
    host.services.pop('pfsense_config:dns')
    reindex(snapshot)
    relations = [r for r in snapshot.semantic.configured_relations.values() if r.provider == 'pf01']
    upstreams = [r for r in relations if r.relation == 'dns_upstream']
    assert [r.address for r in upstreams] == ['192.168.75.235']
    assert any(r.relation == 'dns_record' for r in relations)
    assert all(r.source_path.startswith('sources.pfsense_config.patch.') for r in relations)
    assert all(r.observed_at == captured_at for r in relations)
    retained, _, _ = await acquired(settings, monkeypatch, tmp_path, previous=snapshot, fail=True)
    assert all(r.observed_at == captured_at for r in retained.semantic.configured_relations.values()
               if r.provider == 'pf01')
