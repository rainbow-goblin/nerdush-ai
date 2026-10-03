"""Exact, typed monitoring observations; none of these values live in a snapshot."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

_TOKEN = re.compile(r"(?:'((?:[^']|'')*)'|([^\s=]+))=([^\s]*)")
_VALUE = re.compile(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(.*)$")


@dataclass(frozen=True, slots=True)
class Threshold:
    """Nagios acceptable interval, including inverted and unbounded ranges."""

    raw: str
    lower: Decimal | None
    upper: Decimal | None
    inverted: bool = False


@dataclass(frozen=True, slots=True)
class Metric:
    name: str
    value: Decimal | None
    unit: str
    warning: Threshold | None
    critical: Threshold | None
    minimum: Decimal | None
    maximum: Decimal | None
    raw: str
    issues: tuple[str, ...] = ()


def _number(value: str) -> Decimal | None:
    if not value:
        return None
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError("non-finite numeric value")
    return result


def _threshold(value: str) -> Threshold | None:
    if not value:
        return None
    raw = value
    inverted = value.startswith("@")
    value = value.removeprefix("@")
    if ":" in value:
        lower, upper = value.split(":", 1)
        start = None if lower == "~" else _number(lower or "0")
        end = _number(upper)
    else:
        start, end = Decimal(0), _number(value)
    if start is not None and end is not None and start > end:
        raise ValueError("threshold lower bound exceeds upper bound")
    return Threshold(raw, start, end, inverted)


class MetricSet(Mapping[str, Metric]):
    """Keep every occurrence and refuse to select silently between duplicate labels."""

    __slots__ = ("_by_name", "issues", "observations", "raw")

    def __init__(self, raw: str, observations: tuple[Metric, ...], issues: tuple[str, ...]) -> None:
        self.raw, self.observations, self.issues = raw, observations, issues
        self._by_name: dict[str, list[Metric]] = {}
        for metric in observations:
            self._by_name.setdefault(metric.name, []).append(metric)

    def __getitem__(self, name: str) -> Metric:
        values = self._by_name[name]
        if len(values) != 1:
            raise ValueError(f"ambiguous metric {name!r}: {len(values)} occurrences")
        return values[0]

    def __iter__(self) -> Iterator[str]:
        return iter(self._by_name)

    def __len__(self) -> int:
        return len(self._by_name)


def parse_metrics(raw: str) -> MetricSet:
    """Parse the original string, retaining invalid fragments and exact decimal digits."""
    metrics, issues = [], []
    position = 0
    for match in _TOKEN.finditer(raw):
        if raw[position:match.start()].strip():
            issues.append(f"unparsed fragment: {raw[position:match.start()]}")
        position = match.end()
        name = (match[1] if match[1] is not None else match[2]).replace("''", "'")
        fields = match[3].split(";")
        token = fields[0]
        local = []
        value, unit = None, ""
        if token != "U":
            numeric = _VALUE.fullmatch(token)
            if numeric:
                try:
                    value, unit = _number(numeric[1]), numeric[2]
                except (ValueError, InvalidOperation):
                    local.append("invalid numeric value")
            else:
                local.append("invalid numeric value")
        else:
            local.append("source reports unknown value")
        parsed: list[Any] = []
        for index in range(1, 5):
            text = fields[index] if index < len(fields) else ""
            try:
                parsed.append(_threshold(text) if index < 3 else _number(text))
            except (ValueError, InvalidOperation):
                local.append(f"invalid threshold/bound {index}: {text}")
                parsed.append(None)
        if len(fields) > 5:
            local.append("extra performance fields")
        metrics.append(Metric(name, value, unit, *parsed, match[0], tuple(local)))
    if raw[position:].strip():
        issues.append(f"unparsed fragment: {raw[position:]}")
    return MetricSet(raw, tuple(metrics), tuple(issues))


class PerformanceProperties:
    """Generated service observations expose a typed view of their declared payload."""

    __slots__ = ()

    @property
    def metrics(self) -> MetricSet:
        return parse_metrics(self.perf_data)


@dataclass(frozen=True, slots=True, kw_only=True)
class LiveSource:
    host_name: str
    description: str
    check_command: str
    observation: Any


@dataclass(frozen=True, slots=True, kw_only=True)
class SensorReading:
    """A reported sensor status; a textual 'ok' does not imply a numeric reading."""

    name: str
    status: str
    text: str
    source_service: str


class ComponentObservation:
    """Retain each source's metric namespace, status and original text."""

    __slots__ = ()

    @property
    def metrics(self) -> dict[str, MetricSet]:
        return {source.description: source.observation.metrics for source in self.sources}
