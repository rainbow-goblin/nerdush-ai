"""Public queries preserve source identity, component dimensions and quantities."""
from unittest.mock import AsyncMock

import pytest

from nerdush.infrastructure_query.metric_catalog import document
from nerdush.presentation.answer import render_answer
from test_request_measurements import metric_runtime as metric_runtime, runtime as runtime, draft_for
from test_topology2_query import environment as environment
from test_cypher import evaluate


async def test_metric_ip_alias_uses_canonical_identity_before_matching_rows(metric_runtime, monkeypatch):
    _, service, _, _ = metric_runtime
    resolve = service.resolve_identity
    async def identity(value):
        return await resolve('alpha' if value == '192.0.2.8' else value)
    monkeypatch.setattr(service, 'resolve_identity', identity)
    r = await service.query("CALL infrastructure.metrics(['load1'],{hosts:['192.0.2.8','alpha']}) "
                            "YIELD row RETURN row.host AS host,row.load1 AS value", scope='metrics')
    assert r['rows'] == [{'host': 'alpha', 'value': 0.91}]
    assert r['query_complete'] and not r['issues']
    assert r['target_coverage'] == ['alpha']
    assert r['target_resolutions']['192.0.2.8']['canonical_name'] == 'alpha'


async def test_ambiguous_metric_target_never_triggers_a_fleet_read(metric_runtime, monkeypatch):
    _, service, _, source = metric_runtime
    monkeypatch.setattr(service, 'resolve_identity', AsyncMock(return_value={'status':'ambiguous'}))
    r = await service.query("CALL infrastructure.metrics(['load1'],{hosts:['shared']}) YIELD row RETURN row", scope='metrics')
    assert not source.calls and not r['query_complete']
    assert any(i['code']=='unresolved_identity' for i in r['issues'])


def test_component_metric_catalogue_reuses_selectors_units_and_dimensions():
    d = document()
    assert d['gpu.temp']['unit'] == 'degree_celsius'
    assert d['gpu.temp']['column'] == 'gpu_temp'
    assert d['gpu.temp']['commands'] == ['check_mk-nvidia_smi_temperature']
    assert {'memory.mem_used_percent','disk_io.disk_utilization','filesystem.fs_used_percent','interface.inbound'} <= d.keys()


async def test_two_gpu_temperatures_keep_device_service_time_and_rendered_unit(metric_runtime):
    agent, service, graph, source = metric_runtime
    when = source.rows[0]['last_check']
    source.rows = [{'host_name':'alpha','description':f'Nvidia GPU Temperature 0000:0{n}:00.0',
                    'check_command':'check_mk-nvidia_smi_temperature','perf_data':f'temp={temperature}',
                    'last_check':when-n,'state':0,'plugin_output':'GPU temperature'}
                   for n,temperature in [(1,0),(2,48)]]
    r = await service.query("CALL infrastructure.metrics(['gpu.temp'],{hosts:['alpha'],freshness:'live'}) "
        "YIELD row RETURN row.host AS host,row.component AS gpu,row.gpu_temp AS temperature,row.last_check AS checked ORDER BY gpu",scope='metrics')
    full = graph.result(r['result_ref'], scope='metrics')
    assert [row['temperature'] for row in full['rows']] == [0,48], r
    assert [row['gpu'] for row in full['rows']] == ['00000000:01:00.0','00000000:02:00.0']
    assert r['column_semantics']['temperature']['unit'] == 'degree_celsius'
    assert r['query_complete'], r
    assert len(r['metric_coverage']['alpha']['gpu_temp']['observations']) == 2
    answer = render_answer(draft_for(agent,r['result_ref']),graph,scope='metrics',
                           settings=agent.settings.e0.presentation,declaration=agent.settings.e0_declaration)
    assert '°C' in answer and '48' in answer


@pytest.mark.parametrize('text,value', [
    ("RETURN datetime('2026-10-18T03:00:00+03:00').epochSeconds AS v",1792281600.0),
    ("RETURN duration('P1DT2H').totalSeconds AS v",93600),
    ("RETURN duration({months:1}).totalSeconds AS v",None),
    ("RETURN duration.between(datetime('2026-10-18T01:00:00Z'),datetime('2026-10-18T04:00:00+02:00')).totalSeconds AS v",3600),
    ("RETURN log10(100.0) AS v",2.0),
    ("RETURN infra.percent(1,4) AS v",25.0),
    ("RETURN infra.percent(1,0) AS v",None),
    ("UNWIND [1,2,3,10,null] AS x RETURN percentileCont(x,0.5) AS v",2.5),
    ("UNWIND [1,2,3,10,null] AS x RETURN percentileDisc(x,0.5) AS v",2),
])
def test_temporal_statistical_and_quantity_expressions(environment,text,value):
    assert evaluate(environment,text)['rows'] == [{'v':value}]


def test_query_clock_is_pinned_and_source_aggregate_units_survive(environment):
    r = evaluate(environment,'RETURN timestamp() AS a,timestamp() AS b')
    assert r['rows'][0]['a']==r['rows'][0]['b']
    r = evaluate(environment,'MATCH (h:Host) RETURN sum(h.hardware.memory.usable_bytes) AS total')
    m = r['column_semantics']['total']
    assert m['unit']=='byte' and m['source_backed'] and m['derived']
    assert 'field' not in m and 'kind' not in m


def test_new_quantity_units_are_accepted_by_terminal_schema(metric_runtime):
    agent,_,_,_ = metric_runtime
    column = agent.standard.models['Column']
    for unit in ['celsius','degree_celsius','volt','milliampere','decibel_milliwatt','second','percent']:
        assert column.model_validate({'key':'value','unit':unit}).unit==unit
