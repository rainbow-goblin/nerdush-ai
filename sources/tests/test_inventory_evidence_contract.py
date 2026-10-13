"""Shared evidence and delivery contracts behind the inventory42 failures."""

from types import SimpleNamespace

import pytest

from nerdush.agent.answer_contract import unsupported_numeric_claims
from nerdush.config import PresentationSettings
from nerdush.infrastructure_query.requirements import infer_requirements, requirement_errors
from nerdush.message_formats import default_message_formats
from nerdush.presentation.answer import render_answer
from nerdush.telegram.paging import PendingReply, render_table
from nerdush.topology2.build import _build, build
from nerdush.topology2.inventory import gpus
from nerdush.topology2.merge import reindex
from nerdush.topology2.records import Cpu, Server
from nerdush.topology2.sources import RawData

from test_cypher import evaluate, service as service
from test_infrastructure_engine import settings as settings
from test_topology2_query import environment as environment


def draft_text(text):
    return SimpleNamespace(content=SimpleNamespace(paragraphs=[text]))


@pytest.mark.parametrize('bad',['49 ports on 8 hosts.','The usable RAM is 155.89 GiB.','There are 48 CPU threads.','Threads: 48.','The offset is -999.'])
def test_numeric_claims_cannot_use_invented_counts_or_rounded_values(bad):
    selections={'r':{'rows':[{'host':'host-49','usable_bytes':167326515200,'cores':12,'threads':24}],
                     'facts':{'selected_rows':201,'distinct':{'host':42}}}}
    assert unsupported_numeric_claims(draft_text(bad),selections)


def test_numeric_claims_allow_renderer_conversion_and_literal_identifiers():
    result={'rows':[{'usable_bytes':167326515200,'ip':'192.168.55.181','os':'Debian 12'}],
            'facts':{'selected_rows':1}}
    assert unsupported_numeric_claims(draft_text('155.83 GiB; Debian 12; 192.168.55.181.'),{'r':result})==[]
    settings=PresentationSettings(quantity_decimal_places=3,quantity_max_decimal_places=3)
    assert unsupported_numeric_claims(draft_text('155.835 GiB.'),{'r':result},settings)==[]
    assert unsupported_numeric_claims(draft_text('155.83 GiB.'),{'r':result},settings)


def test_cpu_derived_quantities_preserve_unknown_and_reported_vcpu():
    cpu=Cpu(sockets=2,cores_per_socket=6,threads_per_core=2,vcpus=999)
    assert (cpu.physical_cores,cpu.logical_threads,cpu.vcpus)==(12,24,999)
    assert Cpu(cores_per_socket=6,threads_per_core=2,vcpus=24).physical_cores is None
    assert Cpu(sockets=2,cores_per_socket=6).logical_threads is None


def test_gpu_inventory_identity_joins_the_existing_service_pci_domain():
    tree={'Nodes':{'hardware':{'Nodes':{'video':{'Table':{'Rows':[
        {'slot':'02:00.0','name':'NVIDIA Corporation GP102 [GeForce GTX 1080 Ti]'},
        {'slot':'invalid','name':'invalid device'},
    ]}}}}}}
    result=gpus(tree,'hardware/video')
    assert result.rejected==1 and result.state=='partial'
    assert result.value['00000000:02:00.0']['vendor']=='NVIDIA Corporation'
    assert result.value['00000000:02:00.0']['model']=='NVIDIA Corporation GP102 [GeForce GTX 1080 Ti]'


@pytest.mark.parametrize("address", ["00000000:02:00.0", "00000000:0A:00.0", "0000:02:00.0", "02:00.0"])
def test_gpu_hardware_and_monitoring_descriptors_form_one_record(address):
    tree={'Nodes':{'hardware':{'Nodes':{
        'system':{'Attributes':{'Pairs':{'uuid':'00000000-0000-0000-0000-000000000001'}}},
        'video':{'Table':{'Rows':[{'slot':address,'name':'NVIDIA Corporation GP102'}]}}
    }}}}
    snapshot=build(RawData(hosts={'unit':{'name':'unit','labels':{'cmk/os_family':'linux'}}},
                           inventory={'unit':tree},services={'unit':[
        {'description':f'Nvidia GPU utilization {address}','check_command':'check_mk-nvidia_smi_gpu_util'}]}))
    gpu=next(iter(snapshot.hosts.values())).hardware.gpus
    normalized_address = "00000000:" + address[-7:].lower()
    assert list(gpu)==[normalized_address]
    assert gpu[normalized_address].model=='NVIDIA Corporation GP102'
    assert gpu[normalized_address].inventory_reported is True


