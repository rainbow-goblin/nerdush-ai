"""Request-local, read-only monitoring properties on the typed topology objects.

A synchronous consumer runs in a worker while its lazy properties submit named
Livestatus queries to the application's event loop. No coroutine escapes through
a property, no network work blocks that loop, and no live value enters a static
snapshot or survives the end of its request.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
from collections.abc import Callable
from concurrent.futures import Future, TimeoutError
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Lock
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from .livestatus import LivestatusError

if TYPE_CHECKING:
    from .livestatus import LivestatusReader
    from .model import Snapshot

logger = logging.getLogger(__name__)
T = TypeVar("T")


class LiveContextRequired(RuntimeError):
    """A live property was accessed outside Snapshot.request()."""


class LiveUnavailable(LivestatusError):
    """The current request could not obtain a usable observation."""


@dataclass(frozen=True, slots=True, kw_only=True)
class HostLive:
    """One freshly observed host row; missing fields remain None, including state."""

    observed_at: str
    state: int | None = None
    plugin_output: str | None = None
    last_check: float | None = None
    next_check: float | None = None
    last_state_change: float | None = None
    acknowledged: int | None = None
    scheduled_downtime_depth: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ServiceLive(HostLive):
    """One fresh service result with its complete, unparsed text and perfdata."""

    hard_state: int | None = None
    long_plugin_output: str | None = None
    perf_data: str | None = None


_CONTEXT: ContextVar[_Request | None] = ContextVar("topology2_live_request", default=None)


def current_request() -> _Request:
    """Reject context-free reads rather than returning stale or fabricated values."""

    context = _CONTEXT.get()
    if context is None or context.closed:
        raise LiveContextRequired("live properties require await snapshot.request(reader, consumer)")
    return context


def _property(name: str) -> property:
    """Delegate ordinary field access to the object's request-local live record."""

    def read(owner: Any) -> Any:
        """Resolve the live branch lazily and return a plain typed field."""
        return getattr(owner.live, name)

    return property(read, doc=f"Current Checkmk {name}, collected on demand within this request.")


class HostLiveProperties:
    """Common properties for identified hosts and monitoring-only targets."""

    __slots__ = ()

    @property
    def live(self) -> HostLive:
        """Collect this host only when a monitoring property is requested."""
        return current_request().host(self.name)

    state = _property("state")
    plugin_output = _property("plugin_output")
    last_check = _property("last_check")
    next_check = _property("next_check")
    last_state_change = _property("last_state_change")
    acknowledged = _property("acknowledged")
    scheduled_downtime_depth = _property("scheduled_downtime_depth")


class ServiceLiveProperties:
    """Lazy service properties without transport handles on persisted records."""

    __slots__ = ()

    @property
    def live(self) -> ServiceLive:
        """Resolve the explicitly bound Checkmk host/service pair on demand."""
        if not self.checkmk_host_name or not self.checkmk_description:
            raise LiveUnavailable("service has no Checkmk host/description binding")
        return current_request().service(self.checkmk_host_name, self.checkmk_description)

    state = _property("state")
    hard_state = _property("hard_state")
    plugin_output = _property("plugin_output")
    long_plugin_output = _property("long_plugin_output")
    perf_data = _property("perf_data")
    last_check = _property("last_check")
    next_check = _property("next_check")
    last_state_change = _property("last_state_change")
    acknowledged = _property("acknowledged")
    scheduled_downtime_depth = _property("scheduled_downtime_depth")


def _decode(cls: type[T], row: dict[str, Any]) -> T:
    """Validate each advertised live field, preserving empty strings and zeros."""

    values: dict[str, Any] = {"observed_at": datetime.now(UTC).isoformat()}
    for name in ("state", "hard_state", "acknowledged", "scheduled_downtime_depth"):
        if name not in row:
            continue
        value = row[name]
        if type(value) is not int or value < 0 or (name in {"state", "hard_state"} and value > (2 if cls is HostLive else 3)):
            raise LiveUnavailable(f"invalid live field {name}")
        values[name] = value
    for name in ("last_check", "next_check", "last_state_change"):
        if name in row:
            value = row[name]
            if type(value) not in {int, float} or value < 0 or not math.isfinite(value):
                raise LiveUnavailable(f"invalid live field {name}")
            values[name] = float(value)
    for name in ("plugin_output", "long_plugin_output", "perf_data"):
        if name in row:
            if not isinstance(row[name], str):
                raise LiveUnavailable(f"invalid live field {name}")
            values[name] = row[name]
    return cls(**values)


