"""Exercise approved YAML choices through real saved results and delivery."""
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from nerdush.infrastructure_query.capabilities import compact_index
from nerdush.presentation.answer import render_answer
from nerdush.presentation.profiles import DisplayCatalog
from nerdush.telegram.paging import PendingReply
from nerdush.topology2.cypher_graph import GraphSchema
from nerdush.topology2.merge import reindex
from nerdush.topology2.records import Port
from nerdush.topology2.query_common import QueryError
from test_agent_service import profile_runtime
from test_final_selections import PlanModel, query_action

ROOT=Path(__file__).parents[1]


@pytest.fixture
def runtime(monkeypatch):
    return profile_runtime.__wrapped__(monkeypatch)


async def test_bad_fact_ref_preserves_the_last_valid_record_profile_after_failed_repairs(runtime):
    agent, _, _, graph = runtime
    reindex(graph.repository.snapshot, generation='g1')
    valid = {'profile': 'custom', 'reason': 'Exact resolver status and optional fields.',
             'columns': [{'key': key, 'label': key} for key in ['status', 'canonical_name', 'entity_kind']],
             'row_keys': ['status']}
    invalid = {**valid, 'columns': [{'key': 'row', 'label': 'Resolver record'}], 'row_keys': ['row']}
    def answer(profile):
        return {'name': 'answer', 'args': {
            'content': {'facts': [{'result_ref': 'topology2:' + 'a' * 26,
                                  'key': 'rows.0.row.generation', 'label': 'Generation'}]},
            'presentation': {'kind': 'table', 'result_refs': ['@result'],
                             'result_profiles': {'@result': profile}, 'delivery': 'all'}}}
    model = PlanModel(actions=[query_action(
        'CALL topology.resolveIdentity({name:"absent-for-record-regression"},{kind:"Host"}) '
        'YIELD row RETURN row'), answer(valid), answer(invalid), answer(invalid)])
    agent.models.instance = model
    agent._agents.clear()
    result = await agent.respond('telegram:1:2:record-repair', 'Show the absent Host resolver status',
                                 request_id='record-repair')
    assert 'not_found' in result and 'Generation: value unavailable.' in result
    assert result.tables and len(result.result_refs) == 1
    assert 'topology2:' + 'a' * 26 not in result.result_refs
    assert 'topology2:' + 'a' * 26 not in result
    assert result.presentation['result_profiles'][result.result_refs[0]]['columns'][0]['key'] == 'status'
    assert agent.request_timings.thread_summary('telegram:1:2:record-repair')[
        'last_answer_contract']['completion_status'] == 'partial'
    assert not graph.results


@pytest.mark.parametrize('selector,status', [
    ('entity:v1:not-a-valid-token', 'invalid'), ('eno1', 'ambiguous'),
])
async def test_negative_resolver_records_render_status_and_all_candidates(runtime, selector, status):
    agent, _, _, graph = runtime
    for host in graph.repository.snapshot.hosts.values():
        host.hardware.ports = {'eno1': Port(name='eno1')}
    reindex(graph.repository.snapshot, generation='g1')
    result = await agent.infrastructure_service.query(
        'CALL topology.resolveIdentity($selector,{kind:"Port"}) YIELD row RETURN row',
        parameters={'selector': selector}, scope='profiles')
    original = deepcopy(graph.result(result['result_ref'], scope='profiles'))
    draft = agent.standard.answer_model.model_validate({'presentation': {
        'kind': 'table', 'result_refs': [result['result_ref']], 'result_profiles': {result['result_ref']: {
            'profile': 'custom', 'reason': 'Complete negative resolver record.',
            'columns': [{'key': key, 'label': key, **({'format': 'records'} if key == 'candidates' else {})}
                        for key in ['status', 'error', 'candidates']],
            'row_keys': ['status']}}}})
    draft = await agent.infrastructure_service.finalize_answer(draft, scope='profiles')
    answer = render(agent, graph, draft)
    assert status in answer and answer.tables[0].rows == 1
    assert graph.result(result['result_ref'], scope='profiles') == original
    candidates = original['rows'][0]['row'].get('candidates', [])
    assert len(candidates) == (3 if status == 'ambiguous' else 0)
    assert all(candidate['reference'] not in answer for candidate in candidates)
    if candidates:
        pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=72)
        children = [table for unit in pending.units for table in unit.nested_tables
                    if 'canonical name' in table.headers]
        assert sum(len(table.rows) for table in children) == len(candidates)


def draft_for(agent, graph, rows, profile, bindings, *, requested=(), members=None, purpose="overview", **result):
    report=graph.retain_report({"rows": rows, "columns": list(rows[0]) if rows else list(bindings.values()),
                               "query_complete":True, **result},scope="profiles")
    ref=report["result_ref"]
    draft=agent.standard.answer_model.model_validate({"presentation":{
        "kind":"table", "purpose":purpose, "result_refs":[ref],
        "result_profiles":{ref:{"profile":profile,"bindings":bindings,
                                "requested_fields":list(requested), "members":members}}}})
    wire=agent.standard.encode_answer_transport(draft.model_dump())
    return agent.standard.decode_answer_transport(wire),ref


def render(agent, graph, draft, language="en"):
    return render_answer(draft,graph,scope="profiles",settings=agent.settings.e0.presentation,
                         declaration=agent.settings.e0_declaration,language=language)


