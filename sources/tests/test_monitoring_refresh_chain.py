"""Run stale monitoring through the real query engine and registered adapters.

Only source I/O is fake. Parsing, planning, identity, provider switches, fixed
collector dispatch, freshness, retention, and the public Cypher path are real.
"""
import asyncio
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from nerdush.config import load_settings
from nerdush.infrastructure_query.collectors import FixedCollectorAdapter
from nerdush.memory.selections import SelectionArchive
from nerdush.observations.adapters import observe_value, resolve_origin
from nerdush.topology2.catalogue import default_catalogue
from test_infrastructure_engine import Host, engine


@pytest.fixture(scope='module')
def settings():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv('NERDUSH_TELEGRAM_BOT_TOKEN', 'test-only-token')
        yield load_settings(Path(__file__).parents[1] / 'config.yml')


class Checkmk:
    """Native socket rows keep the Checkmk locator distinct from host identity."""
    def __init__(self, *, native_fresh=False, count=1, command='check_mk-cpu_loads', hosts=('node1',)):
        self.calls = []
        self.native_fresh = native_fresh
        checked = datetime.now(UTC).timestamp() - 600
        self.rows = [{'host_name': host + '.checkmk.internal', 'description': f'check{index}',
                      'state': 2, 'plugin_output': 'old check result', 'last_check': checked,
                      'last_state_change': checked - 60, 'check_command': command,
                      'perf_data': 'load1=1.0;;;;',
                      'state_type': 1, 'acknowledged': 0, 'scheduled_downtime_depth': 0}
                     for host in hosts for index in range(count)]

    async def run(self, name, *, fresh, **kwargs):
        assert fresh is True
        return [dict(row) for row in self.rows] if 'services' in name else []

    async def query(self, query):
        self.calls.append(query)
        if query.startswith('GET columns'):
            return {'rows': [{'name': key, 'type': 'int' if key in {'state', 'state_type',
                'acknowledged', 'scheduled_downtime_depth'} else 'time' if key in {
                'last_check', 'last_state_change'} else 'string'} for key in self.rows[0]],
                'query_complete': True}
        assert query.startswith('GET services')
        columns = next(line[9:].split() for line in query.splitlines() if line.startswith('Columns:'))
        pattern = next((line.split(' ~ ', 1)[1] for line in query.splitlines()
                       if line.startswith('Filter: host_name ~ ')), None)
        selected = [row for row in self.rows if pattern is None or re.fullmatch(pattern, row['host_name'])]
        assert selected, 'use the verified Checkmk locator'
        rows = [{key: row.get(key) for key in columns} for row in selected]
        if self.native_fresh:
            for row in rows:
                row['last_check'] = datetime.now(UTC).timestamp()
                row['plugin_output'] = 'fresh Checkmk result'
        return {'rows': rows, 'source': 'livestatus', 'query_complete': True}


class Backend:
    """Emulate the existing source response and connection API, not its adapter."""
    def __init__(self, *, failed=(), stale=(), gate=None, entered=None):
        self.calls = []
        self.failed, self.stale = set(failed), set(stale)
        self.gate, self.entered = gate, entered

    async def query(self, host, operation, **kwargs):
        self.calls.append((host, operation, kwargs))
        assert kwargs['force_refresh'] is True
        if operation == 'system' and self.gate:
            self.entered.set()
            await self.gate.wait()
        if operation in self.failed:
            return {'error': 'source_read_failed', 'detail': operation}
        checked = datetime.now(UTC).timestamp() - (600 if operation in self.stale else 0)
        data = ({'load_average': {'1m': 0.0, '5m': 0.5, '15m': 0.25}} if operation == 'system'
                else {'operation': operation, 'value': 7})
        return {'data': data, 'collected_at': datetime.fromtimestamp(checked, UTC).isoformat(),
                'cache_hit': operation in self.stale}


