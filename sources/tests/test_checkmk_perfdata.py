"""Check_MK/Nagios performance-data parsing."""

from __future__ import annotations

import pytest

from nerdush.checkmk.perfdata import PerfMetric, parse_perf_data


# Regression case: parses memory metrics and preserves zero.
def test_parses_memory_metrics_and_preserves_zero() -> None:
    metrics = parse_perf_data(
        "mem_used_percent=6.215185;;;; "
        "mem_available=382303715328B;;;; swap_total=0;;;;"
    )

    assert metrics["mem_used_percent"].value == pytest.approx(6.215185)
    assert metrics["mem_available"].unit == "B"
    assert metrics["swap_total"].value == 0.0
    assert metrics["swap_total"].value is not None


# Regression case: parses thresholds and quoted labels.
def test_parses_thresholds_and_quoted_labels() -> None:
    metrics = parse_perf_data(
        "'Filesystem /'=31.72%;80;90;0;100 'Bob''s metric'=1.5s;;;;"
    )

    root = metrics["Filesystem /"]
    assert root == PerfMetric(
        name="Filesystem /",
        value=31.72,
        unit="%",
        warn=80.0,
        crit=90.0,
        minimum=0.0,
        maximum=100.0,
        raw_value="31.72%",
    )
    assert metrics["Bob's metric"].value == 1.5


# Regression case: unknown value is explicit not dropped.
def test_unknown_value_is_explicit_not_dropped() -> None:
    metric = parse_perf_data("latency=U;;;;")["latency"]

    assert metric.value is None
    assert metric.raw_value == "U"


# Regression case: malformed input fails explicitly.
@pytest.mark.parametrize(
    "value",
    [
        "broken",
        "a=1;;;; a=2;;;;",
        "a=1;2;3;4;5;6",
    ],
)
def test_malformed_input_fails_explicitly(value: str) -> None:
    with pytest.raises(ValueError):
        parse_perf_data(value)


# Regression case: empty input is empty mapping.
def test_empty_input_is_empty_mapping() -> None:
    assert parse_perf_data("") == {}