def test_cpu_profile_rejects_a_monitoring_group_as_processor(runtime):
    agent, _, _, graph = runtime
    draft, _ = draft_for(agent, graph, [{'host': 'alpha', 'group': 'check_mk'}],
                         'server_summary', {'F0001': 'host', 'F0003': 'group'},
                         column_semantics={'group': {'kind': 'Host', 'field': 'groups'}})
    with pytest.raises(QueryError, match='profile_field_source_mismatch:F0003'):
        render(agent, graph, draft)


def test_component_count_cannot_be_relabelled_as_cpu_model_or_ram(runtime):
    agent, _, _, graph = runtime
    for field in ('F0003', 'F0006'):
        draft, _ = draft_for(agent, graph, [{'samples': 2}], 'server_summary', {field: 'samples'},
            column_semantics={'samples': {'unit': 'count', 'derived': True,
                                         'aggregation': {'function': 'count', 'kind': 'Cpu'}}})
        with pytest.raises(QueryError, match='profile_field_source_mismatch:' + field):
            render(agent, graph, draft)


def test_ram_quantity_requires_a_scalar_projection(runtime):
    agent, _, _, graph = runtime
    draft, _ = draft_for(agent, graph, [{'ram': [824633720832, 1099511627776]}],
                         'server_summary', {'F0006': 'ram'})
    with pytest.raises(QueryError, match='profile_requires_scalar_projection:F0006'):
        render(agent, graph, draft)


def test_ram_profile_converts_bytes_to_whole_gib_without_model_metadata(runtime):
    agent, _, _, graph = runtime
    rows = [{'host': 'alpha', 'ram_bytes': 824633720832},
            {'host': 'beta', 'ram_bytes': 1099511627776}]
    original = deepcopy(rows)
    draft, ref = draft_for(agent, graph, rows, 'server_summary',
                           {'F0001': 'host', 'F0006': 'ram_bytes'})
    answer = render(agent, graph, draft)
    assert '768 GiB' in answer and '1024 GiB' in answer
    assert '824633720832' not in answer and '1099511627776' not in answer
    assert graph.result(ref, scope='profiles')['rows'] == original


def test_gpu_overview_orders_model_before_count_and_keeps_additions_requested(runtime):
    agent, _, _, graph = runtime
    rows = [{'host': 'alpha', 'model': 'RTX A', 'count': 2, 'vram': 8 * 1024**3, 'driver': 'test-driver', 'cuda': 'test-cuda'},
            {'host': 'beta', 'model': 'RTX B', 'count': 4, 'vram': 16 * 1024**3, 'driver': 'test-driver', 'cuda': 'test-cuda'}]
    bindings = {'F0078': 'host', 'F0080': 'model', 'F0079': 'count',
                'F0693': 'vram', 'F0694': 'driver', 'F0695': 'cuda'}
    draft, _ = draft_for(agent, graph, rows, 'gpu_inventory', bindings)
    answer = render(agent, graph, draft)
    assert any(table.headers == ('Host', 'Model', 'Count') for table in answer.tables)
    assert 'test-driver' not in answer and 'test-cuda' not in answer and 'GiB' not in answer
    requested, _ = draft_for(agent, graph, rows, 'gpu_inventory', bindings, requested=['F0693'])
    assert 'GiB' in render(agent, graph, requested)


async def test_profile_discovery_includes_its_existing_query_guide(runtime):
    agent, _, _, _ = runtime
    result = await agent.infrastructure_service.query(
        "CALL infrastructure.schema('presentation.gpu_inventory') YIELD row RETURN row.catalog AS catalog",
        scope='profiles')
    text = str(result)
    assert 'gpu_query_patterns' in text and "component_class='compute_gpu'" in text


def test_catalog_covers_all_reviewed_cells_with_distinct_authorship():
    catalog=DisplayCatalog.load(ROOT/'YAML/presentation/profiles.yml')
    fields={key:spec for profile in catalog.profiles.values() for key,spec in profile.fields.items()}
    assert {f"F{i:04}" for i in range(1,677)} <= set(fields)
    assert len(fields)==catalog.source['field_count']
    assert catalog.source['reviewed_field_count']==676
    assert sum(f.assessment=="user" for f in fields.values())==248
    assert sum(f.assessment=="approved_prediction" for f in fields.values())==428
    assert fields['F0012'].placement=='on_request'
    assert fields['F0194'].placement=='table'
    assert all(spec.labels['ru'] and spec.labels['en'] for spec in fields.values())


@pytest.mark.parametrize('profile,bindings,requested,rows', [
    ('server_summary',{'F0001':'machine','F0002':'os','F0003':'cpu'},['os'],[{'machine':'alpha','os':'Debian','cpu':'Xeon'}]),
    ('server_summary',{'F0005':'physical_cores','F0007':'usable_bytes'},['physical_cores','usable_bytes'],[{'physical_cores':32,'usable_bytes':1024**3}]),
    ('adapter_comparison',{'interface':'nic','speed':'rate'},[],[{'nic':'eno1','rate':10000}]),
    ('address_dns',{'interface':'nic','ipv4':'address','dns_names':'names'},[],[{'nic':'eno1','address':[{'ip':'192.0.2.1','prefix':24}],'names':['alpha.example']}]),
    ('ptr',{'ip':'ip','ptr':'names'},[],[{'ip':'192.0.2.1','names':['alpha.example']}]),
])
def test_saved_failure_shapes_use_only_declared_aliases_or_exact_own_bindings(runtime,profile,bindings,requested,rows):
    agent,_,_,graph=runtime
    draft,ref=draft_for(agent,graph,rows,profile,bindings,requested=requested)
    before=deepcopy(graph.result(ref,scope='profiles'))
    answer=render(agent,graph,draft)
    assert answer.tables and graph.result(ref,scope='profiles')==before
    if profile=='address_dns':
        assert '192.0.2.1/24' in answer