@dataclass(slots=True)
class _Request:
    """Own observations, failures and in-flight reads for one consumer invocation."""

    reader: LivestatusReader
    loop: asyncio.AbstractEventLoop
    request_id: str = field(default_factory=lambda: uuid4().hex[:12])
    cache: dict[tuple[str, str], HostLive | ServiceLive | Exception] = field(default_factory=dict)
    pending: set[Future] = field(default_factory=set)
    lock: Lock = field(default_factory=Lock)
    closed: bool = False

    def _read(self, host: str, service: str = "") -> HostLive | ServiceLive:
        """Read each requested branch once; bypass the reader's collection cache."""
        if self.closed:
            raise LiveContextRequired("live request is closed")
        key = (host, service)
        cached = self.cache.get(key)
        if isinstance(cached, Exception):
            raise cached
        if cached is not None:
            logger.debug("TOPOLOGY2 live cache hit request_id=%s scope=%s", self.request_id,
                         "service" if service else "host")
            return cached
        logger.info("TOPOLOGY2 live collect started request_id=%s scope=%s", self.request_id,
                    "service" if service else "host")
        arguments = {"name": host, **({"service": service} if service else {})}
        future = asyncio.run_coroutine_threadsafe(
            self.reader.run("service_live" if service else "host_live", fresh=True, **arguments), self.loop,
        )
        with self.lock:
            if self.closed:
                future.cancel()
                raise LiveContextRequired("live request is closed")
            self.pending.add(future)
        try:
            try:
                rows = future.result(timeout=self.reader.timeout_seconds + 1)
            except TimeoutError as exc:
                future.cancel()
                raise LiveUnavailable("live request exceeded its deadline") from exc
            if len(rows) != 1:
                raise LiveUnavailable("live query did not return exactly one matching object")
            row = rows[0]
            if row.get("name" if not service else "host_name") != host or (
                service and row.get("description") != service
            ):
                raise LiveUnavailable("live query returned a different host or service")
            result = _decode(ServiceLive if service else HostLive, row)
            self.cache[key] = result
            logger.info("TOPOLOGY2 live collect completed request_id=%s scope=%s", self.request_id,
                        "service" if service else "host")
            return result
        except Exception as exc:
            self.cache[key] = exc
            logger.warning("TOPOLOGY2 live collect failed request_id=%s error_type=%s",
                           self.request_id, type(exc).__name__)
            raise
        finally:
            with self.lock:
                self.pending.discard(future)

    def host(self, name: str) -> HostLive:
        """Resolve the host-status branch of this request."""
        return self._read(name)

    def service(self, name: str, description: str) -> ServiceLive:
        """Resolve a particular service-status branch of this request."""
        return self._read(name, description)

    def close(self) -> None:
        """Stop in-flight reads and prevent inherited contexts from outliving a request."""
        with self.lock:
            self.closed = True
            for future in self.pending:
                future.cancel()
        self.cache.clear()


async def request(snapshot: Snapshot, reader: LivestatusReader,
                  consumer: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a regular function against static and lazy live properties together.

    The function must be synchronous: asyncio.to_thread keeps its normal property
    reads off the event loop. The reader still executes on that loop and retains
    its existing connection semaphore, timeout and named-query validation.
    """
    if inspect.iscoroutinefunction(consumer):
        raise TypeError("a topology2 request consumer must be a synchronous function")
    context = _Request(reader, asyncio.get_running_loop())

    def invoke() -> T:
        """Install an isolated live context and restore it even if the consumer fails."""
        token = _CONTEXT.set(context)
        try:
            result = consumer(snapshot, *args, **kwargs)
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise TypeError("a topology2 request consumer must return a plain value")
            return result
        finally:
            _CONTEXT.reset(token)

    try:
        return await asyncio.to_thread(invoke)
    finally:
        context.close()
