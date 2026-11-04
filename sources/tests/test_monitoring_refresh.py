"""Stale live reads trigger acquisition; reading time never replaces check time."""
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.infrastructure_query.monitoring import refresh_problems
from nerdush.observations.adapters import normalize_result, observe_value, resolve_origin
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
        return {'result_ref': 'original-problem-observations'}
    service = SimpleNamespace(graph=SimpleNamespace(observation_policy=policy, retain_report=retain),
                              _query_legacy=AsyncMock(return_value=fresh))
    return service, original, history


async def test_stale_problem_uses_new_measurement_from_shared_live_plan():
    checked = datetime.now(UTC).timestamp()
    service, original, history = scenario(checked=checked)
    result = await refresh_problems(service, original, scope='turn')
    assert result['rows'][0]['output'] == 'new' and result['rows'][0]['last_check'] == checked
    assert 'Freshness: live' in service._query_legacy.await_args.args[0]
    assert 'Host: alpha' in service._query_legacy.await_args.args[0]
    assert result['refresh_previous_result_ref'] == 'original-problem-observations'
    assert history[0]['rows'] == original['rows']
    observation = observe_value(result, 0, 'last_check')
    assert all(resolve_origin(result['observations']['groups'], ref).freshness()[0] == 'fresh'
               for ref in observation.evidence_ids)


async def test_unchanged_old_measurement_keeps_time_and_reports_failed_refresh():
    service, original, _ = scenario(checked=datetime.now(UTC).timestamp() - 600,
        issues=[{'source': 'ssh', 'code': 'source_disabled', 'message': 'Disabled by configuration'}])
    result = await refresh_problems(service, original, scope='turn')
    assert service._query_legacy.await_count == 1 and result['rows'] == original['rows']
    assert any(issue['code'] == 'fresh_measurement_unavailable' for issue in result['issues'])
    assert any(issue['code'] == 'source_disabled' for issue in result['issues'])


async def test_confirmed_recovery_leaves_problem_rows_and_remains_in_refresh_evidence():
    service, original, history = scenario(checked=datetime.now(UTC).timestamp(), state=0)
    result = await refresh_problems(service, original, scope='turn')
    assert result['rows'] == [] and result['counts'] == {'services': 0, 'hosts': 0}
    assert history and result['refresh_attempts']
    proof = result['observations']['default_evidence_ids']
    assert proof and all(resolve_origin(result['observations']['groups'], ref).freshness()[0] == 'fresh'
                         for ref in proof)