def test_unrecognized_profile_keys_report_the_actual_contract_without_guessing(runtime):
    agent,_,_,graph=runtime
    draft,_=draft_for(agent,graph,[{'nic':'eno1'}],'server_adapters',{'a_similar_caption':'nic'})
    with pytest.raises(QueryError) as error:
        render(agent,graph,draft)
    message=str(error.value)
    assert 'a_similar_caption' in message and 'available_fields' in message and 'F0010' in message and 'available_columns' in message


def test_unknown_custom_column_diagnostic_names_available_columns(runtime):
    agent,_,_,graph=runtime
    ref=graph.retain_report({'rows':[{'disk':'sda','capacity':123}], 'columns':['disk','capacity']},scope='profiles')['result_ref']
    draft=agent.standard.answer_model.model_validate({'presentation':{'result_refs':[ref], 'result_profiles':{ref:{
        'profile':'custom','reason':'Explicit different shape','columns':[{'key':'missing_usage','label':'Use'}]}}}})
    with pytest.raises(QueryError) as error:
        render(agent,graph,draft)
    assert 'missing_usage' in str(error.value) and 'capacity' in str(error.value) and 'available_columns' in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize('columns,expected_headers', [
    ([{'key':'status','label':'Status'},{'key':'entity_kind','label':'Kind'}], ('Status','Kind')),
])
async def test_record_profile_validation_and_delivery_select_the_same_rows(runtime, columns, expected_headers):
    agent,_,_,graph=runtime
    row={'status':'verified','entity_kind':'Subnet','canonical_name':'NET8'}
    ref=graph.retain_report({'rows':[{'row':row}], 'columns':['row'],
        'column_semantics':{'row':{'record_fields':{key:{'field':key} for key in row}}}},
        scope='profiles')['result_ref']
    before=deepcopy(graph.result(ref,scope='profiles'))
    draft=agent.standard.answer_model.model_validate({'presentation':{'kind':'table','result_refs':[ref],
        'result_profiles':{ref:{'profile':'custom','reason':'Exact resolver output','columns':columns}}}})
    finalized=await agent.infrastructure_service.finalize_answer(draft,scope='profiles')
    answer=render(agent,graph,finalized)
    assert answer.tables[0].headers==expected_headers
    assert 'verified' in answer
    assert graph.result(ref,scope='profiles')==before


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['verified','ambiguous','not_found','invalid'])
async def test_sparse_resolver_record_keeps_declared_optional_fields_in_the_inner_view(runtime,status):
    agent,_,_,graph=runtime
    row={'status':status,'generation':'test-generation','candidates':[]}
    fields={key:{'field':key} for key in [*row,'entity_kind','canonical_name','record_key']}
    ref=graph.retain_report({'rows':[{'row':row}],'columns':['row'],
        'column_semantics':{'row':{'record_fields':fields}}},scope='profiles')['result_ref']
    before=deepcopy(graph.result(ref,scope='profiles'))
    draft=agent.standard.answer_model.model_validate({'presentation':{'kind':'table','result_refs':[ref],
        'result_profiles':{ref:{'profile':'custom','reason':'Resolver outcomes have optional candidate fields',
        'columns':[{'key':key,'label':key} for key in ['status','entity_kind','canonical_name','record_key']]}}}})
    finalized=await agent.infrastructure_service.finalize_answer(draft,scope='profiles')
    answer=render(agent,graph,finalized)
    assert answer.tables[0].headers==('status','entity_kind','canonical_name','record_key')
    assert answer.tables[0].rows==1 and status in answer and answer.count('—')>=3
    assert graph.result(ref,scope='profiles')==before


@pytest.mark.asyncio
@pytest.mark.parametrize('alias', ['name','platform'])
async def test_record_alias_can_match_an_inner_field_without_mixing_views(runtime,alias):
    agent,_,_,graph=runtime
    row={'label':'Host','key':'alpha','properties':{'name':'alpha','platform':'Debian'}}
    ref=graph.retain_report({'rows':[{alias:row}],'columns':[alias],
        'column_semantics':{alias:{'record_fields':{
            'name':{'field':'name'},'platform':{'field':'platform'}}}}},scope='profiles')['result_ref']
    before=deepcopy(graph.result(ref,scope='profiles'))
    draft=agent.standard.answer_model.model_validate({'presentation':{'result_refs':[ref],
        'result_profiles':{ref:{'profile':'custom','reason':'Select inner scalar fields',
        'columns':[{'key':'name','label':'Name'},{'key':'platform','label':'Platform'}]}}}})
    finalized=await agent.infrastructure_service.finalize_answer(draft,scope='profiles')
    answer=render(agent,graph,finalized)
    assert answer.tables[0].headers==('Name','Platform')
    assert answer.tables[0].rows==1 and 'alpha' in answer and 'Debian' in answer
    assert graph.result(ref,scope='profiles')==before