def wired(settings, *, linux=None, netconf=None, snmp=None, disabled=(), native_fresh=False,
          count=1, command='check_mk-cpu_loads', platform='linux', hosts=('node1',)):
    """Use shipped source declarations and the production engine/retention stack."""
    checkmk = Checkmk(native_fresh=native_fresh, count=count, command=command, hosts=hosts)
    sources = settings.agent.context_broker.collector_sources
    service = engine(settings, [Host(host, 'asset:' + host, {'ram': 512}) for host in hosts], checkmk,
        priority=('cache', 'checkmk', 'snmp_netconf', 'ssh'),
        enabled=lambda source: source not in disabled and getattr(sources, source, False))
    async def identity(selector):
        service.repository.resolutions.append(selector)
        canonical = selector.split('.', 1)[0]
        assert canonical in hosts
        return {'status': 'verified', 'canonical_name': canonical, 'asset_id': 'asset:' + canonical,
                'platform_family': platform,
                'locators': {'inventory_host': canonical + '.inventory.internal', 'checkmk_host': canonical + '.checkmk.internal',
                             'address': '192.0.2.17'},
                'identity': {'product_uuid': 'machine-uuid', 'aliases': ['node1'], 'ipv4': []}}
    service.repository.resolve_host_identity = identity
    service.repository.reader.run = checkmk.run
    service.repository.reader.catalogue.components = default_catalogue().components
    service.repository.reader.catalogue.collection = default_catalogue().collection
    catalogue = yaml.safe_load((Path(__file__).parents[1] / 'YAML/standards/collectors.yml').read_text())
    backends = {'ssh': {'linux': linux} if linux is not None else {},
                'snmp_netconf': {**({'netconf': netconf} if netconf is not None else {}),
                    **({key: snmp for key in ('snmp_standard', 'snmp_inventory', 'snmp_interfaces')}
                       if snmp is not None else {})}}
    for source, installed in backends.items():
        if installed:
            service.register(FixedCollectorAdapter(source, catalogue['sources'][source], installed,
                topology_settings=settings.topology, query_settings=settings.agent.infrastructure_query,
                observations=settings.agent.observations))
    return service, checkmk


async def public_problems(service):
    response = await service.query("CALL infrastructure.problems({severity:'all',actionable:false}) YIELD row "
                                   "RETURN row.host AS host,row.last_check AS last_check,row.output AS output",
                                   scope='turn')
    assert not response.get('error'), response.get('issues')
    assert response.get('result_ref'), response
    result = service.result(response['result_ref'], scope='turn')
    dependency = next(item for item in result['source_dependencies'] if 'refresh_summary' in item)
    return result, dependency


async def test_failed_and_stale_methods_are_followed_by_actual_fresh_source_read(settings):
    linux = Backend(failed={'checkmk_agent', 'services'}, stale={'cpu'})
    service, checkmk = wired(settings, linux=linux)
    result, acquisition = await public_problems(service)
    assert {call[1] for call in linux.calls} == {'checkmk_agent', 'cpu', 'services', 'system'}
    assert all(call[0] == 'node1.inventory.internal' and call[2]['expected_uuid'] == 'machine-uuid'
               for call in linux.calls)
    assert any(query.startswith('GET services') for query in checkmk.calls)
    assert acquisition['refresh_summary'] == {'methods_exhausted': True, 'checkmk_updated_rows': [],
        'stale_checkmk_rows': [0], 'direct_context_rows': [0], 'without_current_context_rows': []}
    # Direct facts do not become a fresh Checkmk state.
    assert result['rows'][0]['last_check'] == checkmk.rows[0]['last_check']
    current = service.result(acquisition['refresh_current_evidence_result_ref'], scope='turn')
    assert current['refresh_context_only'] is True
    assert settings.agent.interface_standard.normalize_result(current)['freshness']['status'] == 'fresh'
    assert current['rows'][0]['record']['data']['load_average']['1m'] == 0.0
    assert {row['collection'] for row in current['rows']} == {'linux_system'}
    assert current['refresh_history_result_ref'] == acquisition['refresh_evidence_result_ref']
    outcomes = {attempt['collection']: attempt['outcome'] for attempt in current['refresh_attempts']
                if attempt['role'] == 'direct_source_context'}
    assert outcomes['linux_cpu'] == 'stale' and outcomes['linux_system'] == 'fresh_context'
    assert outcomes['linux_checkmk_agent'] == 'source_failed'
    measured = observe_value(current, 0, 'record.data')
    assert all(resolve_origin(current['observations']['groups'], ref).freshness()[0] == 'fresh'
               for ref in measured.evidence_ids)
    history = service.result(acquisition['refresh_evidence_result_ref'], scope='turn')
    assert any(issue['code'] == 'source_failed' for attempt in history['refresh_attempts']
               for issue in attempt.get('issues', []))
    assert len(service.graph.results) <= 5
    # Final current facts and compact attempt reasons survive normal session
    # archival, independently of transient diagnostic report references.
    current_ref = acquisition['refresh_current_evidence_result_ref']
    archive = SelectionArchive(settings.agent.topology2_query)
    assert await archive.save('tenant/chat/session', {current_ref: current}, {'kind': 'table'})
    service.graph.release('turn')
    restored = await archive.load('tenant/chat/session')
    service.graph.begin_scope('next', inherited=restored['results'], primary_refs=restored['primary_refs'])
    saved = service.result(current_ref, scope='next')
    assert saved['rows'][0]['record']['data']['load_average']['1m'] == 0.0
    assert any(issue['code'] == 'source_failed' for attempt in saved['refresh_attempts']
               for issue in attempt.get('issues', []))
    assert len(linux.calls) == 4