def test_synthetic_role_wins_over_a_stale_inventory_identity():
    tree={'Nodes':{'hardware':{'Nodes':{'system':{'Attributes':{'Pairs':{
        'uuid':'00000000-0000-0000-0000-000000000001'}}}}}}}
    snapshot=_build(RawData(hosts={'alert-object':{'name':'alert-object','address':'0.0.0.0'}},
                           inventory={'alert-object':tree},services={'alert-object':[
        {'description':'backups','check_command':'check-mk-custom'}]}))
    assert not snapshot.hosts
    assert snapshot.monitoring_targets['alert-object'].object_role=='synthetic'
    assert 'backups' in snapshot.monitoring_targets['alert-object'].checks
    assert '0.0.0.0' not in snapshot.identity_references


def test_identity_view_uses_full_reverse_index_and_retains_all_candidates(environment):
    snapshot=environment[2]
    for host in snapshot.hosts.values():
        host.aliases=['shared-name']
    reindex(snapshot)
    result=evaluate(environment,"MATCH (r:IdentityReference) WHERE r.key='shared-name' RETURN r.key AS reference,r.hosts AS hosts,r.count AS candidates")
    assert result['rows']==[{'reference':'shared-name','hosts':['alpha','beta','gamma'],'candidates':3}]


def test_exact_published_name_is_required_for_inventory_and_resolution(environment):
    for text in ['Show hardware inventory for alpha.','Find alpha by its hostname, alias and IP.']:
        requirements=infer_requirements(text,environment[0].repository)
        assert requirements['targets']==['alpha']
        presentation=SimpleNamespace(purpose='overview')
        assert requirement_errors(requirements,{'r':{'target_coverage':['ping']}},presentation)==['missing_requested_target:alpha']


def test_canonical_requirement_rejects_source_patch_and_unaddressed_provenance():
    requirements={'canonical_view':True,'field_provenance':True}
    presentation=SimpleNamespace(purpose='comparison')
    result={'rows':[{'value':1}],'column_semantics':{'value':{'source_scope':'source_patch'}}}
    errors=requirement_errors(requirements,{'r':result},presentation)
    assert errors==['canonical_view_contains_source_patch','provenance_requires_field_locator']
    result['column_semantics']={'field':{'kind':'SourceOrigin','field':'key','source_scope':'canonical'}}
    assert requirement_errors(requirements,{'r':result},presentation)==[]


def test_conditional_count_nulls_are_not_missing_aggregate_operands(environment):
    result=evaluate(environment,'MATCH (h:Host) RETURN count(CASE WHEN h.hardware.memory.usable_bytes IS NULL THEN h.name END) AS missing')
    assert result['rows']==[{'missing':1}]
    assert result['coverage']['aggregate_operands']=={}
    summed=evaluate(environment,'MATCH (h:Host) RETURN sum(h.hardware.memory.usable_bytes) AS capacity')
    assert summed['coverage']['aggregate_operands']['capacity']['unknown']==1


@pytest.mark.asyncio
async def test_grouping_sorts_output_and_keeps_input_fact_units(service,settings,environment):
    for host,vendor in zip(environment[2].hosts.values(),['MakerB','MakerA','MakerA'],strict=True):
        host.hardware.server=Server(vendor=vendor)
    result=await service.query('MATCH (h:Host) RETURN h.name AS host,h.hardware.server.vendor AS vendor ORDER BY host',scope='turn')
    ref=result['result_ref']
    draft=settings.agent.interface_standard.answer_model.model_validate({
        'content':{'facts':[{'key':'facts.selected_rows','label':'Hosts in selection','result_ref':ref}]},
        'presentation':{'result_refs':[ref],'result_groupings':{ref:{
            'keys':[{'key':'vendor','label':'Vendor'}],
            'aggregates':[{'key':'hosts','field':'host','operation':'count_distinct','label':'Hosts'}],
            'order_by':[{'key':'hosts','descending':True}],
        }}}})
    final=await service.finalize_answer(draft,scope='turn')
    retained=service.result(final.presentation.result_refs[0],scope='turn')
    assert retained['rows']==[{'vendor':'MakerA','hosts':2},{'vendor':'MakerB','hosts':1}]
    assert final.content.facts[0].key=='facts.input.selected_rows'
    assert retained['facts']['input']['selected_rows']==3
    assert retained['facts']['selected_rows']==2