@pytest.mark.asyncio
async def test_shared_record_alias_keeps_optional_inner_fields_and_their_diagnostics(runtime):
    agent,_,_,graph=runtime
    ref=graph.retain_report({'rows':[{'status':{'status':'not_found'}}],'columns':['status'],
        'column_semantics':{'status':{'record_fields':{
            'status':{'field':'status'},'canonical_name':{'field':'canonical_name'}}}}},
        scope='profiles')['result_ref']
    draft=agent.standard.answer_model.model_validate({'presentation':{'result_refs':[ref],
        'result_profiles':{ref:{'profile':'custom','reason':'Optional inner fields share an alias',
        'columns':[{'key':'status','label':'Status'},{'key':'canonical_name','label':'Name'}]}}}})
    finalized=await agent.infrastructure_service.finalize_answer(draft,scope='profiles')
    answer=render(agent,graph,finalized)
    assert answer.tables[0].headers==('Status','Name')
    assert 'not_found' in answer and '—' in answer
    draft.presentation.result_profiles[ref].columns.append(
        type(draft.presentation.result_profiles[ref].columns[0])(key='invented',label='Wrong'))
    with pytest.raises(QueryError,match='unknown_custom_profile_column') as error:
        await agent.infrastructure_service.finalize_answer(draft,scope='profiles')
    import json
    assert json.loads(str(error.value).split(':',1)[1])=={
        'unknown':['invented'],'available_columns':['canonical_name','status']}


@pytest.mark.asyncio
async def test_invalid_inner_column_reports_inner_contract_even_when_one_field_is_missing(runtime):
    agent,_,_,graph=runtime
    ref=graph.retain_report({'rows':[{'row':{'status':'not_found'}}],'columns':['row'],
        'column_semantics':{'row':{'record_fields':{'status':{'field':'status'},'canonical_name':{'field':'canonical_name'}}}}},
        scope='profiles')['result_ref']
    draft=agent.standard.answer_model.model_validate({'presentation':{'result_refs':[ref],
        'result_profiles':{ref:{'profile':'custom','reason':'Show structural repair information','columns':[
            {'key':'status','label':'Status'},{'key':'invented','label':'Wrong'}]}}}})
    with pytest.raises(QueryError,match='unknown_custom_profile_column') as error:
        await agent.infrastructure_service.finalize_answer(draft,scope='profiles')
    import json
    diagnostic=json.loads(str(error.value).split(':',1)[1])
    assert diagnostic=={'unknown':['invented'],'available_columns':['canonical_name','status']}


@pytest.mark.asyncio
async def test_preformatted_saved_speed_is_repaired_as_text_without_reinterpreting_units(runtime):
    agent,_,_,graph=runtime
    rows=[{'nic':'eno1','capacity':'10G'},{'nic':'eno2','capacity':None}]
    draft,ref=draft_for(agent,graph,rows,'adapter_comparison',{'interface':'nic','speed':'capacity'},
        column_semantics={'capacity':{'source_backed':True,'derived':True}})
    before=deepcopy(graph.result(ref,scope='profiles'))
    with pytest.raises(QueryError,match='profile_quantity_requires_numeric_projection') as error:
        await agent.infrastructure_service.finalize_answer(draft,scope='profiles')
    assert 'capacity' in str(error.value) and 'actual_type' in str(error.value)
    repaired=agent.standard.answer_model.model_validate({'presentation':{'kind':'table','result_refs':[ref],
        'result_profiles':{ref:{'profile':'custom','reason':'Retained quantity is already display text',
        'columns':[{'key':'nic','label':'Interface'},{'key':'capacity','label':'Speed'}]}}}})
    repaired=await agent.infrastructure_service.finalize_answer(repaired,scope='profiles')
    answer=render(agent,graph,repaired)
    assert '10G' in answer and '—' in answer and 'could not' not in answer
    assert 'unit' not in answer and graph.result(ref,scope='profiles')==before


@pytest.mark.asyncio
async def test_record_wrapper_requires_scalar_projection_before_delivery(runtime):
    agent,_,_,graph=runtime
    ref=graph.retain_report({'rows':[{'row':{'status':'verified'}}], 'columns':['row'],
        'column_semantics':{'row':{'record_fields':{'status':{'field':'status'}}}}},
        scope='profiles')['result_ref']
    draft=agent.standard.answer_model.model_validate({'presentation':{'result_refs':[ref],
        'result_profiles':{ref:{'profile':'custom','reason':'Complete record','columns':[
            {'key':'row','label':'Resolution'}]}}}})
    with pytest.raises(QueryError,match='profile_requires_scalar_projection:row'):
        render(agent,graph,draft)
    with pytest.raises(QueryError,match='profile_requires_scalar_projection:row'):
        await agent.infrastructure_service.finalize_answer(draft,scope='profiles')


@pytest.mark.asyncio
@pytest.mark.parametrize('extra', [
    {'columns': [{'key': 'row', 'label': 'Resolution'}, {'key': 'status', 'label': 'Status'}]},
    {'columns': [{'key': 'status', 'label': 'Status'}], 'row_keys': ['row']},
    {'columns': [{'key': 'row', 'label': 'Resolution'}], 'requested_fields': ['status']},
])
async def test_mixed_wrapper_and_record_profile_is_rejected_before_delivery(runtime, extra):
    agent,_,_,graph=runtime
    ref=graph.retain_report({'rows':[{'row':{'status':'verified'}}], 'columns':['row'],
        'column_semantics':{'row':{'record_fields':{'status':{'field':'status'}}}}},
        scope='profiles')['result_ref']
    draft=agent.standard.answer_model.model_validate({'presentation':{'result_refs':[ref],
        'result_profiles':{ref:{'profile':'custom','reason':'Invalid mixed views',**extra}}}})
    with pytest.raises(QueryError,match='profile_mixed_record_views') as error:
        await agent.infrastructure_service.finalize_answer(draft,scope='profiles')
    import json
    diagnostic=json.loads(str(error.value).split(':',1)[1])
    assert diagnostic['wrapper_columns']==['row'] and diagnostic['record_path']=='row'
    assert diagnostic['record_columns']==['status']


