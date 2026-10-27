"""Small transport replays of the narrow monitoring tables reported by the user."""
from copy import deepcopy

import pytest

from nerdush.message_formats import default_message_formats
from nerdush.presentation.delivery import RenderedAnswer, TablePolicy
from nerdush.telegram.paging import PendingReply
from nerdush.telegram.rich_tables import table_pages


def native_tables(pages):
    return [block for page in pages if page.rich_message
            for block in page.rich_message['blocks'] if block['type'] == 'table']


def test_configured_aliases_free_space_without_mutating_or_shortening_problem_text():
    headers = ['Host', 'Check', 'State', 'Duration', 'Reported problem']
    problem = 'Used: 90.56% — 36.2 GiB of 40.0 GiB; full threshold and trend details.'
    rows = [['hamutale-prd', 'Filesystem /home', '🔴 CRIT', '8d 3h', problem]]
    original = deepcopy((headers, rows))
    pages = table_pages(headers, rows, chunk_size=3400,
                        column_styles=default_message_formats().table_rendering.native_columns)
    cells = pages[0][1]['blocks'][0]['cells']
    assert [cell['text'] for cell in cells[0]] == ['Host', 'Check', 'State', 'Age', 'Details']
    assert [cell['text'] for cell in cells[1]] == ['hamutale-prd', 'Filesystem /home', '🔴', '8d 3h', problem]
    assert (headers, rows) == original


@pytest.mark.parametrize('states', [['up', 'down'], ['🔴 CRIT', 'unexpected vendor state']])
def test_unmapped_states_keep_the_entire_column_exactly_as_given(states):
    pages = table_pages(['State'], [[value] for value in states], chunk_size=3400,
                        column_styles=default_message_formats().table_rendering.native_columns)
    assert [row[0]['text'] for row in pages[0][1]['blocks'][0]['cells'][1:]] == states


def test_explicit_monitoring_owner_moves_to_heading_and_pagination_preserves_checks():
    headers = ('Host', 'Check', 'State', 'Finding')
    rows = [('alpha', 'NTP Time', '🔴 CRIT', 'sync age 37d'),
            ('alpha', 'IPMI Sensor Summary', '🟡 WARN', 'GPU_FAN12 warning')]
    text = '| ' + ' | '.join(headers) + ' |\n|---|---|---|---|\n' + '\n'.join(
        '| ' + ' | '.join(row) + ' |' for row in rows)
    answer = RenderedAnswer(text, tables=(TablePolicy(headers, 2, owner_column=0, force_grid=True),))
    reply = PendingReply.parse(answer, chunk_size=3400, page_rows=10, width_chars=80, language='en')
    reply.view_mode, reply.rich_available = 'table', True
    first = reply.pages(1)
    assert any(block.get('type') == 'heading' and block.get('text') == 'alpha'
               for page in first if page.rich_message for block in page.rich_message['blocks'])
    cells = native_tables(first)[0]['cells']
    assert [cell['text'] for cell in cells[0]] == ['Check', 'State', 'Details']
    assert [cell['text'] for cell in cells[1]] == ['NTP Time', '🔴', 'sync age 37d']
    reply.position = first[-1].end
    assert reply.shown == 1 and reply.remaining == 1
    later = native_tables(reply.pages(1))[0]['cells']
    assert [cell['text'] for cell in later[1]] == ['IPMI Sensor Summary', '🟡', 'GPU_FAN12 warning']
    assert rows[0][2] == '🔴 CRIT' and reply.total == 2


def test_distinct_single_row_owners_stay_identifiable_in_one_table():
    headers = ('Host', 'Check', 'State', 'Finding')
    answer = RenderedAnswer('| Host | Check | State | Finding |\n|---|---|---|---|\n'
        '| alpha | NTP | CRIT | stale |\n| beta | NTP | WARN | offset |',
        tables=(TablePolicy(headers, 2, owner_column=0, force_grid=True),))
    reply = PendingReply.parse(answer, chunk_size=3400, page_rows=10, width_chars=80, language='en')
    reply.view_mode, reply.rich_available = 'table', True
    cells = native_tables(reply.pages(None))[0]['cells']
    assert [row[0]['text'] for row in cells] == ['Host', 'alpha', 'beta']
