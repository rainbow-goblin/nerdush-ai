"""Regressions from complete operational traces, without live infrastructure."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from nerdush.agent.paging import estimate_tokens
from nerdush.agent.service import AgentService
from nerdush.agent.tool_execution import _model_delivery
from nerdush.infrastructure_query.capabilities import compact_index, discovery_index
from nerdush.presentation.answer import render_answer
from nerdush.presentation.delivery import RenderedAnswer
from nerdush.presentation.profiles import profile_columns
from nerdush.telegram.paging import PendingReply
from nerdush.tool_runtime import remember_entry, tool_request_scope
from nerdush.topology2.cypher_graph import GraphSchema
from test_agent_service import Models, ScriptedModel, profile_runtime as profile_runtime, runtime as runtime
from test_cypher import service as service
from test_infrastructure_engine import settings as settings
from test_topology2_query import environment as environment


def test_advertised_short_result_handles_are_exact_and_scope_isolated(environment):
    from nerdush.topology2.query_common import QueryError
    graph = environment[0]
    graph.begin_scope('handles')
    report = graph.retain_report({'rows': [{'route': '192.0.2.0/24'}], 'query_complete': True}, scope='handles')
    handle = report['result_handle']
    retained = graph.result(report['result_ref'], scope='handles')
    assert graph.result(handle, scope='handles') is retained
    with pytest.raises(QueryError):
        graph.result(handle, scope='different-session')
    with pytest.raises(QueryError):
        graph.result(report['result_ref'][:-1], scope='handles')
    graph.begin_scope('follow-up', inherited={handle: retained}, primary_refs=[handle])
    reused = {**retained, 'selection_reuse': {'kind': 'session'}}
    assert graph.result(handle, scope='follow-up') == reused
    assert graph.result(report['result_ref'], scope='follow-up') == reused


def test_compact_discovery_preserves_meaning_and_separate_namespaces(profile_runtime):
    agent, _, _, graph = profile_runtime
    index = compact_index(agent.infrastructure_service, GraphSchema(graph.schema))
    assert 'this static list is not current health' in index
    assert 'EnvironmentObservation' in index and 'component_states' in index
    discovery = discovery_index(agent.infrastructure_service)
    assert discovery['guides']['kind'] == 'query_guide'
    assert 'switch_hardware' not in discovery['guides']['entries']
    assert 'switch_hardware' in discovery['presentation_profiles']['entries']
    bindings = discovery['presentation_profiles']['entries']['board_bios']['bindings']
    assert bindings['F0675']['keys'] == ['bios', 'bios_version']


async def test_dynamic_provider_without_collection_does_not_invalidate_declared_schema(profile_runtime):
    agent, _, _, _ = profile_runtime
    service = agent.infrastructure_service
    service.priority = ('cache', 'checkmk', 'device')
    service.enabled = lambda _: True
    native = SimpleNamespace(name='checkmk', requires_target=False, capability={},
        supports=lambda _: True, describe=AsyncMock(return_value={}))
    device = SimpleNamespace(name='device', requires_target=True, collections={'device_environment': {}},
        supports=lambda name: name == 'device_environment',
        describe=AsyncMock(return_value={'data': {'type': 'map'}}))
    service.register(native)
    service.register(device)
    result = await service.query("CALL infrastructure.schema('device_environment') YIELD row RETURN row.catalog AS catalog",
                                 scope='discovery')
    assert result['execution_status'] == 'complete' and result['query_complete']
    assert not result['issues']
    catalog = service.result(result['result_ref'], scope='discovery')['rows'][0]['catalog']
    assert catalog['fields_by_source'] == {'device': {'data': {'type': 'map'}}}
    assert catalog['not_applicable_sources'] == ['checkmk']


class SearchUntilFinalModel(ScriptedModel):
    """Repeat a cached query until only the terminal answer tool is offered."""

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._seen.append(list(messages))
        names = {getattr(t, 'name', None) or t.get('function', t).get('name')
                 for t in self._bound_tools}
        if 'query_infrastructure' in names:
            message = AIMessage(content='', tool_calls=[{'name': 'query_infrastructure',
                'id': 'query-' + str(len(self._seen)),
                'args': {'query': 'MATCH (h:Host) RETURN h.name AS host ORDER BY host'}}])
        else:
            payload = json.loads(next(m.content for m in reversed(messages)
                                      if isinstance(m, ToolMessage) and m.name == 'query_infrastructure'))
            message = self._final_message({'content': {'paragraphs': ['Available hosts.']},
                'presentation': {'kind': 'table', 'result_refs': [payload['result_ref']]}})
        return ChatResult(generations=[ChatGeneration(message=message)])


@pytest.mark.parametrize('iterations,model_calls', [(2, 10), (24, 3)])
async def test_search_limit_keeps_a_model_owned_terminal_call_and_complete_rows(runtime, iterations, model_calls):
    original, _, sessions, graph = runtime
    original.settings.max_tool_iterations = iterations
    original.settings.max_model_calls = model_calls
    original.settings.max_model_tool_calls = 10
    model = SearchUntilFinalModel()
    agent = AgentService(settings=original.settings, models=Models(model), sessions=sessions,
        tools=original.tools, topology2=original.topology2, query_service=graph,
        infrastructure_service=original.infrastructure_service)
    answer = await agent.respond('terminal-test', 'List the hosts', request_id='terminal')
    assert len(model._seen) == 3
    assert all(name in answer for name in ['alpha', 'beta', 'gamma'])
    assert 'unavailable' not in answer.lower()
    terminal = [m for m in model._seen[-1] if m.additional_kwargs.get('nerdush_context') == 'query_execution']
    assert len(terminal) == 1 and '"search_complete": true' in terminal[0].content
    sessions.append_turn.assert_awaited_once()


def test_soft_preview_target_cannot_reject_a_contract_that_fits_real_window(profile_runtime):
    settings = profile_runtime[0].settings
    result = settings.interface_standard.normalize_result({'result_ref': 'retained-long-issues',
        'rows': [{'host': 'alpha'}], 'query_complete': False, 'execution_status': 'partial',
        'issues': [{'source': 'device', 'code': 'partial', 'message': 'source detail ' * 2000}]})
    payload = json.dumps(result)
    with tool_request_scope('adaptive-window', interface_standard=settings.interface_standard, chars_per_token=3) as state:
        state.model_input_available_tokens = 20000
        state.model_tool_result_target_tokens = 512
        entry = remember_entry(name='query_infrastructure', arguments={}, payload=payload,
            payload_chars=len(payload), baseline_chars=len(payload), encoding='json', visible_to_model=True)
        delivered = _model_delivery(payload, entry, origin='agent')
        decoded = json.loads(delivered)
        assert decoded['result_ref'] == result['result_ref']
        assert decoded['execution_status'] == 'partial'
        assert decoded['issues'] == result['issues']
        assert state.model_input_used_tool_tokens <= state.model_input_available_tokens
        assert estimate_tokens(delivered, chars_per_token=3) > 512
        assert entry.payload == payload


def test_multiple_result_deliveries_share_the_actual_remaining_window(profile_runtime):
    standard = profile_runtime[0].standard
    result = standard.normalize_result({'result_ref': 'large-selection',
        'rows': [{'host': f'node-{index}', 'detail': 'x' * 200} for index in range(40)],
        'query_complete': True})
    payload = json.dumps(result)
    with tool_request_scope('shared-window', interface_standard=standard, chars_per_token=3) as state:
        state.model_input_available_tokens = 4000
        state.model_tool_result_target_tokens = 2000
        delivered = []
        for query in ['first', 'second']:
            entry = remember_entry(name='query_infrastructure', arguments={'query': query}, payload=payload,
                payload_chars=len(payload), baseline_chars=len(payload), encoding='json', visible_to_model=True)
            delivered.append(_model_delivery(payload, entry, origin='agent'))
            assert entry.payload == payload
        total = sum(estimate_tokens(value, chars_per_token=3) + 32 for value in delivered)
        assert total == state.model_input_used_tool_tokens <= state.model_input_available_tokens
        assert all(json.loads(value)['preview']['total_rows'] == 40 for value in delivered)


def test_history_delivery_cannot_spend_space_already_used_by_infrastructure(profile_runtime):
    from nerdush.agent.segment_tools import _deliver

    settings = profile_runtime[0].settings
    standard = settings.interface_standard
    result = standard.normalize_result({'result_ref': 'shared-history',
        'rows': [{'host': f'node-{index}', 'detail': 'x' * 200} for index in range(40)],
        'query_complete': True})
    payload = json.dumps(result)
    with tool_request_scope('mixed-window', interface_standard=standard, chars_per_token=3) as state:
        state.model_input_available_tokens = 2500
        state.model_tool_result_target_tokens = 2000
        entry = remember_entry(name='query_infrastructure', arguments={}, payload=payload,
            payload_chars=len(payload), baseline_chars=len(payload), encoding='json', visible_to_model=True)
        _model_delivery(payload, entry, origin='agent')
        before = state.model_input_used_tool_tokens
        history = json.dumps({'messages': ['x' * 4000]})
        delivered = _deliver(history, settings.conversation_segments)
        assert json.loads(delivered)['error'] == 'history_result_budget_unavailable'
        assert state.model_input_used_tool_tokens == before


async def test_retained_metadata_is_projectable_and_scope_bound(service):
    result = await service.query('MATCH (h:Host) RETURN h.name AS host ORDER BY host', scope='metadata')
    reference = result['result_ref']
    original = service.result(reference, scope='metadata')
    query = 'CALL topology.result($ref,{metadata:true}) YIELD row RETURN row.metadata.coverage.objects AS coverage'
    metadata = await service.query(query, parameters={'ref': reference}, scope='metadata')
    assert metadata['rows'] == [{'coverage': 'complete'}], metadata.get('issues')
    assert service.result(reference, scope='metadata') == original
    wrong = await service.query(query, parameters={'ref': reference}, scope='other-request')
    assert wrong['execution_status'] == 'failed'


async def test_with_node_alias_does_not_attach_unread_sibling_dns_evidence(service, environment):
    snapshot = environment[2]
    when = '2026-10-01T00:00:00+00:00'
    snapshot.inventory_origins = {
        ('alpha', 'hardware'): {'memory.usable_bytes': {'source': 'ansible_facts',
            'attempted_at': when, 'observed_at': when, 'state': 'ok'}},
        ('alpha', 'network'): {'dns_servers': {'source': 'dns',
            'attempted_at': when, 'observed_at': when, 'state': 'ok'}},
    }
    selected = await service.query('MATCH (h:Host) WHERE h.name=$host WITH h WITH h '
        'RETURN h.name AS host,h.hardware.memory.usable_bytes AS bytes',
        parameters={'host': 'alpha'}, scope='lineage')
    full = service.result(selected['result_ref'], scope='lineage')
    from nerdush.observations.lineage import selected_evidence
    used = selected_evidence(full['observations'], len(full['rows']))
    sources = {full['observations']['groups'][key]['source'] for key in used}
    assert 'ansible_facts' in sources and 'dns' not in sources
    assert full['rows'] == [{'host': 'alpha', 'bytes': 512}]


@pytest.mark.parametrize('profile,bindings,row,expected', [
    ('board_bios', {'host': 'host', 'board_model': 'board', 'bios_version': 'bios', 'bios_date': 'date'},
     {'host': 'alpha', 'board': 'board-a', 'bios': '2.0', 'date': '2026-01-01'}, {'host', 'board', 'bios', 'date'}),
    ('server_adapters', {'interface': 'name', 'ipv4': 'addresses', 'mtu': 'mtu'},
     {'name': 'eth0', 'addresses': [{'ip': '192.0.2.1', 'prefix': 24}], 'mtu': 9000}, {'name', 'addresses', 'mtu'}),
    ('haproxy_frontends', {'provider': 'host', 'frontend': 'name', 'bind_address': 'address', 'port': 'port', 'mode': 'mode'},
     {'host': 'alpha', 'name': 'api', 'address': '192.0.2.1', 'port': 443, 'mode': 'tcp'}, {'host', 'name', 'address', 'port', 'mode'}),
    ('carp_vips', {'host': 'host', 'vip': 'ip', 'interface': 'interface', 'vhid': 'vhid'},
     {'host': 'alpha', 'ip': '192.0.2.2', 'interface': 'ix0', 'vhid': 3}, {'host', 'ip', 'interface', 'vhid'}),
    ('filesystems', {'mount': 'mount', 'device': 'device', 'capacity': 'bytes'},
     {'mount': '/', 'device': '/dev/root', 'bytes': 1024**3}, {'mount', 'device', 'bytes'}),
])
def test_declared_bindings_cover_requested_scalar_fields(profile_runtime, profile, bindings, row, expected):
    settings = profile_runtime[0].settings
    standard = settings.interface_standard
    selection = standard.models['ResultProfile'].model_validate({'profile': profile,
        'bindings': bindings, 'requested_fields': list(bindings)})
    resolved = profile_columns(selection, settings.e0.presentation.profile_catalog, [row], set(row),
        purpose='list', language='en', column_type=standard.models['Column'])
    assert {column.key for column in resolved.primary} == expected


def test_page_size_preserves_all_69_rows_and_an_exact_next_page():
    text = '| Host | Device |\n|---|---|\n' + '\n'.join(f'| alpha | disk-{i:02} |' for i in range(69))
    reply = PendingReply.parse(RenderedAnswer(text, page_size=10), chunk_size=10000, page_rows=25, width_chars=120)
    assert reply.page_rows == 10 and reply.total == 69
    first = list(reply.pages(reply.page_rows))
    assert 'disk-09' in '\n'.join(p.text for p in first)
    assert 'disk-10' not in '\n'.join(p.text for p in first)
    for page in first:
        reply.position = page.end
    assert reply.remaining == 59
    second = list(reply.pages(10))
    assert 'disk-10' in '\n'.join(p.text for p in second)
    assert 'disk-19' in '\n'.join(p.text for p in second)
    assert 'disk-20' not in '\n'.join(p.text for p in second)


def test_explicit_fixed_layout_survives_named_profile_factoring(profile_runtime):
    agent, _, _, graph = profile_runtime
    rows = [{'host': name, 'size': 32 * 1024**3, 'type': 'DDR4', 'vendor': 'Samsung', 'count': 12}
            for name in ['alpha', 'beta']]
    selected = graph.retain_report({'rows': rows, 'columns': list(rows[0]), 'query_complete': True}, scope='fixed')
    reference = selected['result_ref']
    draft = agent.standard.normalize_answer({'presentation': {'kind': 'table', 'result_refs': [reference],
        'preserve_columns': True, 'result_profiles': {reference: {'profile': 'memory_modules', 'owner': 'host',
            'bindings': {key: key for key in ['size', 'type', 'vendor', 'count']},
            'requested_fields': ['size', 'type', 'vendor', 'count']}}}})
    answer = render_answer(draft, graph, scope='fixed', settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration)
    reply = PendingReply.parse(answer, chunk_size=10000, page_rows=10, width_chars=120)
    row = next(unit for unit in reply.units if unit.row is not None)
    assert len(row.headers) == 5


def test_invalid_page_size_is_rejected_by_the_shared_contract(profile_runtime):
    standard = profile_runtime[0].standard
    with pytest.raises(ValueError):
        standard.normalize_answer({'presentation': {'page_size': 0}})
