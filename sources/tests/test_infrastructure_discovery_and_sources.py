"""Whole public pipelines: discovery, source acquisition, unknowns and reuse."""
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nerdush.infrastructure_query.adapters import LiveAdapter
from nerdush.infrastructure_query.pushdown import compile_predicate
from nerdush.topology2.cypher_parser import parse
from test_fixed_collector_adapters import catalogue as catalogue, identity as identity, adapter
from test_request_measurements import metric_runtime as metric_runtime, runtime as runtime
from test_topology2_query import environment as environment
from test_cypher import evaluate


class Wire:
    """Native table boundary: project columns and execute only transported filters."""
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    async def query(self, query):
        self.calls.append(query)
        if query.startswith('GET columns'):
            return {'rows':[{'name':key, 'type':'int' if key in {'state','time'} else 'string'}
                            for key in self.rows[0]], 'query_complete':True}
        columns = re.split(r'[ ,]+', next(line[9:] for line in query.splitlines() if line.startswith('Columns: ')))
        predicates = []
        for line in query.splitlines():
            if line.startswith('Filter: '):
                field, op, value = line[8:].split(None,2)
                if op=='~':
                    predicates.append(lambda r,field=field,value=value: r.get(field) is not None and bool(re.search(value,r[field])))
                elif op in {'>=','<='}:
                    predicates.append(lambda r,field=field,op=op,value=value: r.get(field) is not None and
                            (r[field]>=float(value) if op=='>=' else r[field]<=float(value)))
            elif line.startswith(('And:','Or:')):
                operator,count = line.split(': ')
                count = int(count)
                members = predicates[-count:]
                del predicates[-count:]
                predicates.append(lambda r,members=members,operator=operator:
                                  (all if operator=='And' else any)(p(r) for p in members))
        rows = [row for row in self.rows if all(p(row) for p in predicates)]
        return {'rows':[{key:r.get(key) for key in columns} for r in rows],
                'source':'livestatus', 'query_complete':True}


def install(service, rows):
    source = Wire(rows)
    service.adapters['checkmk'] = LiveAdapter(source, service.protocol, timezone=service.settings.timezone)
    service.live = source
    return source


async def test_pushdown_matches_local_rows_unknowns_and_completeness(metric_runtime):
    _,service,graph,_ = metric_runtime
    source = install(service,[{'host_name':'alpha','description':'CPU load'},
                              {'host_name':'beta','description':'a+b [disk]'}])
    query = "CALL infrastructure.collection('services',{columns:['host_name','description'],freshness:'live'}) "
    query += "YIELD row AS s WHERE s.description=$name RETURN s.host_name AS host,s.description AS service"
    service.settings.predicate_pushdown_enabled = False
    before = await service.query(query,parameters={'name':'a+b [disk]'},scope='metrics')
    service.settings.predicate_pushdown_enabled = True
    after = await service.query(query,parameters={'name':'a+b [disk]'},scope='metrics')
    before,after = (graph.result(r['result_ref'],scope='metrics') for r in (before,after))
    for key in ('rows','query_complete','coverage','issues'):
        assert before[key]==after[key], (key,before,after)
    assert after['rows']==[{'host':'beta','service':'a+b [disk]'}]
    assert after['predicate_pushdown'][0]['local_recheck']
    assert any(r'Filter: description ~ ^a\+b\ \[disk\]$' in call for call in source.calls)


@pytest.mark.parametrize('predicate',["r.host_name='alpha' OR r.description='Disk'",
    "r.host_name='alpha' AND r.description='CPU'", "r.host_name=$host OR (r.description='Disk' AND r.host_name='gamma')"])
async def test_boolean_pushdown_preserves_truth_table_and_native_stack(metric_runtime,predicate):
    _,service,graph,_ = metric_runtime
    install(service,[{'host_name':'alpha','description':'CPU'},{'host_name':'beta','description':'Disk'},
                     {'host_name':'gamma','description':'Disk'}])
    query="CALL infrastructure.collection('services',{columns:['host_name','description'],freshness:'live'}) YIELD row AS r WHERE "+predicate+' RETURN r.host_name AS host ORDER BY host'
    results = []
    for enabled in (False,True):
        service.settings.predicate_pushdown_enabled=enabled
        r = await service.query(query,parameters={'host':'alpha'},scope='metrics')
        results.append(graph.result(r['result_ref'],scope='metrics'))
    for key in ('rows','query_complete','coverage','issues'):
        assert results[0][key]==results[1][key]
    assert results[1]['predicate_pushdown'][0]['local_recheck']


