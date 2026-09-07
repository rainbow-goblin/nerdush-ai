"""Внутренние вызовы сборщиков не подпадают под бюджет модели.

Регрессия к дефекту от 07.09.2026: агрегирующий инструмент вызывает сборщик
через _invoke_internal и тут же разбирает его выдачу обратно в словарь, чтобы
собрать общую структуру. Эта промежуточная выдача модели не показывается
никогда -- показывается только агрегат. Применение к ней бюджета модели
отбрасывало значения до того, как агрегатор мог их отфильтровать, а сам агрегат
затем ограничивался второй раз уже на выходе.
"""

from __future__ import annotations

import json

from nerdush.tool_runtime import (
    deterministic_evidence_scope,
    evidence_may_reach_model,
    internal_tool_scope,
    is_internal_tool_call,
)
from nerdush.tool_serialization import (
    DEFAULT_MAX_MODEL_RESULT_CHARS,
    SEMANTIC_SUMMARY_FORMAT,
    serialize_tool_result,
)


def _budget() -> int | None:
    """Повторяет условие из _execute_tool."""

    if evidence_may_reach_model() and not is_internal_tool_call():
        return DEFAULT_MAX_MODEL_RESULT_CHARS
    return None


def _host_context(name: str) -> dict:
    return {
        "found": True,
        "host": {"name": name, "state_name": "UP"},
        "services": {
            "format": "table-v1",
            "columns": ["host_name", "description", "state", "perf_data"],
            "rows": [
                [
                    name,
                    "Memory" if index == 7 else f"Service {index}",
                    0,
                    " ".join(f"m{item}={item * 1000};;;;" for item in range(40)),
                ]
                for index in range(43)
            ],
        },
    }


def test_default_scope_keeps_the_model_budget() -> None:
    assert _budget() == DEFAULT_MAX_MODEL_RESULT_CHARS


def test_internal_scope_lifts_the_budget() -> None:
    with internal_tool_scope():
        assert _budget() is None


def test_scope_is_restored_on_exit() -> None:
    with internal_tool_scope():
        pass

    assert _budget() == DEFAULT_MAX_MODEL_RESULT_CHARS
    assert is_internal_tool_call() is False


def test_scopes_compose_without_leaking() -> None:
    with deterministic_evidence_scope():
        assert _budget() is None
        with internal_tool_scope():
            assert _budget() is None
        assert _budget() is None
    assert _budget() == DEFAULT_MAX_MODEL_RESULT_CHARS


def test_collector_payload_stays_filterable_inside_a_broker() -> None:
    """Ключевое свойство: агрегатор получает строки, а не их пересчёт.

    Со сводкой вместо данных selector и любая другая фильтрация работать не
    может -- фильтровать нечего.
    """

    source = _host_context("worker10-hpc")

    outer = serialize_tool_result(
        source, mode="compact", max_model_chars=DEFAULT_MAX_MODEL_RESULT_CHARS
    )
    assert outer.encoding == SEMANTIC_SUMMARY_FORMAT
    summarised = json.loads(outer.payload)["summary"]["services"]["rows"]
    assert isinstance(summarised, dict)  # пересчёт, а не строки

    with internal_tool_scope():
        inner = serialize_tool_result(source, mode="compact", max_model_chars=_budget())
    assert inner.encoding != SEMANTIC_SUMMARY_FORMAT
    rows = json.loads(inner.payload)["services"]["rows"]
    assert isinstance(rows, list)
    assert len(rows) == 43
    assert any(row[1] == "Memory" for row in rows)