async def test_no_failure_result_is_returned_before_all_declared_reads_complete(settings):
    entered, gate = asyncio.Event(), asyncio.Event()
    linux = Backend(failed={'checkmk_agent', 'cpu', 'services', 'system'}, entered=entered, gate=gate)
    service, _ = wired(settings, linux=linux)
    task = asyncio.create_task(public_problems(service))
    await asyncio.wait_for(entered.wait(), timeout=5)
    assert not task.done()
    gate.set()
    result, acquisition = await task
    assert {call[1] for call in linux.calls} == {'checkmk_agent', 'cpu', 'services', 'system'}
    assert acquisition['refresh_summary']['without_current_context_rows'] == [0]
    assert 'refresh_current_evidence_result_ref' not in acquisition
    assert any(issue['code'] == 'fresh_measurement_unavailable' and issue['methods_exhausted']
               for issue in result['issues'])


async def test_source_switch_is_respected_and_skipped_methods_have_reasons(settings):
    linux = Backend()
    service, _ = wired(settings, linux=linux, disabled={'ssh'})
    _, acquisition = await public_problems(service)
    assert not linux.calls
    history = service.result(acquisition['refresh_evidence_result_ref'], scope='turn')
    skipped = [attempt for attempt in history['refresh_attempts'] if attempt.get('role') == 'direct_source_context']
    assert {'linux_checkmk_agent', 'linux_cpu', 'linux_services', 'linux_system'} <= {attempt['collection'] for attempt in skipped}
    assert all(any(issue['code'] == 'source_disabled' for issue in attempt['issues']) for attempt in skipped)
    assert acquisition['refresh_summary']['without_current_context_rows'] == [0]


async def test_netconf_reads_are_attempted_and_platform_mismatches_do_not_open_ssh(settings):
    linux, netconf = Backend(), Backend(failed={'system'})
    service, _ = wired(settings, linux=linux, netconf=netconf, platform='junos')
    _, acquisition = await public_problems(service)
    assert not linux.calls
    assert {call[1] for call in netconf.calls} == {'alarms', 'system', 'routing_engine'}
    current = service.result(acquisition['refresh_current_evidence_result_ref'], scope='turn')
    assert {row['collection'] for row in current['rows']} == {'junos_alarms', 'junos_routing_engine'}
    assert acquisition['refresh_summary']['without_current_context_rows'] == []


async def test_shared_check_population_reuses_host_method_reads(settings):
    linux = Backend()
    service, checkmk = wired(settings, linux=linux, count=70)
    checkmk.rows[1]['host_name'] = 'node1'
    _, acquisition = await public_problems(service)
    assert len(linux.calls) == 4
    assert acquisition['refresh_summary']['direct_context_rows'] == list(range(70))
    assert len(service.graph.results) <= 5


async def test_fresh_exact_checkmk_observation_finishes_without_remote_reads(settings):
    linux = Backend()
    service, _ = wired(settings, linux=linux, native_fresh=True)
    result, acquisition = await public_problems(service)
    assert not linux.calls
    assert acquisition['refresh_summary']['checkmk_updated_rows'] == [0]
    assert result['rows'][0]['output'] == 'fresh Checkmk result'


async def test_unknown_plugin_uses_declared_agent_context_without_inventing_equivalence(settings):
    linux = Backend()
    service, checkmk = wired(settings, linux=linux, command='check_mk-custom_check')
    result, acquisition = await public_problems(service)
    assert {call[1] for call in linux.calls} == {'checkmk_agent', 'services', 'system'}
    assert acquisition['refresh_summary']['checkmk_updated_rows'] == []
    assert result['rows'][0]['last_check'] == checkmk.rows[0]['last_check']
    current = service.result(acquisition['refresh_current_evidence_result_ref'], scope='turn')
    assert current['refresh_context_only'] is True


