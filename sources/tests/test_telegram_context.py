"""Regression cases for grouped inventory, compact quantities and actual rich blocks."""

import json
from copy import deepcopy

import pytest

from nerdush.presentation.answer import render_answer
from nerdush.presentation.delivery import RenderedAnswer, TablePolicy
from nerdush.presentation.units import compact_rate
from nerdush.telegram.handlers import _continue_reply, _deliver_reply
from nerdush.telegram.paging import PendingReply
from nerdush.telegram.rich_tables import record_pages
from nerdush.message_formats import default_message_formats
from test_agent_service import runtime as runtime  # noqa: PLC0414
from test_telegram_disclosures import payloads
from test_telegram_views import native_environment


@pytest.mark.asyncio
async def test_all_model_visible_network_examples_execute_as_separate_results(runtime):
    """Run the actual instructions through the public service, including IPv4 route scope."""
    from pathlib import Path
    import yaml
    from nerdush.topology2.records import Interface, Port, Route, LldpNeighbor
    from nerdush.topology2.merge import reindex

    agent, _, _, graph = runtime
    snapshot = graph.repository.capture().snapshot
    host, peer, _ = snapshot.hosts.values()
    host.hardware.ports['eth0'] = Port(name='eth0', kind='physical', speed_mbps=10000, mtu=1500, driver='ixgbe',
        lldp_neighbors=[LldpNeighbor(system=peer.name, port='eth9')])
    host.network.interfaces['eth0'] = Interface(name='eth0')
    peer.hardware.ports['eth9'] = Port(name='eth9', kind='physical')
    host.network.routes = [Route(destination='0.0.0.0/0', gateway='192.0.2.254', interface='eth0', type='default'),
                           Route(destination='192.0.2.0/24', interface='eth0', type='connected'),
                           Route(destination='fe80::/64', interface='eth0', type='connected')]
    host.network.dns_servers = ['192.0.2.53']
    host.network.dns_search = ['example.test']
    reindex(snapshot)
    guide = yaml.safe_load((Path(__file__).parents[1] / 'YAML/prompts/e0_contract.yml').read_text())['query_guides']
    guide = '\n'.join(guide.values())
    examples = {name: next(line.split(': ', 1)[1] for line in guide.splitlines() if line.startswith('Example ' + name + ':'))
                for name in ('physical adapter selection', 'IPv4 routes', 'configured DNS', 'resolved LLDP')}
    graph.begin_scope('network-examples')
    results = {name: await agent.infrastructure_service.query(query, parameters={'host': host.name}, scope='network-examples')
               for name, query in examples.items()}
    for name, result in results.items():
        assert 'result_ref' in result, (name, result.get('issues'), result.get('diagnostics'))
    assert len({result['result_ref'] for result in results.values()}) == 4
    assert all(result['execution_status'] == 'complete' for result in results.values())
    # Tool previews are deliberately one row in this fixture; assertions use saved selections.
    results = {name: graph.result(result['result_ref'], scope='network-examples') for name, result in results.items()}
    assert results['physical adapter selection']['rows'][0]['ip_cidr'] == []
    routes = results['IPv4 routes']['rows']
    assert len(routes) == 2 and routes[1]['gateway'] == 'direct'
    assert results['configured DNS']['rows'][0]['servers'] == ['192.0.2.53']
    assert results['resolved LLDP']['rows'] == [{'host': host.name, 'interface': 'eth0', 'neighbor': peer.name, 'neighbor_port': 'eth9'}]
    reference = results['physical adapter selection']['result_ref']
    draft = agent.standard.answer_model.model_validate({'presentation': {'kind': 'table', 'result_refs': [reference],
        'columns': [{'key': 'host', 'label': 'Client'}, {'key': 'interface', 'label': 'Interface'}]}})
    answer = render_answer(draft, graph, scope='network-examples', settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration, language='en')
    assert answer.tables[0].owner_column == 0
    pending = PendingReply.parse(answer, chunk_size=3900, page_rows=10, width_chars=64)
    assert pending.units[0].shared_host == host.name and pending.units[0].view_columns == (1,)


