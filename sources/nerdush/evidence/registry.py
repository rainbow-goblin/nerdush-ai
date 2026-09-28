"""Versioned evidence-path declarations and deterministic extractors."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from nerdush.checkmk.perfdata import PerfMetric, parse_perf_data

from .records import Status


@dataclass(frozen=True, slots=True)
class Extraction:
    status: Status
    value: Any = None
    unit: str | None = None
    reason: str = ""
    source_value: Any = None
    unmapped: tuple[dict[str, Any], ...] = ()


Extractor = Callable[[Any, tuple[str, ...], str], Extraction]


@dataclass(frozen=True, slots=True)
class PathSpec:
    pattern: str
    value_type: str
    unit: str | None
    applicability: str
    freshness_seconds: int
    source: str
    section: str
    normalizer: str
    extractor: str
    priority: tuple[str, ...]
    remedy_tool: str


@dataclass(frozen=True, slots=True)
class BoundPath:
    path: str
    spec: PathSpec
    instances: tuple[str, ...]


Normalizer = Callable[
    [Any, tuple[BoundPath, ...]],
    tuple[Any, tuple[dict[str, Any], ...]],
]


# Produce rows for this module's workflow.
def _rows(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [dict(item) for item in value if isinstance(item, Mapping)]
    if not isinstance(value, Mapping):
        return []
    if value.get("format") == "table-v1":
        columns = [str(item) for item in value.get("columns", [])]
        result: list[dict[str, Any]] = []
        for row in value.get("rows", []):
            if isinstance(row, list):
                result.append(dict(zip(columns, row)))
        return result
    return []


# Normalize identity.
def normalize_identity(
    payload: Any,
    paths: tuple[BoundPath, ...],
) -> tuple[Any, tuple[dict[str, Any], ...]]:
    return payload, ()


# Normalize checkmk perf data.
def normalize_checkmk_perf_data(
    payload: Any,
    paths: tuple[BoundPath, ...],
) -> tuple[Any, tuple[dict[str, Any], ...]]:
    if not isinstance(payload, Mapping):
        return payload, ()
    requested_services = {
        item.instances[0].casefold() for item in paths if item.instances
    }
    parse_every_service = not requested_services
    services: list[dict[str, Any]] = []
    unmapped: list[dict[str, Any]] = []
    for row in _rows(payload.get("services")):
        item = dict(row)
        service = str(item.get("description") or "")
        if parse_every_service or service.casefold() in requested_services:
            perf_data = item.get("perf_data")
            if isinstance(perf_data, str) and perf_data.strip():
                try:
                    item["_parsed_perf_data"] = parse_perf_data(perf_data)
                except ValueError as exc:
                    item["_perf_data_error"] = str(exc)
                    unmapped.append({"service": service, "detail": str(exc)})
        services.append(item)
    normalized = dict(payload)
    normalized["services"] = services
    return normalized, tuple(unmapped)


# Produce service for this module's workflow.
def _service(payload: Any, name: str) -> dict[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    expected = name.casefold()
    return next(
        (
            row
            for row in _rows(payload.get("services"))
            if str(row.get("description", "")).casefold() == expected
        ),
        None,
    )


# Extract host state.
def extract_host_state(
    payload: Any, instances: tuple[str, ...], field: str
) -> Extraction:
    if not isinstance(payload, Mapping) or not payload.get("found"):
        return Extraction(Status.SOURCE_FAILED, reason="host_not_found")
    host = payload.get("host")
    if not isinstance(host, Mapping):
        return Extraction(Status.UNMAPPED, reason="host_record_unmapped")
    value = host.get("state_name") if field == "state" else host.get(field)
    if value is None:
        return Extraction(Status.UNMAPPED, reason=f"host_field_unmapped:{field}")
    return Extraction(Status.PRESENT, value=value, source_value=value)


# Extract service field.
def extract_service_field(
    payload: Any, instances: tuple[str, ...], field: str
) -> Extraction:
    row = _service(payload, instances[0])
    if row is None:
        return Extraction(Status.NOT_APPLICABLE, reason="service_not_monitored")
    if field not in row:
        return Extraction(Status.UNMAPPED, reason=f"service_field_unmapped:{field}")
    value = row[field]
    return Extraction(Status.PRESENT, value=value, source_value=value)


_UNIT_ALIASES = {
    "%": ("percent", 1.0),
    "B": ("bytes", 1.0),
    "KB": ("bytes", 1000.0),
    "MB": ("bytes", 1000.0**2),
    "GB": ("bytes", 1000.0**3),
    "TB": ("bytes", 1000.0**4),
    "s": ("seconds", 1.0),
    "ms": ("seconds", 0.001),
    "us": ("seconds", 0.000001),
    "c": ("celsius", 1.0),
}

_IMPLIED_UNITS = {
    "mem_used_percent": "percent",
    "mem_available": "bytes",
    "mem_total": "bytes",
    "swap_total": "bytes",
    "swap_free": "bytes",
    "swap_cached": "bytes",
    "hardware_corrupted": "bytes",
}


# Produce canonical metric for this module's workflow.
def _canonical_metric(metric: PerfMetric) -> tuple[float | None, str | None]:
    if metric.unit in _UNIT_ALIASES:
        unit, factor = _UNIT_ALIASES[metric.unit]
        return (
            metric.value * factor if metric.value is not None else None,
            unit,
        )
    return metric.value, metric.unit or _IMPLIED_UNITS.get(metric.name)


# Extract service metric.
def extract_service_metric(
    payload: Any, instances: tuple[str, ...], field: str
) -> Extraction:
    service_name, metric_name = instances
    row = _service(payload, service_name)
    if row is None:
        return Extraction(Status.NOT_APPLICABLE, reason="service_not_monitored")
    perf_data = row.get("perf_data")
    if not isinstance(perf_data, str) or not perf_data.strip():
        return Extraction(Status.NOT_APPLICABLE, reason="service_has_no_perf_data")
    parse_error = row.get("_perf_data_error")
    if parse_error:
        return Extraction(
            Status.UNMAPPED,
            reason="perf_data_parse_failed",
            unmapped=({"service": service_name, "detail": str(parse_error)},),
        )
    metrics = row.get("_parsed_perf_data")
    if not isinstance(metrics, dict):
        return Extraction(Status.UNMAPPED, reason="perf_data_not_normalized")
    metric = metrics.get(metric_name)
    if metric is None:
        return Extraction(Status.NOT_APPLICABLE, reason="metric_not_reported")
    value, unit = _canonical_metric(metric)
    if value is None:
        return Extraction(
            Status.UNMAPPED,
            value=None,
            unit=unit,
            reason="metric_value_unknown",
            source_value=metric.raw_value,
        )
    selected = {
        "value": value,
        "warn": metric.warn,
        "crit": metric.crit,
        "minimum": metric.minimum,
        "maximum": metric.maximum,
    }
    if field not in selected:
        return Extraction(Status.UNMAPPED, reason=f"metric_field_unmapped:{field}")
    field_value = selected[field]
    if field_value is None and field != "value":
        return Extraction(Status.NOT_APPLICABLE, reason=f"metric_{field}_not_declared")
    return Extraction(
        Status.PRESENT,
        value=field_value,
        unit=unit,
        source_value=metric.raw_value,
    )


# Produce percent metric for this module's workflow.
def _percent_metric(row: Mapping[str, Any], preferred: tuple[str, ...]) -> float | None:
    metrics = row.get("_parsed_perf_data")
    if not isinstance(metrics, Mapping):
        return None
    ordered = [metrics.get(name) for name in preferred]
    ordered.extend(metric for name, metric in metrics.items() if name not in preferred)
    for metric in ordered:
        if not isinstance(metric, PerfMetric):
            continue
        value, unit = _canonical_metric(metric)
        if value is not None and unit == "percent" and 0 <= value <= 100:
            return float(value)
    return None


def extract_resource_summary(
    payload: Any, instances: tuple[str, ...], field: str
) -> Extraction:
    """Project comparable CPU, RAM, storage and GPU facts from all services."""

    if not isinstance(payload, Mapping):
        return Extraction(Status.SOURCE_FAILED, reason="host_context_unavailable")
    rows = _rows(payload.get("services"))
    cpu: dict[str, Any] = {"status": "not_applicable"}
    memory: dict[str, Any] = {"status": "not_applicable"}
    filesystems: list[dict[str, Any]] = []
    gpus: list[dict[str, Any]] = []
    for row in rows:
        description = str(row.get("description") or "").strip()
        lowered = description.casefold()
        if "cpu" in lowered and any(
            marker in lowered for marker in ("util", "usage", "load")
        ):
            value = _percent_metric(row, ("util", "cpu_utilization", "used"))
            if value is not None:
                cpu = {
                    "status": "present",
                    "used_percent": value,
                    "service": description,
                }
        if lowered == "memory" or (
            any(marker in lowered for marker in ("memory usage", "memory used", "ram"))
            and "swap" not in lowered
        ):
            value = _percent_metric(row, ("mem_used_percent", "used", "util"))
            if value is not None:
                memory = {
                    "status": "present",
                    "used_percent": value,
                    "service": description,
                }
        if lowered.startswith(("filesystem ", "nfs ")):
            value = _percent_metric(row, ("fs_used", "used", "util"))
            if value is not None:
                filesystems.append(
                    {
                        "mount": description.split(" ", 1)[1].strip(),
                        "used_percent": value,
                        "service": description,
                    }
                )
        if any(marker in lowered for marker in ("gpu", "nvidia", "accelerator")):
            metrics = row.get("_parsed_perf_data")
            projected = {}
            if isinstance(metrics, Mapping):
                for name, metric in metrics.items():
                    if isinstance(metric, PerfMetric):
                        value, unit = _canonical_metric(metric)
                        if value is not None:
                            projected[str(name)] = {"value": value, "unit": unit}
            gpus.append(
                {
                    "service": description,
                    "state": row.get("state_name") or row.get("state"),
                    "metrics": projected,
                }
            )
    value = {
        "cpu": cpu,
        "memory": memory,
        "storage": (
            {
                "status": "present",
                "filesystems": sorted(
                    filesystems,
                    key=lambda item: (-item["used_percent"], item["mount"]),
                ),
            }
            if filesystems
            else {"status": "not_applicable", "filesystems": []}
        ),
        "gpu": (
            {
                "status": "present",
                "devices": sorted(gpus, key=lambda item: item["service"]),
            }
            if gpus
            else {"status": "not_applicable", "devices": []}
        ),
    }
    if all(value[name]["status"] == "not_applicable" for name in value):
        return Extraction(
            Status.NOT_APPLICABLE, value=value, reason="resource_services_not_monitored"
        )
    return Extraction(Status.PRESENT, value=value, source_value="checkmk_host_context")


HANDLERS: dict[str, Extractor] = {
    "extract_host_state": extract_host_state,
    "extract_service_field": extract_service_field,
    "extract_service_metric": extract_service_metric,
    "extract_resource_summary": extract_resource_summary,
}

NORMALIZERS: dict[str, Normalizer] = {
    "identity": normalize_identity,
    "checkmk_host_context": normalize_identity,
    "parse_perf_data": normalize_checkmk_perf_data,
}

PATHS: tuple[PathSpec, ...] = (
    PathSpec(
        pattern="checkmk.host.state",
        value_type="string",
        unit=None,
        applicability="checkmk_livestatus",
        freshness_seconds=300,
        source="checkmk_livestatus",
        section="host_services",
        normalizer="identity",
        extractor="extract_host_state",
        priority=("checkmk_livestatus",),
        remedy_tool="get_host_context",
    ),
    PathSpec(
        pattern="checkmk.resources.summary",
        value_type="object",
        unit=None,
        applicability="resource_services_monitored",
        freshness_seconds=300,
        source="checkmk_livestatus",
        section="host_services",
        normalizer="parse_perf_data",
        extractor="extract_resource_summary",
        priority=("checkmk_livestatus",),
        remedy_tool="get_host_context",
    ),
    PathSpec(
        pattern="checkmk.services[*].state",
        value_type="string",
        unit=None,
        applicability="service_monitored",
        freshness_seconds=300,
        source="checkmk_livestatus",
        section="host_services",
        normalizer="checkmk_host_context",
        extractor="extract_service_field",
        priority=("checkmk_livestatus",),
        remedy_tool="get_host_context",
    ),
    PathSpec(
        pattern="checkmk.services[*].plugin_output",
        value_type="string",
        unit=None,
        applicability="service_monitored",
        freshness_seconds=300,
        source="checkmk_livestatus",
        section="host_services",
        normalizer="checkmk_host_context",
        extractor="extract_service_field",
        priority=("checkmk_livestatus",),
        remedy_tool="get_host_context",
    ),
    PathSpec(
        pattern="checkmk.services[*].metrics[*].value",
        value_type="number",
        unit="source",
        applicability="service_metric_reported",
        freshness_seconds=300,
        source="checkmk_livestatus",
        section="host_services",
        normalizer="parse_perf_data",
        extractor="extract_service_metric",
        priority=("checkmk_livestatus",),
        remedy_tool="get_host_context",
    ),
)


# Produce pattern regex for this module's workflow.
def _pattern_regex(pattern: str) -> re.Pattern[str]:
    escaped = re.escape(pattern).replace(r"\[\*\]", r"\[([^\]]+)\]")
    return re.compile(f"^{escaped}$")


class PathRegistry:
    VERSION = 1

    # Initialize PathRegistry from the supplied settings and collaborators.
    def __init__(self, paths: Iterable[PathSpec] = PATHS) -> None:
        self._paths = tuple(paths)
        self._compiled = tuple(
            (spec, _pattern_regex(spec.pattern)) for spec in self._paths
        )
        unknown = sorted(
            {spec.extractor for spec in self._paths if spec.extractor not in HANDLERS}
        )
        if unknown:
            raise ValueError(f"unknown evidence extractors: {', '.join(unknown)}")
        unknown_normalizers = sorted(
            {
                spec.normalizer
                for spec in self._paths
                if spec.normalizer not in NORMALIZERS
            }
        )
        if unknown_normalizers:
            raise ValueError(
                "unknown evidence normalizers: " + ", ".join(unknown_normalizers)
            )

    # Bind the requested value.
    def bind(self, path: str) -> BoundPath:
        for spec, pattern in self._compiled:
            match = pattern.fullmatch(path)
            if match is not None:
                return BoundPath(path=path, spec=spec, instances=match.groups())
        raise ValueError(f"unsupported evidence path: {path}")

    # Produce describe for this module's workflow.
    def describe(self) -> list[dict[str, Any]]:
        return [
            {
                "pattern": spec.pattern,
                "type": spec.value_type,
                "unit": spec.unit,
                "source": spec.source,
                "section": spec.section,
                "freshness_seconds": spec.freshness_seconds,
                "remedy_tool": spec.remedy_tool,
            }
            for spec in self._paths
        ]