async def test_native_collection_also_acquires_direct_context_and_snapshot_does_not(settings):
    linux = Backend()
    service, _ = wired(settings, linux=linux)
    response = await service.query("CALL infrastructure.collection('services',{host:'node1',"
        "columns:['host_name','description','perf_data','last_check']}) YIELD row "
        "RETURN row.host_name AS host,row.perf_data AS value", scope='turn')
    assert not response.get('error'), response.get('issues')
    assert {call[1] for call in linux.calls} == {'checkmk_agent', 'cpu', 'services', 'system'}
    assert any('refresh_current_evidence_result_ref' in item for item in response['source_dependencies'])
    linux.calls.clear()
    await service.query("CALL infrastructure.collection('services',{host:'node1',freshness:'snapshot',"
        "columns:['host_name','description','last_check']}) YIELD row RETURN row", scope='turn')
    assert not linux.calls


async def test_metric_fleet_keeps_complete_inputs_and_constant_diagnostic_retention(settings):
    hosts = tuple('node' + str(index) for index in range(20))
    linux = Backend(failed={'checkmk_agent', 'services'}, stale={'cpu'})
    service, checkmk = wired(settings, linux=linux, hosts=hosts)
    for row in checkmk.rows:
        row['description'] = 'CPU load'
    response = await service.query("CALL infrastructure.metrics(['load1'],{hosts:$hosts,freshness:'live'}) "
        "YIELD row RETURN row.host AS host,row.load1 AS load1,row.last_check AS checked",
        parameters={'hosts': list(hosts)}, scope='turn')
    assert not response.get('error'), response.get('issues')
    result = service.result(response['result_ref'], scope='turn')
    assert len(result['rows']) == len(hosts)
    assert {row['host'] for row in result['rows']} == set(hosts)
    assert all(row['load1'] == 1.0 for row in result['rows']), 'preserve the native value and time'
    assert len(linux.calls) == len(hosts) * 4
    dependency = next(item for item in result['source_dependencies'] if 'refresh_current_evidence_result_ref' in item)
    current = service.result(dependency['refresh_current_evidence_result_ref'], scope='turn')
    assert len(current['rows']) == len(hosts)
    assert all(row['record']['data']['load_average']['1m'] == 0.0 for row in current['rows'])
    assert settings.agent.interface_standard.normalize_result(current)['freshness']['status'] == 'fresh'
    assert len(service.graph.results) <= 5


async def test_same_logical_collection_tries_each_provider_exactly_once(settings):
    linux, netconf = Backend(), Backend(failed={'system'})
    service, _ = wired(settings, linux=linux, netconf=netconf, command='check_mk-custom_check')
    for source, collection in [('ssh', 'linux_system'), ('snmp_netconf', 'junos_system')]:
        adapter = service.adapters[source]
        spec = dict(adapter.collections[collection])
        spec['refresh'] = {'roles': ['services'], 'columns': ['name', 'data'], 'values': ['data']}
        adapter.collections = {'shared_health': spec}
        operation = spec['operation']
        adapter.operations[operation] = {**adapter.operations[operation], 'platforms': ['linux']}
    _, acquisition = await public_problems(service)
    assert len(linux.calls) == len(netconf.calls) == 1
    current = service.result(acquisition['refresh_current_evidence_result_ref'], scope='turn')
    assert current['rows'][0]['record']['data']['load_average']['1m'] == 0.0
    attempts = [attempt for attempt in current['refresh_attempts'] if attempt['role'] == 'direct_source_context']
    assert {attempt['source'] for attempt in attempts} == {'ssh', 'snmp_netconf'}


@pytest.mark.parametrize('reported', [True, False])
async def test_missing_metric_acquires_declared_readers_even_with_fresh_native_check(settings, reported):
    linux = Backend()
    service, checkmk = wired(settings, linux=linux, native_fresh=True)
    for row in checkmk.rows:
        row['last_check'] = datetime.now(UTC).timestamp()
        row['description'] = 'CPU load' if reported else 'unrelated check'
        row['perf_data'] = 'load15=0.5;;;;'
    response = await service.query("CALL infrastructure.metrics(['load1'],{hosts:['node1'],freshness:'live'}) "
                                   "YIELD row RETURN row.host AS host,row.load1 AS load1", scope='turn')
    assert not response.get('error'), response.get('issues')
    result = service.result(response['result_ref'], scope='turn')
    assert result['rows'] == [{'host': 'node1', 'load1': None}]
    assert {call[1] for call in linux.calls} == {'cpu', 'system'}
    dependency = next(item for item in result['source_dependencies'] if 'refresh_summary' in item)
    assert dependency['refresh_summary']['stale_checkmk_rows'] == []
    assert dependency['refresh_summary']['current_context_hosts'] == ['node1']
    current = service.result(dependency['refresh_current_evidence_result_ref'], scope='turn')
    assert any(row['record']['data'].get('load_average', {}).get('1m') == 0.0 for row in current['rows'])