@pytest.mark.parametrize(('value', 'unit', 'expected'), [
    (100, 'mbit_per_second', '100M'), (1000, 'mbit_per_second', '1G'),
    (2500, 'mbit_per_second', '2.5G'), (10000, 'mbit_per_second', '10G'),
    (0, 'mbit_per_second', '0b/s'), (1, 'bit_per_second', '1b/s'),
    ('0.000001', 'mbit_per_second', '1b/s'), (1000000, 'mbit_per_second', '1T'),
])
def test_declared_rate_is_exact_and_does_not_infer_link_state(value, unit, expected):
    """Use decimal SI rates, retaining zero, small values and fractional capacities."""
    assert compact_rate(value, unit) == expected


@pytest.mark.asyncio
async def test_separate_network_results_keep_context_through_table_blocks_and_back(runtime):
    """Exercise transport decoding, retained evidence and Telegram's actual outgoing payload."""
    agent, _, _, graph = runtime
    graph.begin_scope('network-sections')
    adapter_rows = [dict(host='node1', interface='eno' + str(i),
                        addresses=['192.0.2.' + str(i) + '/24', '198.51.100.' + str(i) + '/24'],
                        speed=10000 if i < 2 else 0, mtu=1500 if i < 2 else 9000,
                        driver='ixgbe' if i < 2 else 'virtio_net', mac='02:00:00:00:00:0' + str(i))
                    for i in range(3)]
    source_rows = [adapter_rows,
                   [dict(host='node1', destination='0.0.0.0/0', gateway='192.0.2.254', interface='eno0'),
                    dict(host='node1', destination='192.0.2.0/24', gateway='direct', interface='eno0')],
                   [dict(host='node1', servers=['192.0.2.53', '192.0.2.54'])],
                   [dict(host='node1', interface='eno0', peer='switch', peer_port='xe-0/0/1')]]
    references, originals = [], []
    for rows in source_rows:
        result = graph.retain_report({'rows': rows, 'columns': list(rows[0]), 'query_complete': True}, scope='network-sections')
        references.append(result['result_ref'])
        originals.append(deepcopy(graph.result(result['result_ref'], scope='network-sections')))
    adapter_columns = [{'key': key, 'label': label, 'compact': key not in {'mac', 'mtu', 'driver'},
                        **({'unit': 'mbit_per_second', 'display_unit': 'compact_rate'} if key == 'speed' else {})}
                       for key, label in [('host', 'Host'), ('interface', 'Interface'), ('addresses', 'IPv4/CIDR'),
                                          ('speed', 'Speed'), ('mac', 'MAC'), ('mtu', 'MTU'), ('driver', 'Driver')]]
    draft = agent.standard.answer_model.model_validate({'presentation': {
        'kind': 'table', 'result_refs': references,
        'result_columns': {references[0]: adapter_columns},
        'result_titles': dict(zip(references, ['Network adapters', 'Routes', 'DNS', 'LLDP'], strict=True))}})
    draft = agent.standard.decode_answer_transport(agent.standard.encode_answer_transport(draft.model_dump()))
    answer = render_answer(draft, graph, scope='network-sections', settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration, language='en')
    message, update, context, container, telegram_runtime, bot = native_environment()
    container.settings.telegram.reply_table_page_rows = 20
    container.settings.telegram.delivery.max_messages_per_batch = 30
    await _deliver_reply(update, context=context, container=container, text=answer)
    pending = telegram_runtime.pending_reply('telegram:123:0:456')
    sent = payloads(bot)
    headings = [block['text'] for packet in sent for block in packet['blocks'] if block['type'] == 'heading']
    assert headings == ['node1', 'Network adapters', 'Routes', 'DNS', 'LLDP']
    tables = [block for packet in sent for block in packet['blocks'] if block['type'] == 'table']
    assert len(tables) == 4
    assert [cell['text'] for cell in tables[0]['cells'][0]] == ['Interface', 'IPv4/CIDR', 'Speed', 'MAC', 'MTU']
    assert tables[0]['cells'][1][1]['text'] == '192.0.2.0/24\n198.51.100.0/24'
    assert tables[0]['cells'][1][2]['text'] == '10G'
    sections = [block for packet in sent for block in packet['blocks'] if block['type'] == 'details']
    assert all('eno' in block['summary'] and 'node1' in block['summary'] for block in sections)
    assert len(sections) == 3
    assert all([cell['text'] for cell in block['blocks'][0]['cells'][0]] == ['Driver'] for block in sections)
    assert pending.shown == 7 and pending.complete
    assert all(not button.callback_data.endswith(':info') for row in message.reply_text.await_args.kwargs['reply_markup'].inline_keyboard for button in row)
    bot.do_api_request.reset_mock()
    await _continue_reply(update, context, 'blocks', token=pending.token)
    cards = [block for packet in payloads(bot) for block in packet['blocks'] if block['type'] == 'blockquote']
    assert len(cards) == 7
    assert all(part['type'] == 'paragraph' for card in cards for part in card['blocks'])
    assert '02:00:00:00:00:00' in json.dumps(cards)
    assert all(block['type'] != 'details' for packet in payloads(bot) for block in packet['blocks'])
    bot.do_api_request.reset_mock()
    await _continue_reply(update, context, 'table', token=pending.token)
    assert pending.shown == 7
    assert originals == [graph.result(ref, scope='network-sections') for ref in references]
    container.agent.respond.assert_not_awaited()


