"""Runtime contracts must not become a second interpreter of model answers.

These scripted responses exercise execution and rendering boundaries. They do
not evaluate a live model's understanding or establish answer correctness.
"""

import json

import pytest
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from nerdush.agent.answer_contract import selection_catalog, validate_answer
from nerdush.memory.selections import selection_context
from nerdush.presentation.answer import render_answer
from nerdush.topology2.class_factory import from_mapping
from nerdush.topology2.merge import reindex

from test_agent_service import runtime as runtime  # noqa: PLC0414


async def test_nfs_server_is_a_relation_filter_without_becoming_an_output_row(runtime):
    """A real indexed mount query can return clients without the named server."""
    agent, model, _, _ = runtime
    snapshot = agent.topology2.snapshot
    client = next(host for host in snapshot.hosts.values() if host.name == 'alpha')
    client.storage = from_mapping(type(client.storage), {'mounts': {
        '/shared': {'kind': 'nfs', 'source': 'beta:/exports/shared', 'source_path': '/exports/shared'},
    }})
    reindex(snapshot)
    model.query = True
    model.query_plan = {'query': "MATCH (m:SemanticNfsMount) WHERE m.authority='beta' "
                        "RETURN m.host AS client,m.mount AS mount,m.source_path AS path ORDER BY client"}
    answer = await agent.respond('nfs:clients', 'Какие хосты монтируют NFS с beta?', request_id='nfs-clients')
    assert 'alpha' in answer and '/exports/shared' in answer
    assert 'beta' not in answer and sum(table.rows for table in answer.tables) == 1
    assert len(model._seen) == 2
    summary = agent.request_timings.thread_summary('nfs:clients')['last_answer_contract']
    assert summary['completion_status'] == 'valid' and summary['answer_repairs'] == 0


@pytest.mark.parametrize('prose', [
    'For comparison, a 999 GiB threshold would select another population.',
    'CPU has 49 threads; OS version 6 is a separate property.',
    'The next diagnostic uses 5 steps and a 60 second interval.',
])
async def test_prose_numbers_are_not_inferred_and_vetoed_by_code(runtime, prose):
    agent, model, _, _ = runtime
    model.query = True
    model.plain_reply = json.dumps({'content': {'paragraphs': [prose]}})
    answer = await agent.respond('meaning:numbers', 'Explain the comparison', request_id='meaning-numbers')
    assert answer == prose and not answer.tables and not answer.result_refs
    assert len(model._seen) == 2


@pytest.mark.parametrize('declaration', [
    {'kind': 'text', 'purpose': 'overview', 'include_rows': False, 'delivery': 'page', 'preserve_columns': False},
    {'kind': 'table', 'purpose': 'details', 'include_rows': False, 'delivery': 'all', 'preserve_columns': True},
    {'kind': 'table', 'purpose': 'list', 'include_rows': True, 'delivery': 'all', 'preserve_columns': False},
])
async def test_declared_presentation_is_not_rewritten_from_question_keywords(runtime, declaration):
    agent, model, _, _ = runtime
    model.query = True
    model.answer_presentation = declaration
    answer = await agent.respond('meaning:format', 'Show the complete inventory table', request_id='meaning-format')
    assert all(answer.presentation[key] == value for key, value in declaration.items())
    assert bool(answer.tables) is declaration['include_rows']
    assert len(model._seen) == 2


async def test_legacy_inferred_contract_is_neither_enforced_nor_reintroduced_as_context(runtime):
    agent, _, _, graph = runtime
    legacy = {'rows': [{'client': 'alpha'}], 'columns': ['client'], 'result_ref': 'legacy',
              'request_contract': {'targets': ['beta'], 'metrics': ['host.cpu.load_1m']}}
    graph.begin_scope('legacy', inherited={'legacy': legacy}, primary_refs=['legacy'])
    draft = agent.standard.normalize_answer({'presentation': {'result_refs': ['legacy']}})
    assert validate_answer(draft, graph, scope='legacy') == []
    assert 'request_contract' not in selection_catalog(graph, 'legacy')[0]
    assert 'request_contract' not in selection_context({'results': {'legacy': legacy}})['results'][0]
    assert graph.result('legacy', scope='legacy')['rows'] == [{'client': 'alpha'}]
    graph.release('legacy')


@pytest.mark.parametrize('kind', ['facts', 'row'])
async def test_scalar_fact_does_not_implicitly_add_record_rows(runtime, kind):
    agent, _, _, graph = runtime
    graph.begin_scope('fact')
    result = graph.retain_report({'rows': [{'host': 'alpha', 'count': 3}], 'columns': ['host', 'count']}, scope='fact')
    ref = result['result_ref']
    key = 'facts.selected_rows' if kind == 'facts' else 'rows.0.count'
    draft = agent.standard.normalize_answer({'content': {'facts': [{'result_ref': ref, 'key': key, 'label': 'Count'}]}})
    assert not validate_answer(draft, graph, scope='fact')
    answer = render_answer(draft, graph, scope='fact', settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration)
    assert 'Count' in answer and 'alpha' not in answer and not answer.tables
    assert answer.result_refs == (ref,)
    graph.release('fact')


async def test_technical_reference_paths_and_scope_isolation_still_fail(runtime):
    agent, _, _, graph = runtime
    graph.begin_scope('owner')
    graph.begin_scope('other')
    result = graph.retain_report({'rows': [{'host': 'alpha', 'value': None}], 'columns': ['host', 'value']}, scope='owner')
    ref = result['result_ref']
    draft = agent.standard.normalize_answer({'content': {'facts': [{'result_ref': ref, 'key': 'rows.0.missing', 'label': 'Value'}]},
        'presentation': {'result_refs': [ref], 'columns': [{'key': 'missing', 'label': 'Missing'}]}})
    assert validate_answer(draft, graph, scope='other') == ['unknown_result_ref:' + ref, 'unknown_column:missing']
    assert validate_answer(draft, graph, scope='owner') == ['unknown_column:missing', 'invalid_fact_path:rows.0.missing']
    graph.release('other')
    graph.release('owner')


async def test_prompt_preserves_the_raw_question_and_has_no_inferred_request_contract(runtime):
    agent, model, _, _ = runtime
    question = 'Which of those clients still mount from beta?'
    await agent.respond('meaning:prompt', question, request_id='meaning-prompt')
    messages = model._seen[0]
    assert any(isinstance(message, HumanMessage) and message.content == question for message in messages)
    system = '\n'.join(str(message.content) for message in messages if isinstance(message, SystemMessage))
    assert 'You own interpretation' in system and 'server side' in system
    assert '[Resolved request contract]' not in system
    assert not any(isinstance(message, ToolMessage) for message in messages)
