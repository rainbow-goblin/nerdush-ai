"""DNS inventory preserves identities through production rendering and saved views."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import time
from unittest.mock import AsyncMock

import dns.message
import dns.resolver
import dns.rrset
import pytest
import yaml

from nerdush.dns_resolution import iso_time
from nerdush.presentation.answer import render_answer
from nerdush.telegram.paging import PendingReply
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.dns_enrichment import enrich, project_address_names, reference_is_current
from nerdush.topology2.merge import reindex
from nerdush.topology2.records import DnsNameBinding, Host, Interface, ResolutionBranch, SourceEvidence, SourceOrigin, from_mapping
from test_dns_resolution import graph, service
from test_graph_enrichment_provenance import engine, settings as settings
from test_topology2_semantic import asset, host as host_record


def bindings():
    pairs = []
    for domain, primary, secondary in [('ocp4.internal', '75', '73'), ('evogrid.internal', '55', '53')]:
        pairs.extend((f'{name}.{domain}', f'192.168.{primary}.155' if primary == '75' else f'192.168.{primary}.165')
                     for name in ('node1', 'ceph-node1'))
        pairs.extend((f'{name}.{domain}', f'192.168.{secondary}.{last}')
                     for last, names in [('201', ('central-store', 'central-stor')), ('210', ('operations-store', 'operations-stor'))]
                     for name in names)
    pairs.extend((f'{name}.evogene.secure', ip) for name, ip in [
        ('ceph-node1', '192.168.22.165'), ('node1', '192.168.22.165'),
        ('central-store', '192.168.21.201'), ('operations-store', '192.168.21.210')])
    return {name: {'addresses': [address], 'lookup_keys': ['a' * 64, 'b' * 64],
                   'observed_at': iso_time(), 'expires_at': iso_time(time.time() + 120), 'complete': True}
            for name, address in pairs}


async def rendered(settings, *, purpose='overview', references=False):
    """Render explicit resident SQL selections, with child rows selected by UNWIND."""
    snapshot = graph()
    host = snapshot.hosts[asset(4)]
    host.name = 'node1'
    host.network = replace(host.network, dns_servers=['192.168.75.251', '192.168.75.235'],
                           dns_search=['ocp4.internal.', 'evogrid.internal.'])
    host.dns_names = {name: from_mapping(DnsNameBinding, value) for name, value in bindings().items()}
    reindex(snapshot)
    query = engine(settings, snapshot)
    source = await query.query("MATCH (h:Host) WHERE h.name=$host RETURN h.name AS host,"
        "h.network.dns_servers AS dns_servers,h.network.dns_search AS dns_search,h.dns_names AS dns_names",
        parameters={'host': 'node1'}, scope='dns')
    original = deepcopy(query.result(source['result_ref'], scope='dns'))
    if purpose == 'details':
        refs = [source['result_ref']]
    else:
        # Projection, not a renderer heuristic, chooses the overview fields and
        # the 16 name/address rows. Original diagnostics remain in the source.
        settings_result = await query.query('CALL topology.result($ref) YIELD row RETURN '
            'row.host AS host,row.dns_servers AS dns_servers,row.dns_search AS dns_search',
            parameters={'ref': source['result_ref']}, scope='dns')
        names = await query.query('CALL topology.result($ref) YIELD row UNWIND row.dns_names AS d '
            'RETURN d.key AS dns_name,d.addresses AS addresses ORDER BY dns_name',
            parameters={'ref': source['result_ref']}, scope='dns')
        refs = [settings_result['result_ref'], names['result_ref']]
    draft = settings.agent.interface_standard.answer_model.model_validate({'presentation': {
        'kind': 'table', 'purpose': purpose, 'result_refs': refs, 'show_references': references}})
    answer = render_answer(draft, query, scope='dns',
                           settings=settings.agent.e0.presentation, declaration=settings.agent.e0_declaration)
    assert query.result(source['result_ref'], scope='dns') == original
    return answer


@pytest.mark.parametrize('references', [False, True])
async def test_projected_collection_keeps_names_and_hides_child_diagnostics(settings, references):
    answer = await rendered(settings, references=references)
    assert [table.rows for table in answer.tables] == [1, 16]
    assert all(name in answer for name in bindings())
    assert 'dns name' in answer.lower() and 'addresses' in answer
    assert all(token not in answer for token in ('lookup_keys', 'observed_at', 'expires_at', 'complete', 'a' * 64))
    assert not answer.tables[0].detail_headers
    pending = PendingReply.parse(answer, chunk_size=4096, page_rows=10, width_chars=64,
                                 formats=settings.telegram.message_formats)
    first = pending.view_pages(10)
    pending.position = first[-1].end
    assert (pending.total, pending.shown, pending.remaining) == (17, 10, 7)
    output = json.dumps([page.rich_message for page in first + pending.view_pages(None)])
    assert '<br>' not in output and 'lookup_keys' not in output
    assert '192.168.75.251' in output and '192.168.75.235' in output
    assert all(name in output for name in bindings())
    assert '\u24d8' not in output
    assert not pending.has_extras
    pending.position = 0
    pending.view_mode = 'blocks'
    output = json.dumps([page.rich_message for page in pending.view_pages(None)])
    assert '<br>' not in output and all(name in output for name in bindings())


async def test_explicit_collection_details_retain_diagnostics_and_names(settings):
    answer = await rendered(settings, purpose='details', references=True)
    pending = PendingReply.parse(answer, chunk_size=4096, page_rows=10, width_chars=64,
                                 formats=settings.telegram.message_formats)
    pending.rich_available = True
    output = json.dumps([page.rich_message for page in pending.view_pages(None)])
    assert answer.tables[0].rows == pending.total == 1
    assert 'lookup keys' in output and 'a' * 64 in output
    assert all(name in output for name in bindings())


async def test_negative_without_soa_has_unknown_expiry_and_is_not_cached(monkeypatch):
    response = dns.message.make_response(dns.message.make_query('empty.example', 'AAAA'))
    answer = dns.resolver.Answer(dns.name.from_text('empty.example'), dns.rdatatype.AAAA,
                                 dns.rdataclass.IN, response)
    resolve = AsyncMock(return_value=answer)
    monkeypatch.setattr('dns.asyncresolver.Resolver.resolve', resolve)
    resolver = service()
    resolver._transport = resolver._query
    _, first = await resolver._lookup('192.0.2.53', 'empty.example', 'AAAA', False)
    _, second = await resolver._lookup('192.0.2.53', 'empty.example', 'AAAA', False)
    assert first['complete'] and first['status'] == 'no_answer' and first['expires_at'] is None
    assert not second['cached'] and resolve.await_count == 2
    response.authority.append(dns.rrset.from_text('example.', 300, 'IN', 'SOA', 'ns.example. hostmaster.example. 1 2 3 4 5'))
    _, result = await resolver._lookup('192.0.2.53', 'empty.example', 'AAAA', True)
    assert datetime.fromisoformat(result['expires_at']).timestamp() <= time.time() + 5


async def test_interface_names_match_host_bindings_with_sources_and_ttl_preserved(settings, monkeypatch):
    snapshot = graph()
    host = snapshot.hosts[asset(4)]
    host.network = replace(host.network, interfaces={'eno1': from_mapping(Interface, {
        'name': 'eno1', 'addresses': {'192.168.55.167': {'prefix': 22, 'dns_names': []}}})})
    before = deepcopy(host.sources)
    reindex(snapshot)
    await enrich(snapshot, service(), default_catalogue().declaration)
    assert 'cpb-stor.evogrid.internal' in host.network.interfaces['eno1'].addresses['192.168.55.167'].dns_names
    assert host.sources == before
    query = engine(settings, snapshot)
    result = await query.query("MATCH (h:Host)-[:HAS_INTERFACE]->(i:Interface) WHERE h.name='node3' "
        "UNWIND i.addresses AS a RETURN a.key AS ip,a.dns_names AS names", scope='provenance')
    assert 'cpb-stor.evogrid.internal' in query.result(result['result_ref'], scope='provenance')['rows'][0]['names']
    end = max(datetime.fromisoformat(binding.expires_at).timestamp() for binding in host.dns_names.values()) + 1
    monkeypatch.setattr('nerdush.topology2.dns_enrichment.time.time', lambda: end)
    reindex(snapshot)
    assert 'cpb-stor.evogrid.internal' not in snapshot.by_name
    assert 'cpb-stor' not in snapshot.by_name
    project_address_names(host)
    assert host.network.interfaces['eno1'].addresses['192.168.55.167'].dns_names == []


def test_reported_address_names_keep_their_origin_and_identity_after_dns_expires(monkeypatch):
    snapshot = graph()
    host = snapshot.hosts[asset(4)]
    host.network = replace(host.network, interfaces={'eno1': from_mapping(Interface, {
        'name': 'eno1', 'addresses': {'192.168.55.167': {'prefix': 22, 'dns_names': ['reported.example']}}})})
    host.sources['check_mk'] = from_mapping(SourceEvidence, {'patch': {'network': {'interfaces': {
        'eno1': {'name': 'eno1', 'addresses': {'192.168.55.167': {'prefix': 22, 'dns_names': ['reported.example']}}}}}}})
    original = from_mapping(SourceOrigin, {'source': 'check_mk', 'observed_at': '2000-01-01T00:00:00+00:00'})
    path = 'eno1.addresses.192.168.55.167.dns_names'
    host.resolution.branches['network.interfaces'] = ResolutionBranch(origins={path: original})
    expires = time.time() + 120
    host.dns_names = {name: from_mapping(DnsNameBinding, {
        'addresses': ['192.168.55.167'], 'lookup_keys': [], 'observed_at': iso_time(),
        'expires_at': iso_time(expires), 'complete': True}) for name in ('reported.example', 'dns-only.example')}
    before = deepcopy(host.sources)
    project_address_names(host)
    assert {origin.source for origin in host.resolution.branches['network.interfaces'].origins[path].contributors} == {'check_mk', 'dns'}
    monkeypatch.setattr('nerdush.topology2.dns_enrichment.time.time', lambda: expires + 1)
    reindex(snapshot)
    assert reference_is_current(host, 'reported.example')
    assert not reference_is_current(host, 'dns-only.example')
    project_address_names(host)
    assert host.network.interfaces['eno1'].addresses['192.168.55.167'].dns_names == ['reported.example']
    assert host.resolution.branches['network.interfaces'].origins[path].observed_at == original.observed_at
    assert host.sources == before


async def test_prompt_dns_examples_execute_and_collection_metadata_survives_reuse(settings):
    snapshot = graph()
    host = snapshot.hosts[asset(4)]
    host.name = 'node1'
    host.dns_names = {key: from_mapping(DnsNameBinding, value) for key, value in bindings().items()}
    ips = {ip for value in bindings().values() for ip in value['addresses']}
    host.network = replace(host.network, interfaces={'eno1': from_mapping(Interface, {
        'name': 'eno1', 'addresses': {ip: {'prefix': 22, 'dns_names': []} for ip in ips}})})
    project_address_names(host)
    configured = [{'name': name, 'record_type': 'A', 'value': value['addresses'][0]}
                  for name, value in bindings().items() if not name.endswith('evogene.secure')]
    assert len(ips) == 9 and len(configured) == 12
    for index, provider in enumerate(('pf01', 'pf02'), 5):
        snapshot.hosts[asset(index)] = from_mapping(Host, host_record(index, provider, sources={
            'pfsense_config': {'patch': {'services': {'dns': {'kind': 'dns', 'source': 'pfsense_config',
                'dns': {'records': configured}}}}, 'metadata': {'observed_at': iso_time()}}}))
    reindex(snapshot)
    query = engine(settings, snapshot)
    guide = yaml.safe_load((Path(__file__).parents[1] / 'YAML/prompts/e0_contract.yml').read_text())['query_guides']
    guide = '\n'.join(guide.values())
    examples = [line.split(': ', 1)[1] for line in guide.splitlines() if line.startswith('Example ') and ' DNS ' in line]
    assert len(examples) == 3
    for statement in examples:
        result = await query.query(statement, parameters={'host': 'node1'}, scope='provenance')
        retained = query.result(result['result_ref'], scope='provenance')
        if 'UNWIND h.dns_names' in statement:
            assert len(retained['rows']) == 16
            assert all(row['dns_name'] in host.network.interfaces['eno1'].addresses[ip].dns_names
                       for row in retained['rows'] for ip in row['addresses'])
        if "r.relation='dns_record'" in statement:
            assert len(retained['rows']) == 12
            assert all(set(row['providers']) == {'pf01', 'pf02'} for row in retained['rows'])
    result = await query.query("MATCH (h:Host) WHERE h.name='node1' RETURN h.dns_names AS bindings", scope='provenance')
    original = query.result(result['result_ref'], scope='provenance')
    assert original['column_semantics']['bindings']['collection_kind'] == 'DnsNameBinding'
    derived = await query.query('CALL topology.result($ref) YIELD row RETURN row.bindings AS bindings',
                                parameters={'ref': result['result_ref']}, scope='provenance')
    assert query.result(derived['result_ref'], scope='provenance')['column_semantics']['bindings']['collection_kind'] == 'DnsNameBinding'
