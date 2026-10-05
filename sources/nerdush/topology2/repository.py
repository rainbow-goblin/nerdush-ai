"""Publish generation-consistent topology2 graphs and native SQL projections."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from .build import build, collect
from .catalogue import load_catalogue
from .livestatus import LivestatusReader, build_reader
from .model import Snapshot

if TYPE_CHECKING:
    from nerdush.config import CheckmkSettings, Topology2QuerySettings

    from .sql import SqlGeneration

logger = logging.getLogger(__name__)
T = TypeVar("T")


class Topology2Unavailable(RuntimeError):
    """A required source failed or no resident graph has been published yet."""


@dataclass(frozen=True, slots=True)
class ResidentGraph:
    """Pin the graph and its capture metadata together for one caller."""

    snapshot: Snapshot
    generation: str
    collected_at: str
    sql: SqlGeneration | None = None


class Topology2Repository:
    """Build once at startup; retain the graph until an explicit successful refresh.

    No request or dump recollects static data. Refresh stages a replacement away
    from callers and swaps one reference only after validation. Consumers pin
    their generation before starting. Live observations are refreshed in bulk and
    transactionally replaced inside the current native generation.
    """

    def __init__(self, reader: LivestatusReader, query_limits: Topology2QuerySettings | None = None,
                 *, live_enabled: bool = True) -> None:
        self.reader = reader
        self.query_limits = query_limits
        self.live_enabled = live_enabled
        self._resident: ResidentGraph | None = None
        self._lock = asyncio.Lock()

    @property
    def ready(self) -> bool:
        """Report actual publication rather than mere container construction."""
        return self._resident is not None

    @property
    def snapshot(self) -> Snapshot:
        """Return the same resident graph immediately, with no source queries."""
        return self.capture().snapshot

    def capture(self) -> ResidentGraph:
        """Pin one consistent resident generation for a query or dump."""
        resident = self._resident
        if resident is None:
            raise Topology2Unavailable("topology2 has not completed its startup collection")
        return resident

    async def initialize(self) -> ResidentGraph:
        """Await startup collection once, including concurrent initialization callers."""
        async with self._lock:
            if self._resident is not None:
                return self._resident
            return await self._publish()

    async def refresh(self) -> ResidentGraph:
        """Explicitly replace static data; a failed attempt leaves the resident graph intact."""
        async with self._lock:
            return await self._publish()

    async def refresh_live(self) -> int:
        """Refresh the current generation's native Live tables as one transaction."""
        scheduled = self.capture()
        scheduled_live_updated = scheduled.sql.live_updated if scheduled.sql else None
        async with self._lock:
            resident = self.capture()
            if resident.sql is None or not self.live_enabled or not self.query_limits:
                return 0
            # Perform the proactive refresh unless another operation published
            # newer Live data while this job waited. This preserves refresh-ahead
            # behavior without rebuilding the generation that static refresh just
            # prewarmed.
            force = (
                resident is scheduled
                and resident.sql.live_updated == scheduled_live_updated
            )
            return await resident.sql._ensure_live(self.query_limits, force=force)

    def resolve_reference(self, selector: str) -> list[str]:
        """Resolve only published topology2 identities and its own indexes."""
        snapshot = self.snapshot
        key = selector.strip().casefold()
        matches = {asset for asset, host in snapshot.hosts.items()
                   if key in {asset.casefold(), host.name.casefold(), *(a.casefold() for a in host.aliases)}}
        for index in (snapshot.by_name, snapshot.by_ip, snapshot.by_mac, snapshot.by_serial):
            for reference, assets in index.items():
                if reference.casefold() == key:
                    matches.update(asset for asset in assets if asset in snapshot.hosts)
        return sorted(matches)

    async def resolve_host_identity(self, selector: str) -> dict[str, Any]:
        """Resolve source locators from the current resident generation only."""
        if not self.ready:
            return {"status": "unavailable", "error": "topology2_unavailable"}
        resident = self.capture()
        assets = self.resolve_reference(selector)
        if len(assets) != 1:
            # Logical monitoring objects may be queried through Checkmk, but
            # must never be treated as connectable physical inventory hosts.
            targets = [target for name, target in resident.snapshot.monitoring_targets.items()
                       if name.casefold() == selector.strip().casefold()]
            if not assets and len(targets) == 1:
                target = targets[0]
                return {"status": "verified", "canonical_name": target.name,
                        "locators": {"checkmk_host": target.name},
                        "generation": resident.generation}
            return {"status": "ambiguous" if assets else "not_found",
                    "error": "host_identity_ambiguous" if assets else "host_identity_not_found",
                    "asset_ids": assets}
        host = resident.snapshot.hosts[assets[0]]
        return {"status": "verified", "canonical_name": host.name,
                "platform_family": host.platform, "asset_id": host.asset,
                "identity": {"aliases": list(host.aliases),
                             "product_uuid": host.hardware.server.product_uuid if host.hardware.server else "",
                             "ipv4": sorted(ip for ip, members in resident.snapshot.by_ip.items()
                                            if host.asset in members and ":" not in ip)},
                "locators": {"inventory_host": host.name, "checkmk_host": host.name,
                             "address": host.checkmk_address or host.reported_checkmk_address or ""},
                "generation": resident.generation}

    async def is_known_host_reference(self, selector: str) -> bool:
        return self.ready and len(self.resolve_reference(selector)) == 1

    async def find_host_references(self, text: str) -> dict[str, Any]:
        """Provide exact source spans to NLP without another identity repository."""
        if not self.ready:
            return {"status": "unavailable", "references": [], "authoritative_host_count": 0}
        snapshot = self.snapshot
        names = set(snapshot.hosts)
        names.update(host.name for host in snapshot.hosts.values())
        names.update(alias for host in snapshot.hosts.values() for alias in host.aliases)
        for index in (snapshot.by_name, snapshot.by_ip, snapshot.by_mac, snapshot.by_serial):
            names.update(index)
        references, occupied = [], set()
        for name in sorted(names, key=len, reverse=True):
            if not name:
                continue
            for match in re.finditer(
                r"(?<![\w.:-])" + re.escape(name) + r"(?![\w.:-])",
                text,
                re.IGNORECASE,
            ):
                positions = set(range(match.start(), match.end()))
                if positions & occupied:
                    continue
                assets = self.resolve_reference(match.group())
                if not assets:
                    continue
                occupied.update(positions)
                references.append({"status": "unique" if len(assets) == 1 else "ambiguous",
                    "start": match.start(), "end": match.end(), "text": match.group(),
                    "normalized_reference": name, "reference_type": "name", "asset_ids": assets,
                    "canonical_names": [snapshot.hosts[asset].name for asset in assets]})
        return {"status": "matched" if references else "not_found", "references": sorted(references, key=lambda r: r["start"]),
                "generation": self.capture().generation, "authoritative_host_count": len(snapshot.hosts)}

    async def _publish(self) -> ResidentGraph:
        """Collect, build off the event loop, validate, and atomically publish one graph."""
        started = perf_counter()
        previous = self._resident
        logger.info(
            "TOPOLOGY2 resident collection started previous_generation=%s",
            previous.generation if previous else "none",
        )
        try:
            raw = await collect(self.reader)
            failed = [name for name in raw.required_queries if name in raw.failures]
            if failed:
                raise Topology2Unavailable(f"required topology2 sources failed: {', '.join(failed)}")
            snapshot = await asyncio.to_thread(build, raw, catalogue=self.reader.catalogue)
            if not snapshot.hosts and not snapshot.monitoring_targets:
                raise Topology2Unavailable("topology2 collection returned no monitoring objects")
            generation = f"topology2-{uuid4().hex}"
            collected_at = datetime.now(UTC).isoformat()
            projection = None
            if self.query_limits is not None:
                from .sql import SqlGeneration

                projection = await asyncio.to_thread(
                    SqlGeneration,
                    snapshot,
                    self.reader,
                    self.query_limits,
                    refresh_coordinator=self._lock,
                )
                if self.live_enabled and self.query_limits.live_ttl_seconds > 0:
                    # initialize()/refresh() already owns the repository-wide
                    # coordinator, so use the lock-free internal entry point.
                    await projection._ensure_live(self.query_limits, force=True)
            resident = ResidentGraph(snapshot, generation, collected_at, projection)
            self._resident = resident
            logger.info(
                "TOPOLOGY2 resident ready generation=%s collected_at=%s hosts=%s monitoring_targets=%s "
                "services=%s source_failures=%s component_unmatched=%s elapsed_s=%.3f",
                resident.generation, resident.collected_at, len(snapshot.hosts), len(snapshot.monitoring_targets),
                sum(len(h.services) for h in snapshot.hosts.values())
                + sum(len(h.checks) for h in snapshot.monitoring_targets.values()),
                len(snapshot.source_failures), len(snapshot.component_report.gaps), perf_counter() - started,
            )
            return resident
        except BaseException:
            logger.exception(
                "TOPOLOGY2 resident collection failed retained_generation=%s elapsed_s=%.3f",
                previous.generation if previous else "none", perf_counter() - started,
            )
            raise
        finally:
            # The resident objects are the retained data. Do not also retain the
            # large raw inventory response in the collection-pass reader cache.
            self.reader.forget()

    async def request(self, consumer: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run a compatibility consumer against the pinned Python graph."""
        snapshot = self.capture().snapshot
        return await snapshot.request(self.reader, consumer, *args, **kwargs)

    def close(self) -> None:
        """Release the current native generation after request processing stops."""
        if self._resident is not None and self._resident.sql is not None:
            self._resident.sql.close()


def build_repository(settings: CheckmkSettings, query_limits: Topology2QuerySettings | None = None,
                     *, live_enabled: bool = True) -> Topology2Repository:
    """Load declarations once and reuse the existing socket, timeout and concurrency settings."""
    catalogue = load_catalogue(Path(__file__).resolve().parents[2] / "topology_spec/queries.yml")
    return Topology2Repository(build_reader(
        settings.livestatus_socket, catalogue, timeout_seconds=settings.query_timeout_seconds,
        max_concurrent=settings.max_concurrent_queries,
    ), query_limits, live_enabled=live_enabled)
