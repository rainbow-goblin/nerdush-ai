"""Production display policies preserve selected evidence and retained Details."""

from copy import deepcopy
from decimal import Decimal

import pytest
from answer_contract import (
    AnswerContent,
    AnswerDraft,
    Column,
    Presentation,
    render_answer,
)
from nerdush.config import PresentationSettings
from nerdush.topology2.identity import EntityReference

REF = "graph/hosts/asset:sha256:" + "b" * 64 + "/hardware/disks/sdb"
ENTITY_REF = EntityReference('Subnet', (('project','test-project'),), (('key','192.0.2.0/24'),),
                             'test-generation').token


class Results:
    def __init__(self, rows, **extra):
        self.payload = {"rows": rows, "query_complete": True, **extra}

    def result(self, reference, *, scope):
        assert reference == "result" and scope == "turn"
        return self.payload


def render(service, **presentation):
    draft = AnswerDraft(
        content=AnswerContent(),
        presentation=Presentation(kind="table", result_refs=["result"], **presentation),
    )
    return render_answer(draft, service, scope="turn", language="ru")


def nested_tables(answer):
    """Inspect complete structural evidence carried beside the mobile overview."""
    return [nested for table in answer.tables for row in table.nested_tables for nested in row]


def test_nested_selected_values_are_complete_and_original_evidence_is_unchanged():
    disks = {
        f"disk-{i}": {
            "ref": REF,
            "model": "WD Blue",
            "size_bytes": 1000204886016,
            "serial": f"serial-{i}",
            "partitions": {"part": i},
        }
        for i in range(26)
    }
    service = Results([{"host": f"node-{i}", "disks": disks} for i in range(21)])
    before = deepcopy(service.payload)
    answer = render(service)
    assert all(f"node-{i}" in answer for i in range(21))
    assert "graph/" not in answer and "sha256:" not in answer
    details = nested_tables(answer)
    assert len(details) == 21
    assert all("serial-25" in str(table.rows) and "part: 25" in str(table.rows) for table in details)
    assert all(table.headers == tuple(disks) and len(table.rows[0]) == 26 for table in details)
    assert "(+" not in answer and "Нужны подробности?" not in answer
    assert service.payload == before


def test_sql_projected_disk_groups_are_readable_without_json():
    service = Results(
        [
            {
                "host": "worker9-hpc",
                "disks": [
                    {"model": "WD Blue SN570", "count": 2, "capacity": "1 TB"},
                    {"model": "Samsung SSD 870", "count": 4, "capacity": "500 GB"},
                ],
            }
        ]
    )
    answer = render(service)
    assert "WD Blue SN570" in answer and "count: 2" in answer
    assert "Samsung SSD 870" in answer and "500 GB" in answer
    assert "{" not in answer and "[" not in answer
    assert "Нужны подробности?" not in answer


def test_repeated_shallow_structures_are_grouped_without_domain_templates():
    service = Results(
        [
            {
                "host": "node",
                "devices": [
                    {"model": "same", "capacity": "1 TB"},
                    {"model": "same", "capacity": "1 TB"},
                    {"model": "other", "capacity": "2 TB"},
                ],
            }
        ]
    )
    answer = render(service, purpose="list")
    assert "2× (model: same; capacity: 1 TB)" in answer
    assert answer.count("model: same") == 1
    assert "model: other" in answer


def test_unselected_sql_summaries_do_not_become_extra_user_tables():
    service = Results(
        [{"host": "node"}],
        summaries={"coverage": [{"hosts": 1, "known": 1}]},
    )
    answer = render(service, purpose="list")
    assert "node" in answer
    assert "coverage" not in answer and "known" not in answer


def test_full_detail_keeps_every_requested_fact_but_refs_are_opt_in():
    service = Results(
        [
            {
                "host": "pve1",
                "disks": {
                    f"disk-{i}": {
                        "ref": REF,
                        "serial": f"serial-{i}",
                        "size_bytes": i,
                        "partitions": {"p1": i + 1},
                    }
                    for i in range(47)
                },
            }
        ]
    )
    answer = render(service, purpose="details")
    details = nested_tables(answer)
    assert len(details) == 1 and len(details[0].rows[0]) == 47
    assert all(f"serial-{i}" in str(details[0].rows) for i in range(47))
    assert "p1: 47" in str(details[0].rows)
    assert REF not in str(details)
    explicit = render(service, purpose="details", show_references=True)
    assert REF in str(nested_tables(explicit))


