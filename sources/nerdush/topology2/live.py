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
from collections.abc import Callable
from concurrent.futures import Future, TimeoutError
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from .catalogue import default_catalogue
from .components import ComponentBinding, bind_components, observe_component
from .livestatus import LivestatusError
from .metrics import LiveSource

if TYPE_CHECKING:
    from .livestatus import LivestatusReader
    from .model import Snapshot

logger = logging.getLogger(__name__)
T = TypeVar("T")


class LiveContextRequired(RuntimeError):
    """A live property was accessed outside Snapshot.request()."""


class LiveUnavailable(LivestatusError):
    """The current request could not obtain a usable observation."""


# Observation shapes are generated from schema.yml and named by queries.yml.
# Export the generated classes for compatibility without duplicating fields here.
globals().update({cls.__name__: cls for cls in (
    *default_catalogue().classes.values(), *default_catalogue().component_classes.values(),
)})

_CONTEXT: ContextVar[_Request | None] = ContextVar("topology2_live_request", default=None)


def current_request() -> _Request:
    """Reject context-free reads rather than returning stale or fabricated values."""
    context = _CONTEXT.get()
    if context is None or context.closed:
        raise LiveContextRequired("live properties require await snapshot.request(reader, consumer)")
    return context


class LiveProperties:
    """Expose declared live attributes through the same ordinary property access."""

    __slots__ = ()

    @property
    def live(self) -> Any:
        """Resolve the owner's YAML-bound observation in this same access."""
        return current_request().read(self)

    def __getattr__(self, name: str) -> Any:
        """Handle only declared live properties; all other missing names stay absent."""
        context = _CONTEXT.get()
        catalogue = context.reader.catalogue if context is not None else default_catalogue()
        if not catalogue.exposed(self, name):
            raise AttributeError(name)
        return getattr(self.live, name)


class HostLiveProperties(LiveProperties):
    """Compatibility mixin for host records; bindings are wholly declarative."""

    __slots__ = ()

    @property
    def metrics(self):
        """Return the host check's typed measurements, including ping metrics."""
        return self.live.metrics


class ServiceLiveProperties(LiveProperties):
    """Compatibility mixin for service/check records; no query names live here."""

    __slots__ = ()

    @property
    def metrics(self):
        """Collect and return the typed performance metrics in this same access."""
        return self.live.metrics


class ComponentLiveProperties(LiveProperties):
    """Use request-owned parent links for nested hardware and storage objects."""

    __slots__ = ()

    @property
    def metrics(self):
        return self.live.metrics


@dataclass(slots=True)
class _Request:
    """Own observations, failures and in-flight reads for one consumer invocation."""

    reader: LivestatusReader
    loop: asyncio.AbstractEventLoop
    request_id: str = field(default_factory=lambda: uuid4().hex[:12])
    cache: dict[tuple, Any] = field(default_factory=dict)
    pending: set[Future] = field(default_factory=set)
    lock: Lock = field(default_factory=Lock)
    closed: bool = False
    component_bindings: dict[int, ComponentBinding] = field(default_factory=dict)

    def read(self, owner: Any) -> Any:
        """Execute the owner's declared query and validate its schema-defined result."""
        if self.closed:
            raise LiveContextRequired("live request is closed")
        if isinstance(owner, ComponentLiveProperties):
            binding = self.component_bindings.get(id(owner))
            if binding is None:
                raise LiveUnavailable("component is outside this request's snapshot or has no declared binding")
            key = ("component", id(owner))
            cached = self.cache.get(key)
            if isinstance(cached, Exception):
                raise cached
            if cached is not None:
                return cached
            try:
                sources = tuple(LiveSource(host_name=s.checkmk_host_name, description=s.checkmk_description,
                                           check_command=s.check_command or "", observation=self.read(s))
                                for s in binding.services)
                result = observe_component(self.reader.catalogue, binding.name, sources, binding.issues)
                self.cache[key] = result
                return result
            except Exception as exc:
                self.cache[key] = exc
                raise
        binding, spec = self.reader.catalogue.binding(owner)
        arguments = {}
        for name, attribute in spec["owners"][type(owner).__name__].items():
            value = getattr(owner, attribute, None)
            if not isinstance(value, str) or not value:
                raise LiveUnavailable(f"missing live argument binding {attribute}")
            arguments[name] = value
        key = (binding, tuple(sorted(arguments.items())))
        cached = self.cache.get(key)
        if isinstance(cached, Exception):
            raise cached
        if cached is not None:
            logger.debug("TOPOLOGY2 live cache hit request_id=%s binding=%s", self.request_id, binding)
            return cached
        logger.info("TOPOLOGY2 live collect started request_id=%s binding=%s", self.request_id, binding)
        future = asyncio.run_coroutine_threadsafe(
            self.reader.run(spec["query"], fresh=spec["fresh"], **arguments), self.loop,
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
            if len(rows) != spec["rows"]:
                raise LiveUnavailable("live query did not return its declared number of matching objects")
            row = rows[0]
            if any(row.get(column) != arguments[value[1:]] for column, value in spec["identity"].items()):
                raise LiveUnavailable("live query returned a different bound object")
            try:
                result = self.reader.catalogue.decode(binding, row)
            except ValueError as exc:
                raise LiveUnavailable(str(exc)) from exc
            self.cache[key] = result
            logger.info("TOPOLOGY2 live collect completed request_id=%s binding=%s", self.request_id, binding)
            return result
        except Exception as exc:
            self.cache[key] = exc
            logger.warning("TOPOLOGY2 live collect failed request_id=%s binding=%s arguments=%s error_type=%s reason=%s",
                           self.request_id, binding, arguments, type(exc).__name__, exc)
            raise
        finally:
            with self.lock:
                self.pending.discard(future)

    def close(self) -> None:
        """Stop in-flight reads and prevent inherited contexts from outliving a request."""
        with self.lock:
            self.closed = True
            for future in self.pending:
                future.cancel()
        self.cache.clear()
        self.component_bindings.clear()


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
    context.component_bindings = bind_components(snapshot, reader.catalogue)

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
