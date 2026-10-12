"""Typed parser for Nagios/Check_MK performance data."""

from __future__ import annotations

import re
from dataclasses import dataclass

_NUMBER_WITH_UNIT = re.compile(
    r"^(?P<number>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(?P<unit>.*)$"
)
_TOKEN = re.compile(
    r"(?:^|\s+)(?:'(?P<quoted>(?:[^']|'')*)'|(?P<bare>[^\s=]+))=(?P<body>[^\s]+)"
)


@dataclass(frozen=True, slots=True)
class PerfMetric:
    """One parsed performance-data metric.

    value is None only when the source explicitly reports the Nagios
    unknown marker U. Zero is always retained as a real value.
    """

    name: str
    value: float | None
    unit: str | None
    warn: float | None
    crit: float | None
    minimum: float | None
    maximum: float | None
    raw_value: str


# Produce number for monitoring evidence.
def _number(value: str) -> float | None:
    text = value.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


# Produce value and unit for monitoring evidence.
def _value_and_unit(raw: str) -> tuple[float | None, str | None]:
    if raw.upper() == "U":
        return None, None
    match = _NUMBER_WITH_UNIT.fullmatch(raw)
    if match is None:
        raise ValueError(f"invalid perf_data value: {raw!r}")
    unit = match.group("unit") or None
    return float(match.group("number")), unit


def parse_perf_data(text: str) -> dict[str, PerfMetric]:
    """Parse a Check_MK/Nagios performance-data string.

    The accepted wire format is label=value[unit];warn;crit;min;max.
    Labels containing spaces are single-quoted and an embedded quote is
    represented by two quotes. Range thresholds remain None because they
    are not scalar values; the raw metric value and source unit are preserved.
    Malformed tokens fail explicitly instead of disappearing silently.
    """

    source = str(text or "").strip()
    if not source:
        return {}

    metrics: dict[str, PerfMetric] = {}
    cursor = 0
    for match in _TOKEN.finditer(source):
        skipped = source[cursor : match.start()]
        if skipped.strip():
            raise ValueError(f"invalid perf_data token near: {skipped.strip()!r}")
        cursor = match.end()
        label = match.group("quoted")
        if label is None:
            label = match.group("bare")
        else:
            label = label.replace("''", "'")
        if not label:
            raise ValueError("perf_data metric has an empty label")
        if label in metrics:
            raise ValueError(f"duplicate perf_data metric: {label}")

        fields = match.group("body").split(";")
        if len(fields) > 5:
            raise ValueError(f"perf_data metric has too many fields: {label}")
        fields.extend([""] * (5 - len(fields)))
        raw_value, warn, crit, minimum, maximum = fields
        value, unit = _value_and_unit(raw_value)
        metrics[label] = PerfMetric(
            name=label,
            value=value,
            unit=unit,
            warn=_number(warn),
            crit=_number(crit),
            minimum=_number(minimum),
            maximum=_number(maximum),
            raw_value=raw_value,
        )
    if source[cursor:].strip():
        raise ValueError(
            f"invalid perf_data token near: {source[cursor:].strip()!r}"
        )
    return metrics