@pytest.mark.asyncio
async def test_profile_discovery_uses_real_query_boundary_without_source_io(runtime):
    agent,_,_,graph=runtime
    service=agent.infrastructure_service
    result=await service.query("CALL infrastructure.schema('presentation.server_adapters') YIELD row RETURN row.catalog",scope="profiles")
    assert result['query_complete'] is True
    profile=result['catalog']
    assert profile['profile']=='server_adapters'
    assert profile['fields']['F0012']['placement']=='on_request'
    assert result.get('source_attempts',[])==[]
    index=compact_index(service,GraphSchema(graph.schema))
    assert 'presentation_profiles' in index and 'switch_active_ports' in index
    missing=await service.query("CALL infrastructure.schema('presentation.not_configured') YIELD row RETURN row.catalog",scope="profiles")
    assert missing['execution_status']=='failed'


def test_server_and_switch_mtu_have_different_display_without_changing_data(runtime):
    agent,_,_,graph=runtime
    rows=[{'arbitrary_nic':'eno1','capacity':10000,'frame':9000,'driver':'ixgbe','address':'02:00:00:00:00:01'}]
    metadata={'capacity':{'field':'speed_mbps','unit':'mbit_per_second'},'frame':{'field':'mtu','unit':'byte'}}
    draft,ref=draft_for(agent,graph,rows,'server_adapters',{'F0010':'arbitrary_nic','F0011':'capacity',
        'F0012':'frame','F0013':'driver','F0014':'address'},column_semantics=metadata)
    original=deepcopy(graph.result(ref,scope='profiles'))
    answer=render(agent,graph,draft)
    assert answer.tables[0].headers==('Interface','Speed')
    assert '10G' in answer and '9000' not in answer and not answer.tables[0].detail_headers
    assert 'ixgbe' not in answer and '02:00:00' not in answer
    selection=draft.presentation.result_profiles[ref]
    selection.requested_fields=['F0012','F0014']
    answer=render(agent,graph,draft)
    assert answer.tables[0].headers==('Interface','Speed','MAC','MTU')
    assert '9000' in answer and 'GiB' not in answer
    assert graph.result(ref,scope='profiles')==original
    draft,_=draft_for(agent,graph,rows,'switch_active_ports',{'F0191':'arbitrary_nic','F0193':'capacity','F0194':'frame'},column_semantics=metadata)
    answer=render(agent,graph,draft)
    assert answer.tables[0].headers==('Port','Speed','MTU') and '9000' in answer


def test_profile_owner_binding_does_not_depend_on_host_alias_or_caption(runtime):
    agent,_,_,graph=runtime
    rows=[{'machine':'alpha','processor':'CPU','logical':32,'installed':1024**3},
          {'machine':'beta','processor':'CPU','logical':64,'installed':2*1024**3}]
    draft,ref=draft_for(agent,graph,rows,'server_summary',{'F0001':'machine','F0003':'processor',
        'F0004':'logical','F0006':'installed'},column_semantics={'installed':{'unit':'byte'}})
    answer=render(agent,graph,draft)
    assert answer.tables[0].owner_column==0
    assert answer.tables[0].rows==2 and answer.tables[0].headers==('Host','vCPU','RAM','CPU')
    pending=PendingReply.parse(answer,chunk_size=3900,page_rows=10,width_chars=64,
                              formats=agent.settings.e0.presentation.message_formats)
    text='\n'.join(page.text for page in pending.pages(10))
    assert 'alpha' in text and 'beta' in text
    assert graph.result(ref,scope='profiles')['rows']==rows


def test_lacp_diagnostic_fields_are_not_automatic_extra_data(runtime):
    agent,_,_,graph=runtime
    rows=[{'lag':'ae0','member':'xe-0/0/0','collecting':True,'distributing':True,'timeout':'Fast'}]
    draft,ref=draft_for(agent,graph,rows,'lacp_members',{'F0587':'lag','F0588':'member',
        'F0592':'collecting','F0593':'distributing','F0598':'timeout'})
    answer=render(agent,graph,draft)
    assert answer.tables[0].headers==('Aggregate','Member port')
    assert answer.tables[0].detail_headers==() and 'True' not in answer and 'Fast' not in answer
    draft.presentation.purpose='diagnosis'
    answer=render(agent,graph,draft)
    assert 'Collecting' in answer.tables[0].headers and 'Distributing' in answer.tables[0].headers
    assert 'Fast' not in answer
    draft.presentation.result_profiles[ref].requested_fields=['F0598']
    assert 'Timeout' in render(agent,graph,draft).tables[0].headers


def test_details_are_only_declared_details_not_all_unselected_evidence(runtime):
    agent,_,_,graph=runtime
    rows=[{'name':'host','os':'Debian','board':'MD61','serial':'S123','uuid':'raw-uuid'}]
    draft,ref=draft_for(agent,graph,rows,'system_firmware',{'F0053':'name','F0054':'os',
        'F0065':'board','F0066':'serial'},requested=[])
    answer=render(agent,graph,draft)
    assert answer.tables[0].detail_headers==('Board','Serial')
    assert answer.tables[0].detail_rows==((('MD61','S123'),),)
    assert 'uuid' not in str(answer) and 'raw-uuid' not in str(answer)
    assert graph.result(ref,scope='profiles')['rows'][0]['uuid']=='raw-uuid'


