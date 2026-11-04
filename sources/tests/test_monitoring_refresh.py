"""Stale live reads trigger acquisition; reading time never replaces check time."""
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.infrastructure_query.monitoring import refresh_problems
from nerdush.observations.adapters import normalize_result, observe_value, resolve_origin
from nerdush.observations.lineage import inherited_evidence
from nerdush.observations.records import ObservationSettings


def scenario(*, checked, state=2, issues=()):
    policy = ObservationSettings(freshness_max_age_seconds={'livestatus': 300})
    now = datetime.now(UTC).timestamp()
    original = {'source': 'livestatus', 'query_complete': True,
                'observed_at': datetime.now(UTC).isoformat(),
                'counts': {'services': 1, 'hosts': 0},
                'rows': [{'host': 'alpha', 'host_name': 'alpha', 'service': 'Disk', 'kind': 'services',
                          'state': 'CRIT', 'output': 'old', 'last_check': now - 600,
                          'last_state_change': now - 700, 'age_seconds': 700}]}
    fresh = normalize_result({'source': 'livestatus', 'query_complete': not issues,
        'source_attempts': ['checkmk', 'ssh'], 'issues': list(issues),
        'rows': [{'host_name': 'alpha', 'description': 'Disk', 'state': state,
                  'plugin_output': 'new', 'last_check': checked, 'last_state_change': now - 10}]}, policy)
    history = []
    def retain(value, **kwargs):
        history.append(deepcopy(value))
        return {'result_ref': 'refresh-observations' if 'refresh_attempts' in value else 'original-problem-observations'}
    service = SimpleNamespace(graph=SimpleNamespace(observation_policy=policy, retain_report=retain),
                              repository=SimpleNamespace(reader=SimpleNamespace(catalogue=SimpleNamespace(components={}))),
                              priority=(), adapters={},
                              _query_legacy=AsyncMock(return_value=fresh))
    return service, original, history


async def test_stale_problem_uses_new_measurement_from_shared_live_plan():
    checked = datetime.now(UTC).timestamp()
    service, original, history = scenario(checked=checked)
    result = await refresh_problems(service, original, scope='turn')
    assert result['rows'][0]['output'] == 'new' and result['rows'][0]['last_check'] == checked
    assert 'Freshness: live' in service._query_legacy.await_args.args[0]
    assert 'Host: alpha' in service._query_legacy.await_args.args[0]
    assert service._query_legacy.await_args.kwargs['retain_result'] is False
    assert result['refresh_previous_result_ref'] == 'original-problem-observations'
    assert history[0]['rows'] == original['rows']
    observation = observe_value(result, 0, 'last_check')
    assert all(resolve_origin(result['observations']['groups'], ref).freshness()[0] == 'fresh'
               for ref in observation.evidence_ids)


async def test_unchanged_old_measurement_keeps_time_and_reports_failed_refresh():
    service, original, history = scenario(checked=datetime.now(UTC).timestamp() - 600,
        issues=[{'source': 'ssh', 'code': 'source_disabled', 'message': 'Disabled by configuration'}])
    result = await refresh_problems(service, original, scope='turn')
    assert service._query_legacy.await_count == 1 and result['rows'] == original['rows']
    assert any(issue['code'] == 'fresh_measurement_unavailable' for issue in result['issues'])
    assert any(issue['code'] == 'source_disabled' for issue in history[0]['refresh_attempts'][0]['issues'])


async def test_confirmed_recovery_leaves_problem_rows_and_remains_in_refresh_evidence():
    service, original, history = scenario(checked=datetime.now(UTC).timestamp(), state=0)
    result = await refresh_problems(service, original, scope='turn')
    assert result['rows'] == [] and result['counts'] == {'services': 0, 'hosts': 0}
    assert history and result['refresh_attempts']
    assert history[1]['rows'][0]['record']['state'] == 0
    assert result['refresh_evidence_result_ref'] == 'refresh-observations'
    proof = result['observations']['default_evidence_ids']
    assert proof and all(resolve_origin(result['observations']['groups'], ref).freshness()[0] == 'fresh'
                         for ref in proof)


async def test_large_refresh_retains_all_reads_in_one_entry_with_nested_cell_lineage():
    checked = datetime.now(UTC).timestamp()
    service, original, history = scenario(checked=checked)
    original['rows'] = [{**original['rows'][0], 'host': f'node{index}', 'host_name': f'node{index}'}
                        for index in range(70)]
    original['counts']['services'] = len(original['rows'])
    old = normalize_result(original, service.graph.observation_policy)['observations']

    async def read(query, **kwargs):
        host = next(line[6:] for line in query.splitlines() if line.startswith('Host: '))
        fresh = normalize_result({'source': 'livestatus', 'query_complete': True,
            'source_attempts': ['checkmk'],
            'rows': [{'host_name': host, 'description': 'Disk', 'state': 0,
                      'plugin_output': 'recovered', 'last_check': checked}]}, service.graph.observation_policy)
        fresh['observations']['groups'].update(old['groups'])
        fresh['observations']['row_overrides']['0']['cells'] = {
            'plugin_output': {'evidence_ids': inherited_evidence(old, 0, 'output')}}
        return fresh

    service._query_legacy.side_effect = read
    result = await refresh_problems(service, original, scope='turn')
    assert result['rows'] == [] and result['counts']['services'] == 0
    assert service._query_legacy.await_count == 70
    assert all(call.kwargs['retain_result'] is False for call in service._query_legacy.await_args_list)
    assert len(history) == 2 and len(history[1]['rows']) == 70
    assert [row['record']['host_name'] for row in history[1]['rows']] == [f'node{index}' for index in range(70)]
    assert all(attempt['result_ref'] == 'refresh-observations' for attempt in result['refresh_attempts'])
    assert [attempt['start_row'] for attempt in result['refresh_attempts']] == list(range(70))
    for column, expected in [('record.last_check', 'fresh'), ('record.plugin_output', 'stale')]:
        observed = observe_value(history[1], 0, column)
        assert observed.evidence_ids
        assert all(resolve_origin(history[1]['observations']['groups'], ref).freshness()[0] == expected
                   for ref in observed.evidence_ids)