def test_empty_supplementary_values_do_not_create_disclosures():
    """Inapplicable all-empty hardware cells must not produce empty details sections."""
    text = RenderedAnswer('| Name | MAC | Driver |\n|---|---|---|\n| route | — | — |',
        tables=[TablePolicy(('Name', 'MAC', 'Driver'), 1, compact_columns=(0,))])
    pending = PendingReply.parse(text, chunk_size=3900, page_rows=10, width_chars=5)
    assert pending.extra_data(pending.units[0]) == ([], [])
    assert pending.extra_pages(0, len(pending.units)) == []


@pytest.mark.asyncio
async def test_primary_fields_are_not_repeated_in_retained_details(runtime):
    """An omitted result field supplements the primary view instead of copying it."""
    agent, _, _, graph = runtime
    graph.begin_scope('supplement')
    result = graph.retain_report({'rows': [dict(interface='eno1', speed=10000, mtu=1500, driver='ixgbe')],
                                 'query_complete': True}, scope='supplement')
    draft = agent.standard.answer_model.model_validate({'presentation': {'kind': 'table',
        'result_refs': [result['result_ref']], 'columns': [{'key': 'interface', 'label': 'Interface'},
                                                        {'key': 'speed', 'label': 'Speed'}]}})
    answer = render_answer(draft, graph, scope='supplement', settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration, language='en')
    assert answer.tables[0].detail_headers == ('mtu', 'driver')
    assert answer.tables[0].detail_rows == ((('1500', 'ixgbe'),),)


@pytest.mark.asyncio
async def test_one_group_member_stays_a_member_instead_of_becoming_owner_fields(runtime):
    """A one-member GPU overview must not put the member's PCI address in the owner card."""
    agent, _, _, graph = runtime
    graph.begin_scope('one-member')
    parent_value = 'owner-capacity-' + 'x' * 100
    result = graph.retain_report({'rows': [{'host': 'node', 'gpus': 1, 'capacity': parent_value}], 'query_complete': True,
        'group_details': {'source': {'rows': [{'host': 'node', 'pci': '0000:01:00.0'}]}, 'members': [[0]]}}, scope='one-member')
    draft = agent.standard.answer_model.model_validate({'presentation': {'kind': 'table', 'result_refs': [result['result_ref']],
        'columns': [{'key': 'host', 'label': 'Host'}, {'key': 'gpus', 'label': 'GPUs'},
                    {'key': 'capacity', 'label': 'Capacity', 'compact': False}]}})
    answer = render_answer(draft, graph, scope='one-member', settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration, language='en')
    pending = PendingReply.parse(answer, chunk_size=3900, page_rows=10, width_chars=64)
    pending.view_mode = 'blocks'
    pending.rich_available = True
    pages = pending.pages(None)
    cards = [block for page in pages for block in (page.rich_message or {}).get('blocks', []) if block['type'] == 'blockquote']
    assert '0000:01:00.0' not in json.dumps(cards)
    assert parent_value in json.dumps(cards)
    details = [block for page in pages for block in (page.rich_message or {}).get('blocks', []) if block['type'] == 'details']
    assert '0000:01:00.0' in json.dumps(details)
    pending.view_mode = 'table'
    table_pages = pending.pages(None)
    assert parent_value in ''.join(page.text for page in table_pages)
    assert '0000:01:00.0' in ''.join(page.text for page in table_pages)