@pytest.mark.parametrize('value',[{'interface':'xe-0/0/0'},[{'interface':'xe-0/0/0'}],'{"interface":"xe-0/0/0"}'])
def test_raw_records_are_a_structural_error_not_a_human_profile_cell(runtime,value):
    agent,_,_,graph=runtime
    draft,_=draft_for(agent,graph,[{'name':value,'speed':10000}],'server_adapters',
                      {'F0010':'name','F0011':'speed'})
    with pytest.raises(QueryError,match='profile_requires_scalar_projection'):
        render(agent,graph,draft)


def test_cidr_format_accepts_structured_addresses_without_losing_rows(runtime):
    agent,_,_,graph=runtime
    rows=[{'nic':'em1','addresses':[{'ip':'192.168.8.181','prefix':22},{'ip':'2001:db8::1','prefix':64}]}]
    draft,ref=draft_for(agent,graph,rows,'server_ipv4',{'F0555':'nic','F0556':'addresses'})
    answer=render(agent,graph,draft)
    assert '192.168.8.181/22' in answer and '2001:db8' not in answer and 'prefix' not in answer
    assert answer.tables[0].rows==1 and graph.result(ref,scope='profiles')['rows']==rows


@pytest.mark.parametrize(('profile','binding','requested','error'),[
    ('nonexistent',{'F0010':'nic'},[],'unknown_presentation_profile'),
    ('server_adapters',{'F0010':'missing'},[],'unknown_profile_column'),
    ('server_adapters',{'F0010':'nic'},['F0012'],'unknown_or_unbound_profile_field'),
    ('server_adapters',{'F0001':'nic'},[],'unknown_or_unbound_profile_field'),
    ('server_adapters',{'F0010':'nic','F0011':'nic'},[],'distinct_column_bindings'),
])
def test_invalid_bindings_never_fall_back_to_arbitrary_columns(runtime,profile,binding,requested,error):
    agent,_,_,graph=runtime
    draft,_=draft_for(agent,graph,[{'nic':'eth0'}],profile,binding,requested=requested)
    with pytest.raises(QueryError,match=error):
        render(agent,graph,draft)


def test_explicit_custom_layout_remains_available_without_a_profile(runtime):
    agent,_,_,graph=runtime
    draft,ref=draft_for(agent,graph,[{'nic':'eth0','driver':'ixgbe'}],'server_adapters',
                        {'F0010':'nic','F0013':'driver'})
    draft.presentation.result_profiles={}
    draft.presentation.result_columns={ref:[agent.standard.models['Column'](key='driver',label='Driver')]}
    assert render(agent,graph,draft).tables[0].headers==('Driver',)


@pytest.mark.parametrize('legacy', ['shared', 'per_result', 'both'])
async def test_layout_conflict_reports_exact_paths_without_changing_the_selection(runtime, legacy):
    agent, _, _, graph = runtime
    rows = [{'nic': name, 'addresses': [], 'speed': 0, 'driver': 'ixgbe'}
            for name in ['eth1', 'eth2', 'eth3']]
    draft, ref = draft_for(agent, graph, rows, 'server_adapters',
        {'F0010': 'nic', 'F0705': 'addresses', 'F0011': 'speed', 'F0013': 'driver'},
        requested=['F0013'])
    columns = [agent.standard.models['Column'](key='nic', label='Interface')]
    expected = []
    if legacy in {'shared', 'both'}:
        draft.presentation.columns = columns
        expected.append(['presentation', 'columns'])
    if legacy in {'per_result', 'both'}:
        draft.presentation.result_columns = {ref: columns}
        expected.append(['presentation', 'result_columns', ref])
    before = draft.model_dump()
    with pytest.raises(QueryError, match='choose_profile_or_explicit_columns:') as caught:
        await agent.infrastructure_service.finalize_answer(draft, scope='profiles')
    feedback = json.loads(str(caught.value).split(':', 1)[1])
    assert feedback == {'result_ref': ref, 'profile': 'server_adapters',
        'profile_path': ['presentation', 'result_profiles', ref],
        'conflicting_paths': expected}
    assert draft.model_dump() == before
    assert graph.result(ref, scope='profiles')['rows'] == rows

    # Apply only the reported structural repair. Evidence, bindings and fields
    # stay the model's explicit selection; no replacement query is necessary.
    for path in feedback['conflicting_paths']:
        if path[-1] == 'columns':
            draft.presentation.columns = []
        else:
            draft.presentation.result_columns.pop(path[-1])
    repaired = await agent.infrastructure_service.finalize_answer(draft, scope='profiles')
    answer = render(agent, graph, repaired)
    assert answer.result_refs == (ref,) and answer.tables[0].rows == 3
    assert answer.tables[0].headers == ('Interface', 'IPv4', 'Speed', 'Driver')
    assert graph.result(ref, scope='profiles')['rows'] == rows


