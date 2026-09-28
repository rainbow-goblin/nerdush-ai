"""Evidence projection registry, extraction and symmetry contracts."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from nerdush.evidence import EvidenceRef, EvidenceResolver, PathRegistry, SourceResult


# Set up the test scenario for source.
def _source(target: str, *, observed_at: str = "2026-09-07T11:51:10Z") -> SourceResult:
    values = {"worker4-hpc": (5.58, 0), "worker10-hpc": (6.215185, 0)}
    used, swap = values[target]
    return SourceResult(
        source="checkmk_livestatus",
        section="host_services",
        payload={
            "found": True,
            "host": {"name": target, "state_name": "UP"},
            "services": {
                "format": "table-v1",
                "columns": [
                    "host_name",
                    "description",
                    "state_name",
                    "plugin_output",
                    "perf_data",
                ],
                "rows": [
                    [
                        target,
                        "Memory",
                        "OK",
                        "memory is healthy",
                        f"mem_used_percent={used};;;; swap_total={swap};;;;",
                    ]
                ],
            },
        },
        provenance=(
            EvidenceRef(
                evidence_id="E6" if target == "worker4-hpc" else "E12",
                source="checkmk_livestatus",
                observed_at=observed_at,
                payload_hash=f"hash-{target}",
            ),
        ),
    )


# Regression case: registry rejects unknown path before source access.
def test_registry_rejects_unknown_path_before_source_access() -> None:
    calls: list[tuple[str, str, str]] = []

    # Fetch the requested value.
    async def fetch(source: str, section: str, target: str) -> SourceResult:
        calls.append((source, section, target))
        return _source(target)

    resolver = EvidenceResolver(fetch)
    with pytest.raises(ValueError, match="unsupported evidence path"):
        asyncio.run(resolver.resolve(["checkmk.unknown.value"], ["worker4-hpc"]))
    assert calls == []


# Regression case: multiple paths share one source section fetch per target.
def test_multiple_paths_share_one_source_section_fetch_per_target() -> None:
    calls: list[tuple[str, str, str]] = []

    # Fetch the requested value.
    async def fetch(source: str, section: str, target: str) -> SourceResult:
        calls.append((source, section, target))
        return _source(target)

    resolver = EvidenceResolver(
        fetch, now=lambda: datetime(2026, 9, 7, 11, 52, tzinfo=UTC).timestamp()
    )
    projection = asyncio.run(
        resolver.resolve(
            [
                "checkmk.host.state",
                "checkmk.services[Memory].metrics[mem_used_percent].value",
                "checkmk.services[Memory].metrics[swap_total].value",
            ],
            ["worker4-hpc", "worker10-hpc"],
        )
    )

    assert len(calls) == 2
    result = projection.as_dict()
    assert result["coverage"] == {
        "complete": True,
        "expected_leaves": 6,
        "returned_leaves": 6,
        "symmetric": True,
    }
    for target in result["targets"]:
        assert tuple(result["records"][target]) == tuple(result["paths"])
        assert (
            result["records"][target][
                "checkmk.services[Memory].metrics[swap_total].value"
            ]["value"]
            == 0.0
        )


# Regression case: resource summary projects cpu memory filesystem and gpu.
def test_resource_summary_projects_cpu_memory_filesystem_and_gpu() -> None:
    # Fetch the requested value.
    async def fetch(source: str, section: str, target: str) -> SourceResult:
        return SourceResult(
            source=source,
            section=section,
            payload={
                "found": True,
                "host": {"name": target, "state_name": "UP"},
                "services": [
                    {
                        "description": "CPU utilization",
                        "perf_data": "util=12.5%;80;90;0;100",
                    },
                    {
                        "description": "Memory",
                        "perf_data": "mem_used_percent=43.81%;80;90;0;100",
                    },
                    {
                        "description": "Filesystem /data",
                        "perf_data": "fs_used=72.4%;80;90;0;100",
                    },
                    {
                        "description": "NVIDIA GPU 0",
                        "state_name": "OK",
                        "perf_data": "util=61%;90;95;0;100 temperature=54c;80;90;;",
                    },
                ],
            },
        )

    projection = asyncio.run(
        EvidenceResolver(fetch).resolve(["checkmk.resources.summary"], ["worker4-hpc"])
    ).as_dict()
    leaf = projection["records"]["worker4-hpc"]["checkmk.resources.summary"]

    assert leaf["status"] == "present"
    assert leaf["value"]["cpu"]["used_percent"] == 12.5
    assert leaf["value"]["memory"]["used_percent"] == 43.81
    assert leaf["value"]["storage"]["filesystems"][0]["mount"] == "/data"
    assert leaf["value"]["gpu"]["devices"][0]["metrics"]["util"]["value"] == 61


# Regression case: resource summary marks absent service classes not applicable.
def test_resource_summary_marks_absent_service_classes_not_applicable() -> None:
    # Fetch the requested value.
    async def fetch(source: str, section: str, target: str) -> SourceResult:
        return SourceResult(
            source=source,
            section=section,
            payload={"found": True, "host": {"name": target}, "services": []},
        )

    projection = asyncio.run(
        EvidenceResolver(fetch).resolve(["checkmk.resources.summary"], ["switch01"])
    ).as_dict()

    assert (
        projection["records"]["switch01"]["checkmk.resources.summary"]["status"]
        == "not_applicable"
    )


# Regression case: perf data is normalized once for multiple metric paths.
def test_perf_data_is_normalized_once_for_multiple_metric_paths(monkeypatch) -> None:
    from nerdush.evidence import registry as registry_module

    calls = 0
    parser = registry_module.parse_perf_data

    # Set up the test scenario for tracked.
    def tracked(value: str):
        nonlocal calls
        calls += 1
        return parser(value)

    monkeypatch.setattr(registry_module, "parse_perf_data", tracked)

    # Fetch the requested value.
    async def fetch(source: str, section: str, target: str) -> SourceResult:
        return _source(target)

    resolver = EvidenceResolver(fetch)
    asyncio.run(
        resolver.resolve(
            [
                "checkmk.services[Memory].metrics[mem_used_percent].value",
                "checkmk.services[Memory].metrics[swap_total].value",
            ],
            ["worker4-hpc"],
        )
    )

    assert calls == 1


# Regression case: comparison keeps each targets value and provenance.
def test_comparison_keeps_each_targets_value_and_provenance() -> None:
    # Fetch the requested value.
    async def fetch(source: str, section: str, target: str) -> SourceResult:
        return _source(target)

    resolver = EvidenceResolver(
        fetch, now=lambda: datetime(2026, 9, 7, 11, 52, tzinfo=UTC).timestamp()
    )
    path = "checkmk.services[Memory].metrics[mem_used_percent].value"
    result = asyncio.run(
        resolver.resolve([path], ["worker4-hpc", "worker10-hpc"])
    ).as_dict()

    left = result["records"]["worker4-hpc"][path]
    right = result["records"]["worker10-hpc"][path]
    assert left["value"] == pytest.approx(5.58)
    assert right["value"] == pytest.approx(6.215185)
    assert left["unit"] == right["unit"] == "percent"
    assert left["provenance"][0]["evidence_id"] == "E6"
    assert right["provenance"][0]["evidence_id"] == "E12"


# Regression case: missing service is explicit and symmetric.
def test_missing_service_is_explicit_and_symmetric() -> None:
    # Fetch the requested value.
    async def fetch(source: str, section: str, target: str) -> SourceResult:
        value = _source(target)
        if target == "worker10-hpc":
            value.payload["services"]["rows"] = []
        return value

    resolver = EvidenceResolver(
        fetch, now=lambda: datetime(2026, 9, 7, 11, 52, tzinfo=UTC).timestamp()
    )
    path = "checkmk.services[Memory].metrics[mem_used_percent].value"
    result = asyncio.run(
        resolver.resolve([path], ["worker4-hpc", "worker10-hpc"])
    ).as_dict()

    assert result["records"]["worker4-hpc"][path]["status"] == "present"
    missing = result["records"]["worker10-hpc"][path]
    assert missing["status"] == "not_applicable"
    assert missing["reason"] == "service_not_monitored"
    assert result["coverage"]["symmetric"] is True


# Regression case: missing service in truncated source is not reported as absent.
def test_missing_service_in_truncated_source_is_not_reported_as_absent() -> None:
    # Fetch the requested value.
    async def fetch(source: str, section: str, target: str) -> SourceResult:
        value = _source(target)
        value.payload["services"]["rows"] = []
        value.payload["services_truncated"] = True
        return value

    resolver = EvidenceResolver(fetch)
    path = "checkmk.services[Memory].metrics[mem_used_percent].value"
    leaf = asyncio.run(resolver.resolve([path], ["worker4-hpc"])).as_dict()["records"][
        "worker4-hpc"
    ][path]

    assert leaf["status"] == "truncated"
    assert leaf["reason"] == "service_not_found_in_truncated_source"
    assert leaf["remedy"]["tool"] == "get_host_context"


# Regression case: stale value is retained with provenance.
def test_stale_value_is_retained_with_provenance() -> None:
    # Fetch the requested value.
    async def fetch(source: str, section: str, target: str) -> SourceResult:
        return _source(target, observed_at="2026-09-07T03:33:45Z")

    resolver = EvidenceResolver(
        fetch, now=lambda: datetime(2026, 9, 7, 11, 52, tzinfo=UTC).timestamp()
    )
    path = "checkmk.services[Memory].metrics[mem_used_percent].value"
    leaf = asyncio.run(resolver.resolve([path], ["worker4-hpc"])).as_dict()["records"][
        "worker4-hpc"
    ][path]

    assert leaf["status"] == "stale"
    assert leaf["value"] == pytest.approx(5.58)
    assert leaf["provenance"][0]["evidence_id"] == "E6"


# Regression case: registry describes handlers as versionable data.
def test_registry_describes_handlers_as_versionable_data() -> None:
    descriptions = PathRegistry().describe()

    assert any(
        item["pattern"] == "checkmk.services[*].metrics[*].value"
        for item in descriptions
    )
    assert all(item["source"] and item["section"] for item in descriptions)