@pytest.mark.parametrize('preserve', [False, True])
def test_context_uses_complete_raw_constants_and_honours_fixed_columns(preserve):
    """A page's equal values do not prove group-wide equality; unknowns stay visible."""
    text = RenderedAnswer('| Host | Name | Driver | Speed | Unknown |\n|---|---|---|---|---|\n'
        '| node | eno1 | ixgbe | 10G | — |\n| node | eno2 | ixgbe | 10G | — |\n'
        '| node | eno3 | ixgbe | 0b/s | — |', tables=[TablePolicy(
            ('Host', 'Name', 'Driver', 'Speed', 'Unknown'), 3, constants=(0, 2), preserve_columns=preserve)])
    pending = PendingReply.parse(text, chunk_size=3900, page_rows=2, width_chars=64)
    unit = pending.units[0]
    assert unit.view_columns == ((0, 1, 2, 3, 4) if preserve else (1, 3, 4))
    assert 3 not in unit.context_columns and 4 not in unit.context_columns
    pending.view_mode = 'table'
    pages = pending.pages(2)
    assert '10G' in '\n'.join(page.text for page in pages)
    assert '0b/s' not in '\n'.join(page.text for page in pages)


def test_cards_preserve_long_unicode_and_literal_fields_with_bounded_payloads():
    """Real paragraph/card boundaries survive long-value fragmentation and fallback."""
    value = '🧪/device_name/`<>&' * 400 + 'TAIL'
    pages = list(record_pages([(['Name', 'Value'], ['eno1', value])], chunk_size=500,
                             formats=default_message_formats()))
    plain = ''.join(part['text'] for _, packet in pages for card in packet['blocks']
                    for part in card['blocks'][1:])
    assert plain.replace('Value: ', '').replace(' ', '') == value
    assert all(len(json.dumps(packet, ensure_ascii=False).encode('utf-8')) < 32768 for _, packet in pages)
    assert all(len(text) <= 500 for text, _ in pages)


def test_identical_table_shapes_keep_their_own_titles_and_replay_context():
    """Different selections with identical captions/counts must not share the first policy."""
    text = RenderedAnswer('First\n\n| Host | Name |\n|---|---|\n| node | eno1 |\n\n'
                          'Second\n\n| Host | Name |\n|---|---|\n| node | eno2 |', tables=[
        TablePolicy(('Host', 'Name'), 1, title='First'), TablePolicy(('Host', 'Name'), 1, title='Second')])
    pending = PendingReply.parse(text, chunk_size=3900, page_rows=10, width_chars=64)
    pending.view_mode = 'table'
    pages = pending.pages(None)
    assert [unit.table_title for unit in pending.units] == ['First', 'Second']
    headings = [block['text'] for page in pages for block in (page.rich_message or {}).get('blocks', []) if block['type'] == 'heading']
    assert headings == ['node', 'First', 'Second']


def test_long_common_value_remains_bounded_and_available_in_context():
    """Moving a shared field out of rows must not bypass message-size bounds."""
    value = 'x' * 900 + 'TAIL'
    text = RenderedAnswer('| Name | Description |\n|---|---|\n| eno1 | ' + value + ' |\n| eno2 | ' + value + ' |',
        tables=[TablePolicy(('Name', 'Description'), 2, constants=(1,))])
    pending = PendingReply.parse(text, chunk_size=500, page_rows=10, width_chars=64)
    pending.view_mode = 'table'
    pages = pending.pages(None)
    assert all(len(page.text) <= 500 for page in pages)
    assert 'TAIL' in ''.join(page.text for page in pages)
    assert pending.units[0].row[1] == value


def test_many_short_fields_do_not_exceed_native_block_limit():
    """An explicit wide record needs block-count bounds as well as character bounds."""
    pages = list(record_pages([(['Name', *(['V'] * 600)], ['eno1', *(['1'] * 600)])], chunk_size=3900,
                             formats=default_message_formats()))
    assert sum(len(card['blocks']) - 1 for _, packet in pages for card in packet['blocks']) == 600
    assert all(sum(1 + len(card['blocks']) for card in packet['blocks']) <= 400 for _, packet in pages)
