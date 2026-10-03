"""Own one process-resident topology2 graph and its fresh Live reader."""

from __future__ import annotations

import asyncio
import logging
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
    from nerdush.config import CheckmkSettings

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


class Topology2Repository:
    """Build once at startup; retain the graph until an explicit successful refresh.

    No request or dump recollects static data. Refresh stages a replacement away
    from callers and swaps one reference only after validation. Consumers pin
    their generation before starting, while all Live accesses query anew.
    """

    def __init__(self, reader: LivestatusReader) -> None:
        self.reader = reader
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
            resident = ResidentGraph(snapshot, f"topology2-{uuid4().hex}", datetime.now(UTC).isoformat())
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
        """Run a querying function on the resident graph with same-access fresh Live properties."""
        snapshot = self.capture().snapshot
        return await snapshot.request(self.reader, consumer, *args, **kwargs)


def build_repository(settings: CheckmkSettings) -> Topology2Repository:
    """Load declarations once and reuse the existing socket, timeout and concurrency settings."""
    catalogue = load_catalogue(Path(__file__).resolve().parents[2] / "topology2/queries.yml")
    return Topology2Repository(build_reader(
        settings.livestatus_socket, catalogue, timeout_seconds=settings.query_timeout_seconds,
        max_concurrent=settings.max_concurrent_queries,
    ))