@pytest.mark.parametrize('headers,rows',[
    (['Platform','Machine type','Device type','Asset count'],[['linux','Physical','Workstation','2'],['freebsd','Physical','Server','4']]),
    (['Host','Utilization / encoder-decoder services','Memory services','Temperature services'],[['agplenus-fepmonster','12','4','4'],['gpu-dm','3','1','1']]),
    (['Interface','Address','Prefix length'],[['enp4s0f0.55','192.168.55.181','22']]),
])
def test_short_scalar_tables_fit_without_vertical_captions(headers,rows):
    formats=default_message_formats().model_copy(deep=True)
    formats.table_rendering.layout='grid'
    output='\n'.join(render_table(headers,rows,start=1,total=len(rows),width_chars=32,chunk_size=4000,language='en',formats=formats))
    assert '```text' in output and '> **' not in output
    grid=output.split('```text\n')[1].split('```')[0]
    assert all(len(line)<=32 for line in grid.splitlines())
    for row in rows:
        for cell in row:
            assert cell in output
    assert '\nPre\nfix\n' not in output


def test_compact_table_preserves_requested_values_before_long_descriptions():
    formats=default_message_formats().model_copy(deep=True)
    formats.table_rendering.layout='grid'
    output='\n'.join(render_table(['Host','Requested value','Extra info'],
        [['host-01','value-09','hidden-information-'+'z'*100]],start=1,total=1,width_chars=32,chunk_size=4000,language='en',formats=formats))
    assert 'value-09' in output and '…' in output and '```text' in output


def test_complete_reply_does_not_offer_more_rows():
    reply=PendingReply.parse('| Host | Count |\n|---|---|\n| alpha | 2 |',chunk_size=4000,page_rows=10,width_chars=32)
    reply.position=len(reply.units)
    assert 'Show all' not in reply.notice()


def test_nested_matching_objects_are_rows_not_truncated_cells(settings):
    result={'rows':[{'identifier':'shared-id','objects':[{'host':'alpha','model':'drive-a'},{'host':'beta','model':'drive-b'}]}],
            'columns':['identifier','objects'],'query_complete':True}
    draft=settings.agent.interface_standard.answer_model.model_validate({'presentation':{'kind':'table','result_refs':['r']}})
    reader=SimpleNamespace(result=lambda ref,scope:result)
    rendered=render_answer(draft,reader,scope='turn',settings=settings.agent.e0.presentation,
                           declaration=settings.agent.e0_declaration)
    assert 'objects.host' not in str(rendered) and 'alpha' in str(rendered) and 'beta' in str(rendered)
    assert rendered.tables[0].rows==2
    assert '(+' not in str(rendered)


def test_primary_columns_keep_other_retained_fields_in_details(settings):
    result={'rows':[{'host':'alpha','model':'model-a','serial':'complete-serial'}],
            'columns':['host','model','serial'],'query_complete':True}
    draft=settings.agent.interface_standard.answer_model.model_validate({'presentation':{
        'kind':'table','result_refs':['r'],'columns':[{'key':'host','label':'Host'},{'key':'model','label':'Model'}]}})
    reader=SimpleNamespace(result=lambda ref,scope:result)
    rendered=render_answer(draft,reader,scope='turn',settings=settings.agent.e0.presentation,
                           declaration=settings.agent.e0_declaration)
    assert 'complete-serial' not in str(rendered)
    assert 'complete-serial' in str(rendered.tables[0].detail_rows)
    pending=PendingReply.parse(rendered,chunk_size=4000,page_rows=10,width_chars=32)
    assert pending.has_details
    pending.expand_details()
    assert 'complete-serial' in '\n'.join(page.text for page in pending.pages(None))


def test_canonical_host_audit_cannot_substitute_monitoring_targets():
    result={'rows':[{'name':'alert-object'}],'column_semantics':{'name':{'owner_kinds':['MonitoringTarget']}}}
    errors=requirement_errors({'canonical_view':True},{'r':result},SimpleNamespace(purpose='overview'))
    assert errors==['canonical_inventory_requires_hosts']