async def test_native_filter_cannot_hide_stale_input_from_acquisition(settings):
    linux = Backend()
    service, _ = wired(settings, linux=linux)
    response = await service._query_legacy('GET services\nHost: node1\nColumns: state\nFilter: state = 1', scope='turn')
    assert response['rows'] == []
    assert {call[1] for call in linux.calls} == {'checkmk_agent', 'cpu', 'services', 'system'}
    assert response['refresh_summary']['stale_checkmk_rows'] == [0]
    current = service.result(response['refresh_current_evidence_result_ref'], scope='turn')
    assert current['rows']


async def test_inventory_uses_its_own_cadence_and_all_declared_inventory_readers(settings):
    linux = Backend()
    service, checkmk = wired(settings, linux=linux, command='check_mk_active-cmk_inv!args')
    checkmk.rows[0]['last_check'] = datetime.now(UTC).timestamp() - 13 * 3600
    response = await service.query("CALL infrastructure.problems({severity:'all',actionable:false}) YIELD row RETURN row", scope='turn')
    assert not response.get('error'), response.get('issues')
    assert not linux.calls and not checkmk.calls, 'daily inventory is not a stale one-minute check'
    assert not any('refresh_summary' in item for item in response.get('source_dependencies', []))
    checkmk.rows[0]['last_check'] = datetime.now(UTC).timestamp() - 25 * 3600
    _, acquisition = await public_problems(service)
    assert {call[1] for call in linux.calls} == {'checkmk_agent', 'cpu', 'hardware', 'memory', 'network', 'services', 'storage', 'system', 'zfs'}
    assert acquisition['refresh_summary']['stale_checkmk_rows'] == [0]
    current = service.result(acquisition['refresh_current_evidence_result_ref'], scope='turn')
    assert all(row['check_rows'] == [0] for row in current['rows'])


class SnmpBackend:
    """Use the registered SNMP methods and native response envelopes."""
    def __init__(self):
        self.calls = []

    def response(self, operation, host, address, **data):
        assert host == 'node1' and address == '192.0.2.17'
        self.calls.append(operation)
        return {'collected_epoch': datetime.now(UTC).timestamp(), **data}

    async def query_standard(self, *, host, address, operation):
        return self.response(operation, host, address, data={'description': 'SNMP system description'})

    async def query_inventory(self, *, host, address):
        return self.response('inventory', host, address, components=[{'index': '1', 'name': 'chassis',
            'model': 'reported model', 'description': 'physical chassis', 'serial_number': 'test-serial'}])

    async def query_interfaces(self, *, host, address):
        return self.response('interfaces', host, address, interfaces=[{'name': 'eth0', 'index': 1,
            'admin_status': 1, 'oper_status': 2, 'speed_mbps': 1000, 'in_octets': 0, 'out_octets': 0}])


@pytest.mark.parametrize('command,expected', [
    ('check_mk-custom_check', {'system'}),
    ('check_mk-if64', {'system', 'interfaces'}),
    ('check_mk_active-cmk_inv', {'system', 'interfaces', 'inventory'})])
async def test_registered_snmp_readers_supply_current_context(settings, command, expected):
    snmp = SnmpBackend()
    service, checkmk = wired(settings, snmp=snmp, command=command)
    checkmk.rows[0]['last_check'] = datetime.now(UTC).timestamp() - 25 * 3600
    _, acquisition = await public_problems(service)
    assert set(snmp.calls) == expected and len(snmp.calls) == len(expected)
    assert acquisition['refresh_summary']['without_current_context_rows'] == []
    current = service.result(acquisition['refresh_current_evidence_result_ref'], scope='turn')
    assert any(row['record'].get('os.description') == 'SNMP system description' for row in current['rows'])
    assert settings.agent.interface_standard.normalize_result(current)['freshness']['status'] == 'fresh'
