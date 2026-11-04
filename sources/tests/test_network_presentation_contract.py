"""Regression boundaries: selected entities, typed addresses and explicit forms."""

from copy import deepcopy
from types import SimpleNamespace

from nerdush.presentation.answer import render_answer
from nerdush.telegram.paging import PendingReply

from test_infrastructure_engine import settings as settings


def test_nested_address_projection_retains_every_interface_address_and_order():
    from nerdush.presentation.addresses import ipv4_cidr
    addresses = [{'label': 'Address', 'key': f'192.0.2.{index}',
                  'properties': {'prefix': 22}} for index in (8, 9, 10)]
    value = {'ip': [addresses[:2], addresses[2:]]}
    original = deepcopy(value)
    assert ipv4_cidr(value) == ['192.0.2.8/22', '192.0.2.9/22', '192.0.2.10/22']
    assert ipv4_cidr({'ip': []}) == []
    assert ipv4_cidr({'192.0.2.8': {'prefix': 22}, '2001:db8::8': {'prefix': 64}}) == ['192.0.2.8/22']
    assert value == original


def test_failed_address_formatting_displays_original_instead_of_missing(settings):
    answer = render(settings, [{'port': 'one', 'addresses': {'ip': 'invalid-address'}}],
                    columns=[{'key': 'port', 'label': 'Port'},
                             {'key': 'addresses', 'label': 'IPv4/CIDR', 'format': 'ipv4_cidr'}])
    assert 'invalid-address' in answer


def test_follow_up_delivery_starts_after_committed_rows_and_preserves_total(settings):
    from nerdush.presentation.delivery import RenderedAnswer, TablePolicy
    text = '| Interface |\n| --- |\n' + '\n'.join(f'| eno{i} |' for i in range(6))
    answer = RenderedAnswer(text, tables=(TablePolicy(('Interface',), 6),),
                           result_refs=('retained-adapters',), presentation={'start_row': 2})
    reply = PendingReply.parse(answer, chunk_size=4000, page_rows=2, width_chars=64,
                               formats=settings.telegram.message_formats)
    assert reply.shown == 2 and reply.total == 6 and reply.remaining == 4
    pages = list(reply.pages(2))
    emitted = '\n'.join(page.text for page in pages)
    assert 'eno2' in emitted and 'eno3' in emitted
    assert 'eno0' not in emitted and 'eno1' not in emitted
    reply.position = pages[-1].end
    assert reply.selection_delivery() == {'result_refs': ['retained-adapters'], 'shown': 4,
                                         'total': 6, 'remaining': 2, 'page_size': 2}


def render(settings, rows, **presentation):
    result = {"rows": rows, "query_complete": True}
    draft = settings.agent.interface_standard.normalize_answer({"presentation": {
        "kind": "table", "purpose": "details", "result_refs": ["saved"], **presentation}})
    return render_answer(draft, SimpleNamespace(result=lambda *args, **kwargs: result), scope="turn",
                         settings=settings.agent.e0.presentation, declaration=settings.agent.e0_declaration)


def test_nested_observations_do_not_change_row_entity_or_table_form(settings):
    peers = [{"host": "peer-a", "port": "a"}, {"host": "peer-b", "port": "b"}]
    rows = [{"port": "one", "peers": peers}, {"port": "two", "peers": peers}]
    original = deepcopy(rows)
    for purpose in ("list", "details"):
        answer = render(settings, rows, purpose=purpose)
        assert [table.rows for table in answer.tables] == [2]
        assert "| port | peers |" in answer
        assert rows == original


def test_explicit_address_format_keeps_masks_and_source_and_excludes_ipv6(settings):
    rows = [{"port": "one", "addresses": [{"ip": "192.0.2.8", "prefix": 22},
            {"ip": "192.0.2.9", "prefix": None}, {"ip": "2001:db8::8", "prefix": 64}]},
            {"port": "two", "addresses": []}]
    original = deepcopy(rows)
    answer = render(settings, rows, columns=[{"key": "port", "label": "Port"},
        {"key": "addresses", "label": "IPv4/CIDR", "format": "ipv4_cidr"}])
    assert "192.0.2.8/22<br>192.0.2.9" in answer
    assert "2001:db8" not in answer and "ip:" not in answer and "prefix:" not in answer
    assert [table.rows for table in answer.tables] == [2] and rows == original


def test_dns_rows_are_tables_with_normal_pagination(settings):
    rows = [{"name": f"record-{i}.example", "address": f"192.0.2.{i}"} for i in range(1, 18)]
    answer = render(settings, rows, delivery="page")
    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=64,
        formats=settings.telegram.message_formats, delivery_policy=settings.telegram.delivery)
    for page in pending.pages(10):
        pending.position = page.end
    assert pending.total == 17 and pending.shown == 10 and pending.remaining == 7
    assert pending.delivery == "page" and [table.rows for table in answer.tables] == [17]


def test_reference_visibility_does_not_expose_transport_wrappers(settings):
    rows = [{"port": "one", "peers": [{"label": "Peer", "key": 0,
            "properties": {"host": "peer-a", "port": "a"}}]}]
    answer = render(settings, rows, show_references=True)
    assert "label:" not in answer and "properties:" not in answer and "key: 0" not in answer
    assert "peer-a" in answer and [table.rows for table in answer.tables] == [1]
