"""Display policy protects readable answers without changing SQL evidence."""

from copy import deepcopy
from decimal import Decimal

import pytest
from nerdush.agent.presentation import (
    AnswerContent,
    AnswerDraft,
    Column,
    Presentation,
    render_answer,
)
from nerdush.config import PresentationSettings

REF = "graph/hosts/asset:sha256:" + "b" * 64 + "/hardware/disks/sdb"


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


def test_nested_inventory_is_bounded_and_original_evidence_is_unchanged():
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
    assert len(answer) < 4000
    assert all(f"node-{i}" in answer for i in range(21))
    assert "graph/" not in answer and "sha256:" not in answer
    assert '"partitions"' not in answer and "serial-25" not in answer
    assert "+23" in answer and "Нужны подробности?" in answer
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
    answer = render(service, detail="full")
    assert all(f"serial-{i}" in answer for i in range(47))
    assert "partitions / p1: 47" in answer and "Нужны подробности?" not in answer
    assert REF not in answer and '"serial"' not in answer
    explicit = render(service, detail="full", show_references=True)
    assert REF in explicit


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


def test_all_unknown_columns_stay_visible_and_empty_collection_does_not_mean_absent():
    answer = render(Results([{"host": "node", "cpu_model": None, "disks": {}}]))
    assert "cpu_model" in answer and "—" in answer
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
    with pytest.raises(ValueError, match="display_unit_requires_source_unit"):
        Column(key="unknown", label="No unit evidence", display_unit="GiB")


def test_small_positive_capacity_is_not_rounded_to_zero():
    answer = render(
        Results([{"one_byte": 1}]),
        columns=[
            Column(key="one_byte", label="Small", unit="bytes", display_unit="GiB")
        ],
    )
    assert "0 GiB" not in answer
    assert f"{Decimal(1) / 1024**3:f}" in answer


def test_units_on_summary_and_configurable_nested_preview():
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
        settings=PresentationSettings(nested_preview_items=1),
    )
    assert "+8" in answer and "1 TiB" in answer and "Всего" in answer


def test_coverage_and_failure_reasons_remain_visible_without_raw_refs():
    service = Results(
        [{"host": "node"}],
        query_complete=False,
        coverage={"base_rows": 3, "unknown_filters": 2},
        issues=[{"ref": REF, "reason": "source failed", "data_state": "failed"}],
    )
    answer = render(service)
    assert "Неполное покрытие" in answer and "unknown_filters: 2" in answer
    assert "source failed" in answer and "data_state: failed" in answer
    assert REF not in answer


def test_full_flat_inventory_uses_complete_labeled_records():
    service = Results(
        [{"host": f"node-{i}", "serial": f"serial-{i}"} for i in range(80)]
    )
    answer = render(service, detail="full")
    assert all(f"serial-{i}" in answer for i in range(80))
    assert "| ---" not in answer and "- host: node-79" in answer
    assert "Нужны подробности?" not in answer


@pytest.mark.parametrize(
    "language,phrase",
    [("he", "פרטים נוספים"), ("es", "más detalles"), ("pt", "mais detalhes")],
)
def test_nested_detail_offer_uses_reply_language(language, phrase):
    service = Results(
        [
            {
                "host": "node",
                "objects": {str(i): {"nested": {"size": i}} for i in range(5)},
            }
        ]
    )
    draft = AnswerDraft(
        content=AnswerContent(),
        presentation=Presentation(kind="table", result_refs=["result"]),
    )
    assert phrase in render_answer(draft, service, scope="turn", language=language)