async def test_nullable_predicate_remains_local_and_keeps_unknown_diagnostic(metric_runtime):
    _,service,graph,_ = metric_runtime
    source = install(service,[{'host_name':'alpha','state':2},{'host_name':'beta','state':None},
                              {'host_name':'gamma','state':0}])
    query = "CALL infrastructure.collection('services',{columns:['host_name','state'],freshness:'live'}) "
    query += 'YIELD row WHERE row.state=2 RETURN row.host_name AS host'
    r = await service.query(query,scope='metrics')
    full = graph.result(r['result_ref'],scope='metrics')
    assert full['rows']==[{'host':'alpha'}] and not full['query_complete']
    assert full['coverage']['predicates']=='partial'
    assert 'predicate_pushdown' not in full
    assert not any('Filter: state' in call for call in source.calls)


async def test_nullable_projection_and_auto_source_merge_do_not_push(metric_runtime):
    _,service,_,_ = metric_runtime
    for options in ("columns:['host_name','state'],freshness:'live'", "columns:['host_name'],freshness:'auto'"):
        source = install(service,[{'host_name':'alpha','state':2},{'host_name':'beta','state':None}])
        r = await service.query("CALL infrastructure.collection('services',{"+options+"}) YIELD row "
                                "WHERE row.host_name='alpha' RETURN row.host_name", scope='metrics')
        assert 'predicate_pushdown' not in r
        assert not any('Filter:' in call and not call.startswith('GET columns') for call in source.calls)


def test_pushdown_rejects_mixed_unknowns_substrings_and_null_constants(metric_runtime):
    _,service,graph,_ = metric_runtime
    capability = service.adapters['checkmk'].capability
    for predicate in ("row.host_name='alpha' AND row.state=2", "row.host_name CONTAINS 'a'",
                      'row.host_name=null', "toLower(row.host_name)='alpha'"):
        q = parse('CALL infrastructure.collection(\'services\') YIELD row WHERE '+predicate+' RETURN row',graph.limits)
        assert not compile_predicate(q.branches[0][0].data[3],'row','services',capability,{})


async def test_bulk_collection_deduplicates_canonical_targets_and_retains_unresolved(metric_runtime,monkeypatch):
    _,service,graph,_ = metric_runtime
    install(service,[{'host_name':'alpha','description':'CPU load'}])
    resolve = service.resolve_identity
    async def identity(selector):
        return {'status':'ambiguous'} if selector=='shared' else await resolve('alpha')
    monkeypatch.setattr(service,'resolve_identity',identity)
    r = await service.query("CALL infrastructure.collection('services',{hosts:['alpha','192.0.2.1','shared'],"
        "columns:['host_name','description'],freshness:'live'}) YIELD row RETURN row.host_name AS host",scope='metrics')
    full = graph.result(r['result_ref'],scope='metrics')
    assert full['rows']==[{'host':'alpha'}] and not full['query_complete']
    assert full['target_resolutions']['shared']['status']=='ambiguous'
    assert full['target_resolutions']['192.0.2.1']['canonical_name']=='alpha'
    assert full['target_coverage']==['alpha']
    assert any(i['code']=='unresolved_identity' for i in full['issues'])


async def test_only_ambiguous_bulk_targets_keep_a_typed_empty_selection_without_source_io(metric_runtime,monkeypatch):
    _,service,_,source = metric_runtime
    monkeypatch.setattr(service,'resolve_identity',AsyncMock(return_value={'status':'ambiguous'}))
    r = await service.query("CALL infrastructure.collection('services',{hosts:['shared'],columns:['host_name'],freshness:'live'}) "
                            'YIELD row RETURN row.host_name AS host',scope='metrics')
    assert r['rows']==[] and not r['query_complete'] and r['result_ref'], r
    assert r['target_resolutions']['shared']['status']=='ambiguous' and not source.calls
    assert r['target_coverage']==[]