async def test_e0_repairs_conflicting_layout_without_requerying_saved_adapter_rows(runtime):
    agent, _, _, graph = runtime
    host = next(iter(graph.repository.snapshot.hosts.values()))
    host.hardware.ports = {name: Port(name=name) for name in ['eth1', 'eth2', 'eth3']}
    reindex(graph.repository.snapshot, generation='g1')
    profile = {'profile': 'server_adapters', 'bindings': {'F0010': 'interface', 'F0705': 'addresses'},
               'owner': 'host'}
    final = {'content': {'facts': [{'result_ref': '@result', 'key': 'facts.selected_rows',
                                  'label': 'Interfaces'}]},
             'presentation': {'kind': 'table', 'result_refs': ['@result'],
                              'result_profiles': {'@result': profile}, 'delivery': 'all'}}
    invalid = deepcopy(final)
    invalid['presentation']['columns'] = [{'key': 'interface', 'label': 'Interface'}]
    model = PlanModel(actions=[query_action(
        'MATCH (h:Host)-[:HAS_PORT]->(p:Port) RETURN h.name AS host,p.name AS interface,[] AS addresses '
        'ORDER BY interface'), {'name': 'answer', 'args': invalid}, {'name': 'answer', 'args': final}])
    agent.models.instance = model
    agent._agents.clear()
    agent.infrastructure_service.query = AsyncMock(wraps=agent.infrastructure_service.query)
    answer = await agent.respond('telegram:1:2:layout-repair', 'Show the selected interfaces without addresses',
                                 request_id='layout-repair')
    assert len(answer.result_refs) == 1 and sum(table.rows for table in answer.tables) == 3
    assert '**Interfaces**: 3' in answer
    assert len(model._seen) == 3 and agent.infrastructure_service.query.await_count == 1
    repair = next(m.content for m in model._seen[-1]
                  if m.additional_kwargs.get('nerdush_context') == 'answer_repair')
    error = json.loads(repair.splitlines()[0].split('choose_profile_or_explicit_columns:', 1)[1])
    assert error['result_ref'] == answer.result_refs[0]
    assert error['conflicting_paths'] == [['presentation', 'columns']]
    assert error['profile'] == 'server_adapters'
    assert answer.presentation['result_profiles'][answer.result_refs[0]]['bindings'] == profile['bindings']
    assert agent.request_timings.thread_summary('telegram:1:2:layout-repair')[
        'last_answer_contract']['completion_status'] == 'repaired'


@pytest.mark.asyncio
async def test_grouped_disk_summary_uses_explicit_member_layout_and_preserves_members(runtime):
    agent,_,_,graph=runtime
    rows=[{'model':'disk','bus':'sas','size':2**40,'device':'sda','serial':'1'},
          {'model':'disk','bus':'sas','size':2**40,'device':'sdb','serial':'2'}]
    draft,ref=draft_for(agent,graph,rows,'disk_summary',{'F0088':'bus','F0089':'model','F0090':'size','F0091':'count'},
        members={'profile':'disks','bindings':{'F0094':'device','F0095':'model','F0096':'size','F0098':'serial'},
                 'requested_fields':['F0094']})
    draft.presentation.result_groupings={ref:agent.standard.models['ResultGrouping'].model_validate({
        'keys':[{'key':'model','label':'Model'},{'key':'bus','label':'Bus'},{'key':'size','label':'Size'}],
        'aggregates':[{'key':'count','label':'Count','operation':'count_rows'}]})}
    draft=await agent.infrastructure_service.finalize_answer(draft,scope='profiles')
    answer=render(agent,graph,draft)
    assert len(draft.presentation.result_refs)==1
    assert answer.tables[0].rows==1
    assert set(answer.tables[0].detail_headers)=={'Model','Size','Device','Serial'}
    assert len(answer.tables[0].detail_rows[0])==2
    assert 'Serial' in answer.tables[0].detail_headers
    assert graph.result(ref,scope='profiles')['rows']==rows


def test_profile_styles_are_configuration_and_can_change_without_python(runtime):
    agent,_,_,graph=runtime
    settings=agent.settings.e0.presentation
    catalog=settings.profile_catalog.model_dump()
    field=catalog['profiles']['server_adapters']['fields']['F0012']
    field['placement']='table'
    field['labels']['en']='Frame'
    settings.profile_catalog=DisplayCatalog.model_validate(catalog)
    draft,_=draft_for(agent,graph,[{'nic':'eth0','frame':'9000'}],'server_adapters',
                     {'F0010':'nic','F0012':'frame'})
    answer=render(agent,graph,draft)
    assert answer.tables[0].headers==('Interface','Frame') and '9000' in answer


def test_timestamp_format_and_timezone_are_owned_by_yaml(runtime):
    agent,_,_,graph=runtime
    draft,_=draft_for(agent,graph,[{'check':'NTP','state':'CRIT','output':'Unsynced','since':0}],
        'service_problems',{'F0580':'check','F0581':'state','F0582':'output','F0583':'since'},requested=['F0583'])
    agent.settings.e0.presentation.value_formats['timestamp']={'timezone':'UTC','pattern':'%d/%m/%Y'}
    answer=render(agent,graph,draft)
    assert '01/01/1970' in answer and '1970-01-01' not in answer