def test_reference_alias_and_json_recursive_edge_cannot_leak_metadata():
    service = Results(
        [
            {
                "host": "node",
                "path_alias": REF,
                "payload": '{"ref":"' + REF + '","model":"WD Blue","partitions":{}}',
            }
        ]
    )
    answer = render(service)
    assert REF not in answer and "path_alias" not in answer and "WD Blue" in answer
    assert '"partitions"' not in answer
    assert REF in render(service, show_references=True)


def test_entity_references_are_opt_in_across_aliases_nested_values_keys_and_text():
    service=Results([{'name':'NET8','technical_alias':ENTITY_REF,
        'payload':{'reference':ENTITY_REF,'description':'Useful context'},
        'note':'Internal ID: '+ENTITY_REF,
        'mapping':{ENTITY_REF:{'description':'Preserved description'}}}])
    before=deepcopy(service.payload)
    hidden=render(service)
    assert ENTITY_REF not in hidden and ENTITY_REF not in str(nested_tables(hidden))
    assert 'technical_alias' not in hidden and 'Useful context' in hidden
    explicit=render(service,show_references=True)
    assert ENTITY_REF in explicit and ENTITY_REF in str(nested_tables(explicit))
    assert service.payload==before


def test_all_unknown_columns_stay_visible_and_empty_collection_does_not_mean_absent():
    answer = render(Results([{"host": "node", "cpu_model": None, "disks": {}}]))
    assert "cpu model" in answer and "—" in answer
    assert "не указано" in answer


def test_byte_units_are_explicit_and_converted_without_float_rounding():
    service = Results(
        [
            {
                "host": "pve1",
                "installed": 1099511627776,
                "usable": 1068973527040,
                "exact": {"decimal": "1000204886016"},
                "zero": 0,
            }
        ]
    )
    columns = [
        Column(key="host", label="Хост"),
        Column(key="installed", label="Установлено", unit="bytes", display_unit="GiB"),
        Column(key="usable", label="Доступно ОС", unit="bytes", display_unit="GiB"),
        Column(key="exact", label="Точно", unit="bytes", display_unit="bytes"),
        Column(key="zero", label="Ноль", unit="bytes", display_unit="GB"),
    ]
    answer = render(service, columns=columns)
    assert "1024 GiB" in answer and "995.56 GiB" in answer
    assert "1000204886016 bytes" in answer and "0 GB" in answer
    assert service.payload["rows"][0]["usable"] == 1068973527040
    from answer_contract import interface

    standard, _ = interface()
    normalized = standard.normalize_answer({
        "content": {}, "presentation": {"columns": [
            {"key": "unknown", "label": "No unit evidence", "display_unit": "GiB"}
        ]},
    })
    assert normalized.presentation.columns[0].display_unit is None
    assert any(issue.code == "display_unit_without_source_unit" for issue in normalized.diagnostics)


def test_small_positive_capacity_is_not_rounded_to_zero():
    answer = render(
        Results([{"one_byte": 1}]),
        columns=[
            Column(key="one_byte", label="Small", unit="bytes", display_unit="GiB")
        ],
    )
    assert "0 GiB" not in answer
    assert f"{Decimal(1) / 1024**3:f}" in answer


def test_units_on_summary_and_all_projected_groups_are_preserved():
    service = Results(
        [{"host": "node", "groups": [{"model": str(i)} for i in range(9)]}],
        summaries={"RAM": [{"total": 1024**4}]},
    )
    draft = AnswerDraft(
        content=AnswerContent(),
        presentation=Presentation(
            kind="table",
            result_refs=["result"],
            summary_columns={
                "RAM": [
                    Column(key="total", label="Всего", unit="bytes", display_unit="TiB")
                ]
            },
        ),
    )
    answer = render_answer(
        draft,
        service,
        scope="turn",
        language="ru",
        settings=PresentationSettings(quantity_decimal_places=3),
    )
    assert all(f"model: {i}" in answer for i in range(9))
    assert "1 TiB" in answer and "Всего" in answer


def test_coverage_and_failure_reasons_remain_visible_without_raw_refs():
    service = Results(
        [{"host": "node"}],
        query_complete=False,
        coverage={"base_rows": 3, "unknown_filters": 2},
        issues=[{"ref": REF, "reason": "source failed", "data_state": "failed"}],
    )
    answer = render(service, purpose="diagnosis")
    assert "Неопределённые проверки условий: 2" in answer
    assert "source failed" in answer
    assert service.payload["issues"][0]["data_state"] == "failed"
    assert REF not in answer