async def test_live_log_window_uses_event_time_and_declared_host_binding(metric_runtime):
    _,service,graph,_ = metric_runtime
    now = int(datetime.now(UTC).timestamp())
    source = install(service,[{'host_name':'alpha','time':now-60,'message':'recent'},
                              {'host_name':'alpha','time':now-7200,'message':'old'}])
    r = await service.query("CALL infrastructure.collection('log',{host:'alpha',time_range:'1h',"
        "columns:['host_name','time','message'],freshness:'live'}) YIELD row RETURN row.message AS event",scope='metrics')
    full = graph.result(r['result_ref'],scope='metrics')
    assert full['rows']==[{'event':'recent'}] and full['query_complete'], full
    assert full['source_windows'][0]['unit']=='unix_second'
    assert any('Filter: time >=' in call and 'Filter: time <=' in call and 'host_name ~' in call for call in source.calls)


async def test_new_netconf_selector_and_table_reach_existing_backend(catalogue, identity):
    service = SimpleNamespace(query=AsyncMock(return_value={'data':{'route-information':{'table':'inet.0'}},
                               'collected_at':'2026-10-18T00:00:00Z'}))
    source = adapter(catalogue,service,source='snmp_netconf',backend='netconf')
    result = await source.read('junos_route',('data',),identities=[{**identity,'platform_family':'junos'}],
                              freshness='live',options={'Selector':'192.0.2.0/24','Table':'inet.0'})
    service.query.assert_awaited_once_with('node2.internal','route',selector='192.0.2.0/24',table='inet.0',force_refresh=True)
    assert result['query_complete'] and result['rows'][0]['data']['route-information']['table']=='inet.0'


async def test_pfsense_data_keeps_configuration_time_and_passive_rules(catalogue, identity):
    service = SimpleNamespace(query=AsyncMock(return_value={'data':{'host_overrides':[{'name':'storage','ip':'192.0.2.4'}]},
                               'observed_at':'2026-10-18T00:00:00Z','cache_hit':True}))
    source = adapter(catalogue,service,backend='pfsense')
    result = await source.read('pfsense_dns',('data',),identities=[{**identity,'platform_family':'pfsense'}])
    assert result['query_complete']
    assert next(iter(result['observations']['groups'].values()))['source_observed_at']=='2026-10-18T00:00:00+00:00'
    assert 'Passive' in catalogue['sources']['ssh']['collections']['pfsense_aliases']['description']