@pytest.mark.parametrize('requested', [[], ['F0392']])
def test_monitoring_finding_stays_primary_and_check_respects_explicit_request(runtime, requested):
    agent, _, _, graph = runtime
    rows = [{'host': 'alpha', 'service': 'Filesystem /', 'state': 'CRIT',
             'output': 'Used: 94%. ' + 'Long diagnostic text. ' * 12}]
    draft, _ = draft_for(agent, graph, rows, 'q041_g03',
                         {'F0391': 'host', 'F0392': 'service', 'F0393': 'state', 'F0394': 'output'},
                         requested=requested)
    answer = render(agent, graph, draft)
    assert ('Check' in answer.tables[0].headers) == bool(requested)
    assert answer.tables[0].preserve_columns and answer.tables[0].owner_heading
    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=40)
    assert all(not unit.compact for unit in pending.units if unit.row is not None)
    assert 'Used: 94%' in pending.pages(None)[0].text


def test_profile_configuration_rejects_duplicate_field_ids():
    catalog=yaml.safe_load((ROOT/'YAML/presentation/profiles.yml').read_text())
    catalog['profiles']['switch_identity']['fields']['F0010']=catalog['profiles']['server_adapters']['fields']['F0010']
    with pytest.raises(ValueError,match='duplicate_or_unlabeled_display_field'):
        DisplayCatalog.model_validate(catalog)


def test_component_profile_explicit_owner_works_when_original_table_had_no_host(runtime):
    agent,_,_,graph=runtime
    rows=[{'machine':'alpha','nic':'eno1','speed':1000},{'machine':'alpha','nic':'eno2','speed':1000},
          {'machine':'beta','nic':'eno1','speed':10000},{'machine':'beta','nic':'eno2','speed':10000}]
    draft,ref=draft_for(agent,graph,rows,'adapter_comparison',{'F0119':'nic','F0120':'speed'})
    draft.presentation.result_profiles[ref].owner='machine'
    answer=render(agent,graph,draft)
    assert answer.tables[0].headers==('Host','Interface','Speed')
    assert answer.tables[0].owner_column==0 and answer.tables[0].rows==4
    assert not answer.tables[0].detail_headers
    pending=PendingReply.parse(answer,chunk_size=3900,page_rows=10,width_chars=64,
                              formats=agent.settings.e0.presentation.message_formats)
    pending.view_mode='table'
    blocks=[block for page in pending.pages(None) for block in (page.rich_message or {}).get('blocks',[])]
    assert [b['text'] for b in blocks if b['type']=='heading']==['alpha','beta']
    assert all([c['text'] for c in b['cells'][0]]==['Interface','Speed'] for b in blocks if b['type']=='table')


def test_multiline_lag_members_remain_two_native_table_rows(runtime):
    agent,_,_,graph=runtime
    rows=[{'owner':'switch','lag':'ae0','members':['xe-0/0/0','xe-0/0/1']},
          {'owner':'switch','lag':'ae2','members':['xe-0/0/21','xe-0/0/23']}]
    draft,ref=draft_for(agent,graph,rows,'lacp_summary',{'F0196':'lag','F0197':'members'})
    draft.presentation.result_profiles[ref].owner='owner'
    pending=PendingReply.parse(render(agent,graph,draft),chunk_size=3900,page_rows=10,width_chars=64,
                              formats=agent.settings.e0.presentation.message_formats)
    pending.view_mode='table'
    blocks=[block for page in pending.pages(None) for block in (page.rich_message or {}).get('blocks',[])]
    assert [b['text'] for b in blocks if b['type']=='heading']==['switch']
    tables=[b for b in blocks if b['type']=='table']
    assert len(tables)==1 and len(tables[0]['cells'])==3
    assert tables[0]['cells'][1][1]['text']=='xe-0/0/0\nxe-0/0/1'
    assert not any(b['type']=='blockquote' for b in blocks)


def test_existing_operator_config_gets_yaml_default_profiles_and_can_disable_them(tmp_path,monkeypatch):
    from nerdush.config import load_settings
    monkeypatch.setenv('NERDUSH_TELEGRAM_BOT_TOKEN','123456:test-token')
    (tmp_path/'YAML').symlink_to(ROOT/'YAML',target_is_directory=True)
    config=yaml.safe_load((ROOT/'config.yml').read_text())
    config['agent']['e0']['presentation'].pop('profiles_file')
    path=tmp_path/'config.yml'
    path.write_text(yaml.safe_dump(config,allow_unicode=True))
    assert {'server_adapters', 'disks', 'monitoring_events'} <= set(
        load_settings(path).agent.e0.presentation.profile_catalog.profiles)
    config['agent']['e0']['presentation']['profiles_file']=None
    path.write_text(yaml.safe_dump(config,allow_unicode=True))
    assert load_settings(path).agent.e0.presentation.profile_catalog is None


@pytest.mark.asyncio
async def test_real_e0_transport_keeps_selected_yaml_profile_through_finalization(runtime):
    from test_agent_service import ScriptedModel, Models

    class ProfileModel(ScriptedModel):
        def _final_message(self,value):
            value=deepcopy(value)
            refs=value.get('presentation',{}).get('result_refs',[])
            if refs:
                value['presentation']['result_profiles']={refs[0]:{
                    'profile':'physical_servers','owner':'machine',
                    'bindings':{'F0015':'machine','F0020':'ram'}}}
            return super()._final_message(value)

    agent,_,_,_=runtime
    model=ProfileModel(query=True,query_plan={'query':
        'MATCH (h:Host) RETURN h.name AS machine,h.hardware.memory.installed_bytes AS ram ORDER BY machine'})
    agent.models=Models(model)
    answer=await agent.respond('telegram:1:2:profiles','Show host RAM',request_id='profiles-e0')
    assert answer.tables[0].headers==('Server','RAM')
    assert answer.tables[0].rows==3
    assert len(model._seen)==2