def test_full_flat_inventory_preserves_all_selected_rows():
    service = Results(
        [{"host": f"node-{i}", "serial": f"serial-{i}"} for i in range(80)]
    )
    answer = render(service, purpose="details")
    assert all(f"serial-{i}" in answer for i in range(80))
    assert "| node-79 | serial-79 |" in answer
    assert "Нужны подробности?" not in answer


@pytest.mark.parametrize(
    "language,phrase",
    [("he", "לא דווח"), ("es", "no indicado"), ("pt", "não informado")],
)
def test_missing_values_use_reply_language(language, phrase):
    service = Results([{"host": "node", "objects": {}}])
    draft = AnswerDraft(
        content=AnswerContent(),
        presentation=Presentation(kind="table", result_refs=["result"]),
    )
    assert phrase in render_answer(draft, service, scope="turn", language=language)


@pytest.mark.parametrize(
    "purpose", ["overview", "list", "comparison", "diagnosis", "details"]
)
def test_last_nested_failure_is_never_replaced_by_a_first_n_sample(purpose):
    service = Results(
        [
            {
                "events": [
                    {
                        "sequence": i,
                        "observation": {
                            "status": "failed" if i == 39 else "ok",
                            "reason": "late critical evidence" if i == 39 else None,
                        },
                    }
                    for i in range(40)
                ]
            }
        ]
    )
    answer = render(service, purpose=purpose)
    tables = nested_tables(answer)
    assert len(tables) == 1
    assert len(tables[0].rows) == 40
    assert tables[0].headers == ("sequence", "observation")
    assert tables[0].rows[-1] == ("39", "status: failed; reason: late critical evidence")
    assert tables[0].rows[0][0] == "0"
    assert "(+" not in answer and '{"' not in answer


@pytest.mark.parametrize("purpose", ["overview", "comparison", "diagnosis"])
def test_summary_view_is_explicit_and_full_evidence_remains_retained(purpose):
    service = Results(
        [{"message": "unnecessary exhaustive body"} for _ in range(80)],
        summaries={
            "totals": [{"inputs": 80, "failed": 1, "unknown": 4}],
            "exceptions": [{"message": "late critical evidence"}],
        },
        query_complete=False,
        coverage={"unknown_filters": 4},
        issues=[{"reason": "source timeout"}],
    )
    before = deepcopy(service.payload)
    answer = render(
        service,
        purpose=purpose,
        include_rows=False,
        summary_columns={
            "totals": [
                Column(key="inputs", label="Inputs"),
                Column(key="failed", label="Failed"),
                Column(key="unknown", label="Unknown"),
            ],
            "exceptions": [Column(key="message", label="Exception")],
        },
    )
    assert "unnecessary exhaustive body" not in answer
    assert "80" in answer and "late critical evidence" in answer
    if purpose == "diagnosis":
        assert "Неопределённые проверки условий: 4" in answer and "source timeout" in answer
    else:
        assert "Полноту проверки условий подтвердить не удалось" in answer
    assert service.payload == before


@pytest.mark.parametrize("purpose", ["list", "details"])
def test_purpose_does_not_override_an_explicit_summary_only_declaration(purpose):
    service = Results(
        [{"entity": f"entity-{i}"} for i in range(78)],
        summaries={"totals": [{"inputs": 78}]},
    )
    answer = render(service, purpose=purpose, include_rows=False)
    assert all(f"entity-{i}" not in answer for i in range(78))
    assert Presentation(purpose=purpose, include_rows=False).include_rows is False


def test_missing_summaries_do_not_override_hidden_rows():
    service = Results(
        [{"evidence": "last relevant observation"}], summaries={"empty": []}
    )
    assert "last relevant observation" not in render(service, include_rows=False)


async def test_large_nested_diagnosis_retains_every_detail_for_telegram():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from answer_contract import deliver_answer

    service = Results(
        [
            {
                "events": {
                    f"event-{i}": {
                        "observation": {
                            "message": "complete evidence " * 10,
                            "status": "failed" if i == 39 else "ok",
                        }
                    }
                    for i in range(40)
                }
            }
        ]
    )
    answer = render(service, purpose="diagnosis")
    message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
    await deliver_answer(
        SimpleNamespace(effective_message=message),
        answer,
        4000,
    )
    message.reply_document.assert_not_awaited()
    from nerdush.telegram.paging import PendingReply

    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=80)
    details = "\n".join(page.text for page in pending.extra_pages(0, len(pending.units)))
    assert "event-0" in details and "status" in details and "ok" in details
    assert "event-39" in details and "failed" in details
    statuses = [table.rows[0][-1] for table in nested_tables(answer) if table.headers == ("message", "status")]
    assert statuses == ["ok"] * 39 + ["failed"]