async def test_capability_and_recipe_discovery_does_not_acquire_sources(metric_runtime):
    agent,service,_,source = metric_runtime
    r = await service.query('CALL infrastructure.capabilities()',scope='metrics')
    assert {'RoutingEngine','ForwardingEngine','OpticsObservation','DnsResolution'} <= r['catalog']['types'].keys()
    assert {'infra.dbm','percentilecont','duration.between'} <= set(r['catalog']['functions'])
    r = await service.query("CALL infrastructure.guide('switch_inventory')",scope='metrics')
    assert 'switch' in r['catalog']['text'].lower()
    r = await service.query("CALL topology.schema(['Port','Interface'])",scope='metrics')
    assert {'Port','Interface'} <= r['catalog']['kinds'].keys()
    assert not source.calls
    signatures = await service.query('CALL infrastructure.functions()',scope='metrics')
    assert signatures['catalog']['functions']['percentilecont']=={'min_arguments':2,'max_arguments':2,'aggregate':True}
    assert signatures['catalog']['functions']['timestamp']['max_arguments']==0
    assert signatures['catalog']['functions']['infra.entityref']=={'min_arguments':1,'max_arguments':1,'aggregate':False}
    # The model index now declares every field and directed endpoint (1.1.28+).
    # Verify discoverability instead of an obsolete pre-expansion byte budget.
    from nerdush.agent.infrastructure_tool import register_infrastructure_tool
    from nerdush.config import ToolLoggingSettings
    from nerdush.topology2.cypher_graph import GraphSchema
    tool = register_infrastructure_tool(service,tool_logging=ToolLoggingSettings(enabled=False),tool_result_encoding='compact',
            standard=agent.standard,declaration=agent.settings.e0_declaration)
    schema = GraphSchema(service.graph.schema)
    lines = tool.description.splitlines()
    for kind, spec in schema.kinds.items():
        line = next(line for line in lines if line.startswith(kind + '('))
        assert all(name + ':' in line for name in spec['fields'])
    assert 'CALL SIGNATURES' in tool.description
    assert 'FUNCTION SIGNATURES' in tool.description
    assert 'infra.entityref(arg1)' in lines
    assert 'timestamp()' in lines
    assert 'range(arg1,arg2,arg3?)' in lines
    assert 'coalesce(arg1,...)' in lines
    assert 'percentilecont(arg1,arg2) aggregate' in lines
    from nerdush.infrastructure_query.capabilities import compact_index
    without_index = register_infrastructure_tool(service,tool_logging=ToolLoggingSettings(enabled=False),
            tool_result_encoding='compact',standard=agent.standard,declaration=agent.settings.e0_declaration,
            include_catalogue=False)
    assert 'infra.entityRef(node)' in without_index.description
    assert compact_index(service,schema) in tool.description
    assert 'infrastructure.guide(' in tool.description
    assert 'DIRECTED RELATIONSHIPS (start->end)' in tool.description
    assert not source.calls


async def test_fresh_nested_quantity_and_aggregate_keep_units_after_saved_result_reuse(metric_runtime):
    _,service,graph,_ = metric_runtime
    class Memory:
        name, requires_target = 'ssh', True
        def supports(self,path):
            return path=='hosts'
        async def describe(self,path):
            return {'name':{'type':'str'},'hardware.memory.usable_bytes':{'type':'int','unit':'byte'}}
        async def read(self,path,fields,**options):
            return {'rows':[{'name':i['canonical_name'],'hardware.memory.usable_bytes':128*1024**3}
                            for i in options['identities']], 'query_complete':True, 'source':'ssh',
                    'collected_at':datetime.now(UTC).isoformat()}
    service.register(Memory())
    service.priority = ('ssh',)
    r = await service.query("CALL infrastructure.collection('hosts',{host:'alpha',columns:['hardware.memory.usable_bytes'],freshness:'live'}) "
        'YIELD row RETURN sum(row.hardware.memory.usable_bytes) AS ram',scope='metrics')
    assert r['rows']==[{'ram':128*1024**3}] and r['column_semantics']['ram']['source_backed'], r
    assert r['column_semantics']['ram']['unit']=='byte' and r['column_semantics']['ram']['derived']
    reused = await service.query('CALL topology.result($ref) YIELD row RETURN row.ram AS total',
                                parameters={'ref':r['result_ref']},scope='metrics')
    assert reused['column_semantics']['total']['unit']=='byte'
    assert reused['column_semantics']['total']['source_backed']


@pytest.mark.parametrize('query,value',[
    ("RETURN infra.dbm(0.1) AS value",-10),
    ("RETURN infra.dbm(0) AS value",None),
    ("RETURN infra.milliwatts(-10) AS value",0.1),
    ("RETURN log10(0) AS value",None),
    ("WITH duration('PT5M') AS d RETURN d.totalSeconds AS value",300),
    ("RETURN duration.between(datetime({year:2026,month:3,day:29,hour:1,timezone:'Europe/Berlin'}),datetime({year:2026,month:3,day:29,hour:4,timezone:'Europe/Berlin'})).totalSeconds AS value",7200),
])
def test_optical_and_temporal_units_and_dst(environment,query,value):
    assert evaluate(environment,query)['rows']==[{'value':value}]


def test_percentile_fraction_is_validated_even_on_empty_population(environment):
    from nerdush.topology2.query_common import QueryError
    with pytest.raises(QueryError,match='percentile_fraction_requires'):
        evaluate(environment,'UNWIND [] AS x RETURN percentileCont(x,2) AS p')
