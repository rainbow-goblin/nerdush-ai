"""Host reachability, optional readings and retained record contracts use one E0 path."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import re
from unittest.mock import AsyncMock

import pytest

from nerdush.infrastructure_query.adapters import LiveAdapter
from nerdush.infrastructure_query.capabilities import compact_index
from nerdush.infrastructure_query.procedures import document
from nerdush.observations.adapters import normalize_result
from nerdush.presentation.answer import render_answer
from nerdush.telegram.paging import PendingReply
from nerdush.topology2.cypher_graph import GraphSchema
from test_agent_service import profile_runtime
from test_presentation_profiles import draft_for, render


@pytest.fixture
def runtime(monkeypatch):
    """Exercise the deployed default profiles, schema and query implementation."""
    return profile_runtime.__wrapped__(monkeypatch)


class StatusSource:
    """Supply typed native tables; keep source transport separate from the real compiler."""

    def __init__(self):
        now = datetime.now(UTC).timestamp()
        self.calls = []
        self.service_error = None
        self.hosts = [dict(name=name, state=state, has_been_checked=checked, last_check=now,
                           num_services_warn=warn, num_services_crit=0, num_services_unknown=0)
                      for name, state, checked, warn in [('alpha', 0, 1, 1), ('beta', 1, 1, 0),
                                                          ('gamma', 0, 0, 0)]]
        self.services = [dict(host_name='alpha', description=service, check_command=command,
                              state=0, last_check=now, plugin_output='source observation', perf_data=perf)
                         for service, command, perf in [
                             ('CPU utilization', 'check_mk-kernel_util', 'util=0;;;;'),
                             ('Memory', 'check_mk-mem_linux', 'mem_used_percent=37.5;;;;')]]

    async def query(self, query):
        """Apply the transported identity regex, with exact native numeric/time types."""
        self.calls.append(query)
        schema = query.startswith('GET columns')
        table = (query.split('Filter: table = ', 1)[1].splitlines()[0] if schema
                 else query.splitlines()[0][4:])
        rows = self.hosts if table == 'hosts' else self.services
        if schema:
            return {'rows': [{'name': key, 'type': ('time' if key == 'last_check' else
                'int' if isinstance(value, int) else 'string')} for key, value in rows[0].items()],
                    'query_complete': True}
        if table == 'services' and self.service_error:
            return {'error': self.service_error, 'source': 'livestatus', 'query_complete': False}
        for line in query.splitlines():
            if line.startswith(('Filter: name ~ ', 'Filter: host_name ~ ')):
                key, pattern = line[8:].split(' ~ ', 1)
                rows = [row for row in rows if re.search(pattern, row[key])]
        columns = next(line[9:].replace(',', ' ').split() for line in query.splitlines()
                       if line.startswith('Columns: '))
        return {'rows': [{key: row.get(key) for key in columns} for row in rows],
                'source': 'livestatus', 'query_complete': True}


def install(runtime):
    """Use the registered Checkmk adapter with no infrastructure or model requests."""
    agent, _, _, graph = runtime
    service = agent.infrastructure_service
    source = StatusSource()
    service.adapters['checkmk'] = LiveAdapter(source, service.protocol)
    service.live = source
    service.priority = ('checkmk',)
    service.enabled = lambda name: name == 'checkmk'
    graph.observation_policy = agent.settings.observations
    graph.begin_scope('status')
    return agent, service, graph, source


@pytest.mark.parametrize('projection,path', [
    ('row.name AS host,row.state AS state', 'row.host'),
    ('row', 'row.row.name'),
    ('row AS check', 'row.check.name'),
])
async def test_original_return_shape_survives_reuse_without_recollection(runtime, projection, path):
    _, service, graph, source = install(runtime)
    result = await service.query("CALL infrastructure.collection('hosts',"
        "{hosts:['alpha','beta'],columns:['name','state'],freshness:'live'}) YIELD row RETURN "
        + projection, scope='status')
    assert result['result_ref'], result
    before = deepcopy(graph.result(result['result_ref'], scope='status'))
    calls = len(source.calls)
    invalid = await service.query('CALL topology.result($ref) YIELD row RETURN row.missing',
        parameters={'ref': result['result_ref']}, scope='status')
    assert not invalid['query_complete']
    assert any('unknown_field' in item['message'] for item in invalid['issues'])
    reused = await service.query('CALL topology.result($ref) YIELD row RETURN ' + path
        + ' AS host ORDER BY host', parameters={'ref': result['result_ref']}, scope='status')
    assert graph.result(reused['result_ref'], scope='status')['rows'] == [
        {'host': 'alpha'}, {'host': 'beta'}], reused
    assert len(source.calls) == calls
    assert graph.result(result['result_ref'], scope='status') == before


async def test_executable_option_registry_is_published_and_rejected_hosts_does_no_io(runtime):
    _, service, _, source = install(runtime)
    published = document()
    assert published['infrastructure.problems']['options'] == ['severity', 'actionable', 'host']
    assert 'hosts' in published['infrastructure.collection']['options']
    index = compact_index(service, GraphSchema(service.graph.schema))
    assert 'infrastructure.problems(options?) YIELD row; options={severity,actionable,host}' in index
    result = await service.query("CALL infrastructure.problems({hosts:['alpha','beta']}) "
                                 'YIELD row RETURN row', scope='status')
    assert not result['query_complete'] and not source.calls
    assert any('allowed=' in item['message'] for item in result['issues'])


async def test_status_guide_query_keeps_checked_and_unchecked_host_states(runtime):
    agent, service, graph, source = install(runtime)
    guide = agent.settings.e0_declaration.query_guides['host_status']
    query = guide[guide.index("CALL infrastructure.collection('hosts'"):guide.index('\nState 0=')]
    result = await service.query(query, parameters={'hosts': ['alpha', 'beta', 'gamma']}, scope='status')
    rows = graph.result(result['result_ref'], scope='status')['rows']
    assert [(row['host'], row['host_state']) for row in rows] == [
        ('alpha', 0), ('beta', 1), ('gamma', None)], result
    assert rows[0]['warnings'] == 1
    assert all('GET hosts' in call or 'GET columns' in call for call in source.calls)
    assert all('Columns: ' in call for call in source.calls)


async def test_empty_problem_selection_does_not_replace_native_host_state(runtime, monkeypatch):
    _, service, graph, _ = install(runtime)
    monkeypatch.setattr(type(service.repository.reader), 'run', AsyncMock(return_value=[]))
    problems = await service.query("CALL infrastructure.problems({host:'beta',actionable:false}) "
                                   'YIELD row RETURN row', scope='status')
    assert problems['query_complete'] and not problems['rows'], problems
    state = await service.query("CALL infrastructure.collection('hosts',"
        "{hosts:['alpha','beta'],columns:['name','state'],freshness:'live'}) "
        'YIELD row RETURN row.name AS host,row.state AS state ORDER BY host', scope='status')
    assert graph.result(state['result_ref'], scope='status')['rows'] == [
        {'host': 'alpha', 'state': 0}, {'host': 'beta', 'state': 1}]


async def test_failed_optional_metric_read_preserves_the_existing_status_selection(runtime):
    _, service, graph, source = install(runtime)
    state = await service.query("CALL infrastructure.collection('hosts',"
        "{hosts:['alpha','beta'],columns:['name','state'],freshness:'live'}) "
        'YIELD row RETURN row.name AS host,row.state AS host_state', scope='status')
    original = deepcopy(graph.result(state['result_ref'], scope='status'))
    source.service_error = 'metric source unavailable'
    metrics = await service.query("CALL infrastructure.metrics(['cpu.util'],"
        "{hosts:['alpha','beta'],freshness:'live'}) YIELD row RETURN row", scope='status')
    assert not metrics['query_complete'] and metrics['issues'], metrics
    assert graph.result(state['result_ref'], scope='status') == original
    assert original['rows'] == [{'host': 'alpha', 'host_state': 0}, {'host': 'beta', 'host_state': 1}]


async def test_partial_optional_metrics_preserve_all_host_rows_zero_and_source_times(runtime):
    agent, service, graph, source = install(runtime)
    state = await service.query("CALL infrastructure.collection('hosts',"
        "{hosts:['alpha','beta','gamma'],columns:['name','state','has_been_checked','last_check'],freshness:'live'}) "
        'YIELD row RETURN row.name AS host,CASE WHEN row.has_been_checked=1 THEN row.state ELSE null END '
        'AS host_state,row.last_check AS checked', scope='status')
    metrics = await service.query("CALL infrastructure.metrics(['cpu.util','memory.mem_used_percent'],"
        "{hosts:['alpha','beta','gamma'],freshness:'live'}) YIELD row "
        'RETURN row.host AS host,row.cpu_util AS cpu,row.memory_mem_used_percent AS ram,row.last_check AS checked',
        scope='status')
    assert metrics.get('result_ref'), metrics
    assert not metrics['query_complete']  # beta and gamma have no component readings.
    calls = len(source.calls)
    combined = await service.query('CALL topology.result($metrics) YIELD row WITH collect(row) AS readings '
        'CALL topology.result($state) YIELD row '
        'RETURN row.host AS host,row.host_state AS host_state,row.checked AS checked,'
        'head([m IN readings WHERE m.host=row.host AND m.cpu IS NOT NULL | m.cpu]) AS cpu,'
        'head([m IN readings WHERE m.host=row.host AND m.ram IS NOT NULL | m.ram]) AS ram ORDER BY host',
        parameters={'state': state['result_ref'], 'metrics': metrics['result_ref']}, scope='status')
    rows = graph.result(combined['result_ref'], scope='status')['rows']
    assert len(rows) == 3 and rows[0]['cpu'] == 0 and rows[0]['ram'] == 37.5, combined
    assert rows[1]['host_state'] == 1 and rows[1]['cpu'] is None
    assert rows[2]['host_state'] is None and rows[2]['ram'] is None
    assert [row['checked'] for row in rows] == [row['last_check'] for row in source.hosts]
    assert len(source.calls) == calls
    draft = agent.standard.answer_model.model_validate({'presentation': {
        'kind': 'table', 'purpose': 'overview', 'result_refs': [combined['result_ref']],
        'result_profiles': {combined['result_ref']: {'profile': 'host_status',
            'bindings': {'F0713': 'host', 'F0714': 'host_state', 'F0715': 'cpu', 'F0716': 'ram'}}}}})
    answer = render_answer(draft, graph, scope='status', settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration, language='en')
    assert '🟢 UP' in answer and '🔴 DOWN' in answer and '0 %' in answer
    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=40)
    assert len([unit for unit in pending.units if unit.row]) == 3
    assert all(not unit.shared_host for unit in pending.units if unit.row)


@pytest.mark.parametrize('language', ['en', 'ru', 'he', 'es', 'pt'])
def test_status_profile_keeps_indicators_first_and_long_details_out_of_primary_table(runtime, language):
    agent, _, _, graph = runtime
    rows = [dict(host=host, native_state=state, cpu=0, ram=12.5, problems='1/0', finding='detail ' * 100)
            for host, state in [('alpha', 0), ('beta', 1), ('gamma', 2)]]
    original = deepcopy(rows)
    draft, ref = draft_for(agent, graph, rows, 'host_status', {
        'F0713': 'host', 'F0714': 'native_state', 'F0715': 'cpu', 'F0716': 'ram',
        'F0717': 'problems', 'F0720': 'finding'})
    answer = render(agent, graph, draft, language)
    table = answer.tables[0]
    assert table.headers[:2] == (('Хост', 'Статус') if language == 'ru' else ('Host', 'State'))
    assert len(table.headers) == 5 and table.rows == 3
    assert all(value in answer for value in ['🟢 UP', '🔴 DOWN', '🟠 UNREACHABLE'])
    assert 'detail ' * 100 not in str(answer)
    assert table.detail_rows and 'detail ' in table.detail_rows[0][0][0]
    assert graph.result(ref, scope='profiles')['rows'] == original


def test_stale_status_remains_stale_when_reformatted(runtime):
    agent, _, _, graph = runtime
    when = (datetime.now(UTC) - timedelta(days=2)).timestamp()
    result = normalize_result({'source': 'livestatus', 'rows': [
        {'host': 'alpha', 'state': 0, 'last_check': when}]}, agent.settings.observations)
    rows = result.pop('rows')
    draft, ref = draft_for(agent, graph, rows, 'host_status',
        {'F0713': 'host', 'F0714': 'state'}, **result)
    before = deepcopy(graph.result(ref, scope='profiles'))
    answer = render(agent, graph, draft)
    assert '🟢 UP' in answer
    assert graph.result(ref, scope='profiles') == before
    assessments = before['observations']['assessments']['by_evidence']
    assert any(item['freshness'] == 'stale' for item in assessments.values())