async def test_cpu_derived_values_keep_the_origins_of_every_factor(service, environment):
    snapshot = environment[2]
    host = next(iter(snapshot.hosts.values()))
    host.hardware.cpu = Cpu(sockets=2, cores_per_socket=6, threads_per_core=2)
    old = "2020-01-01T00:00:00Z"
    snapshot.inventory_origins = {(host.name, "hardware.cpu"): {
        "sockets": {"source": "check_mk", "observed_at": old, "attempted_at": old, "state": "ok"},
        "cores_per_socket": {"source": "ansible_facts", "observed_at": old, "attempted_at": old, "state": "ok"},
        "threads_per_core": {"source": "ansible_facts", "observed_at": old, "attempted_at": old, "state": "ok"},
    }}
    result = await service.query("MATCH (h:Host) WHERE h.name='alpha' RETURN h.hardware.cpu.physical_cores AS cores,h.hardware.cpu.logical_threads AS threads", scope="turn")
    retained = service.result(result["result_ref"], scope="turn")
    assert retained["rows"] == [{"cores": 12, "threads": 24}]
    origins = retained["observations"]["groups"].values()
    assert {origin["source"] for origin in origins} >= {"check_mk", "ansible_facts"}
    assert {origin["source_observed_at"] for origin in origins if origin.get("source_observed_at")} == {old}


def test_budget_reduction_keeps_full_selection_and_request_contract(settings):
    import json
    from nerdush.agent.infrastructure_delivery import retained_result_delivery
    from nerdush.tool_runtime import remember_entry, tool_request_scope

    standard = settings.agent.interface_standard
    result = standard.normalize_result({
        "result_ref": "retained", "columns": ["host", "detail"],
        "rows": [{"host": "alpha", "detail": "x" * 100000}],
        "total_rows": 230, "preview_complete": False, "query_complete": True,
        "facts": {"selected_rows": 230, "matched_rows": 1269},
        "target_coverage": ["alpha"], "request_contract": {"targets": ["alpha"]},
        "coverage": {"objects": "complete", "fields": "complete", "predicates": "complete"},
        "observations": {"selection": {"matched_rows": 1269, "selected_rows": 230}},
    })
    payload = json.dumps(result)
    with tool_request_scope("turn", interface_standard=standard, chars_per_token=3) as state:
        entry = remember_entry(name="query_infrastructure", arguments={}, payload=payload,
                               payload_chars=len(payload), baseline_chars=len(payload),
                               encoding="json", visible_to_model=True)
        delivered = json.loads(retained_result_delivery(payload, entry, state, available_tokens=2048))
    assert delivered["rows"] == []
    assert delivered["preview"]["complete"] is False
    assert delivered["facts"] == result["facts"]
    assert delivered["observations"]["selection"] == result["observations"]["selection"]
    assert delivered["request_contract"] == result["request_contract"]
    assert delivered["target_coverage"] == ["alpha"]
    assert delivered["coverage"]["objects"] == "complete"
    assert entry.payload == payload


def test_wrapped_source_record_keeps_scope_and_owner_contract():
    result = {
        "columns": ["arbitrary_alias"],
        "rows": [{"arbitrary_alias": {"vendor": "reported-vendor"}}],
        "column_semantics": {"arbitrary_alias": {
            "source_scope": "source_patch", "owner_kinds": ["Host"],
            "record_fields": {"vendor": {"kind": "Server", "field": "vendor"}},
        }},
    }
    assert requirement_errors({"canonical_view": True}, {"r": result},
                              SimpleNamespace(purpose="overview")) == ["canonical_view_contains_source_patch"]
    from nerdush.presentation.records import record_view
    rows, path = record_view(result["rows"], result["column_semantics"])
    assert rows == [{"vendor": "reported-vendor"}] and path == "arbitrary_alias"
    assert record_view(result["rows"])[1] == ""


def test_numeric_claims_share_configured_rounding_for_non_byte_measurements():
    result = {"rows": [{"load": 50.061}], "facts": {"selected_rows": 1}}
    assert unsupported_numeric_claims(draft_text("Load is 50.06 percent."), {"r": result}) == []
    precise = PresentationSettings(quantity_decimal_places=3, quantity_max_decimal_places=3)
    assert unsupported_numeric_claims(draft_text("Load is 50.06 percent."), {"r": result}, precise)
