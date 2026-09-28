"""Grouped, symmetric resolution of registered evidence paths."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime

from .records import Leaf, Projection, Remedy, SourceResult, Status
from .registry import HANDLERS, NORMALIZERS, BoundPath, PathRegistry

logger = logging.getLogger(__name__)

SourceFetcher = Callable[[str, str, str], Awaitable[SourceResult]]


# Produce epoch for this module's workflow.
def _epoch(value: str) -> float | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, TypeError, ValueError):
        return None


class EvidenceResolver:
    # Initialize EvidenceResolver from the supplied settings and collaborators.
    def __init__(
        self,
        fetch: SourceFetcher,
        *,
        registry: PathRegistry | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        self.fetch = fetch
        self.registry = registry or PathRegistry()
        self.now = now or (lambda: datetime.now(tz=UTC).timestamp())

    # Resolve the requested value.
    async def resolve(
        self,
        paths: Iterable[str],
        targets: Iterable[str],
    ) -> Projection:
        requested_paths = tuple(dict.fromkeys(str(item).strip() for item in paths if str(item).strip()))
        requested_targets = tuple(
            dict.fromkeys(str(item).strip() for item in targets if str(item).strip())
        )
        if not requested_paths:
            raise ValueError("at least one evidence path is required")
        if not requested_targets:
            raise ValueError("at least one evidence target is required")

        # Validate every path before the first source access.
        bound = tuple(self.registry.bind(path) for path in requested_paths)
        groups = tuple(
            dict.fromkeys((item.spec.source, item.spec.section) for item in bound)
        )
        fetched_values = await asyncio.gather(
            *(
                self.fetch(source, section, target)
                for target in requested_targets
                for source, section in groups
            )
        )
        fetched = {
            (target, source, section): result
            for (target, (source, section)), result in zip(
                (
                    (target, group)
                    for target in requested_targets
                    for group in groups
                ),
                fetched_values,
            )
        }

        projection = Projection(targets=requested_targets, paths=requested_paths)
        normalized: dict[tuple[str, str, str, str], SourceResult] = {}
        for target in requested_targets:
            projection.records[target] = {}
            projection.unmapped[target] = []
            for item in bound:
                normalization_key = (
                    target,
                    item.spec.source,
                    item.spec.section,
                    item.spec.normalizer,
                )
                source = normalized.get(normalization_key)
                if source is None:
                    raw_source = fetched[
                        (target, item.spec.source, item.spec.section)
                    ]
                    matching_paths = tuple(
                        candidate
                        for candidate in bound
                        if candidate.spec.source == item.spec.source
                        and candidate.spec.section == item.spec.section
                        and candidate.spec.normalizer == item.spec.normalizer
                    )
                    payload, quarantined = NORMALIZERS[item.spec.normalizer](
                        raw_source.payload,
                        matching_paths,
                    )
                    source = SourceResult(
                        source=raw_source.source,
                        section=raw_source.section,
                        payload=payload,
                        provenance=raw_source.provenance,
                        error=raw_source.error,
                    )
                    normalized[normalization_key] = source
                    projection.unmapped[target].extend(
                        {
                            "normalizer": item.spec.normalizer,
                            "source": item.spec.source,
                            **entry,
                        }
                        for entry in quarantined
                    )
                leaf = self._leaf(target, item, source)
                projection.records[target][item.path] = leaf
                if leaf.status == Status.UNMAPPED:
                    projection.unmapped[target].append(
                        {"path": item.path, "reason": leaf.reason}
                    )
                    logger.warning(
                        "EVIDENCE_UNMAPPED_PATH target=%s path=%s reason=%s",
                        target,
                        item.path,
                        leaf.reason,
                    )
        return projection

    # Produce leaf for this module's workflow.
    def _leaf(self, target: str, item: BoundPath, source: SourceResult) -> Leaf:
        remedy = Remedy(
            tool=item.spec.remedy_tool,
            arguments={"host": target},
            blocked_by=source.error,
        )
        if source.error:
            return Leaf(
                path=item.path,
                target=target,
                status=Status.SOURCE_FAILED,
                reason=source.error,
                provenance=source.provenance,
                remedy=remedy,
            )
        if isinstance(source.payload, dict):
            coverage = source.payload.get("coverage")
            if (
                isinstance(coverage, dict)
                and coverage.get("reason") == "model_result_budget"
            ):
                return Leaf(
                    path=item.path,
                    target=target,
                    status=Status.TRUNCATED,
                    reason="source_payload_truncated",
                    provenance=source.provenance,
                    remedy=remedy,
                )

        extraction = HANDLERS[item.spec.extractor](
            source.payload,
            item.instances,
            item.path.rsplit(".", 1)[-1],
        )
        status = extraction.status
        reason = extraction.reason
        if (
            status == Status.NOT_APPLICABLE
            and reason == "service_not_monitored"
            and isinstance(source.payload, dict)
            and source.payload.get("services_truncated") is True
        ):
            status = Status.TRUNCATED
            reason = "service_not_found_in_truncated_source"
        if status == Status.PRESENT and source.provenance:
            observed = _epoch(source.provenance[0].observed_at)
            if observed is not None and self.now() - observed > item.spec.freshness_seconds:
                status = Status.STALE
                reason = "freshness_tolerance_exceeded"
        no_remedy = status in {
            Status.PRESENT,
            Status.STALE,
            Status.NOT_APPLICABLE,
            Status.ABSENT_BY_STATE,
        }
        return Leaf(
            path=item.path,
            target=target,
            status=status,
            value=extraction.value,
            unit=extraction.unit,
            reason=reason,
            provenance=source.provenance,
            remedy=None if no_remedy else remedy,
            source_value=extraction.source_value,
        )
