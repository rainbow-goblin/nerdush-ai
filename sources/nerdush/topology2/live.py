"""Fresh, read-only monitoring properties on the typed topology objects.

A synchronous consumer runs in a worker while its lazy properties submit named
Livestatus queries to the application's event loop. No coroutine escapes through
a property, no network work blocks that loop, and no live result enters a static
snapshot or is reused by a later property access.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Callable
from concurrent.futures import Future, TimeoutError
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from time import perf_counter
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


def _static_attribute(owner: Any, name: str) -> Any:
    """Read trace identity without activating another live property as a logging side effect."""
    try:
        return object.__getattribute__(owner, name)
    except AttributeError:
        return None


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
        return getattr(current_request().read(self, property_name=name), name)


class HostLiveProperties(LiveProperties):
    """Compatibility mixin for host records; bindings are wholly declarative."""

    __slots__ = ()

    @property
    def metrics(self):
        """Return the host check's typed measurements, including ping metrics."""
        return current_request().read(self, property_name="metrics").metrics


class ServiceLiveProperties(LiveProperties):
    """Compatibility mixin for service/check records; no query names live here."""

    __slots__ = ()

    @property
    def metrics(self):
        """Collect and return the typed performance metrics in this same access."""
        return current_request().read(self, property_name="metrics").metrics


class ComponentLiveProperties(LiveProperties):
    """Use request-owned parent links for nested hardware and storage objects."""

    __slots__ = ()

    @property
    def metrics(self):
        return current_request().read(self, property_name="metrics").metrics


@dataclass(slots=True)
class _Request:
    """Track bindings and in-flight reads; every access collects again."""

    reader: LivestatusReader
    loop: asyncio.AbstractEventLoop
    request_id: str = field(default_factory=lambda: uuid4().hex[:12])
    pending: set[Future] = field(default_factory=set)
    lock: Lock = field(default_factory=Lock)
    closed: bool = False
    component_bindings: dict[int, ComponentBinding] = field(default_factory=dict)

    def read(self, owner: Any, *, property_name: str = "live", parent_read_id: str = "") -> Any:
        """Give every property access its own trace and execute a new collection."""
        read_id = uuid4().hex[:12]
        started = perf_counter()
        component = self.component_bindings.get(id(owner))
        identity = ({"host": component.host, "path": component.path, "key": component.key}
                    if component else {"host": _static_attribute(owner, "checkmk_host_name") or _static_attribute(owner, "name"),
                                       "service": _static_attribute(owner, "checkmk_description")})
        identity_text = json.dumps(identity, ensure_ascii=False)
        logger.info("TOPOLOGY2 live read started request_id=%s read_id=%s parent_read_id=%s owner=%s "
                    "property=%s identity=%s fresh=True", self.request_id, read_id, parent_read_id or "none",
                    type(owner).__name__, property_name, identity_text)
        try:
            result = self._read(owner, read_id)
            checks = ([{"host": s.host_name, "service": s.description,
                        **self.reader.catalogue.trace_values(s.observation)}
                       for s in result.sources] if component else [self.reader.catalogue.trace_values(result)])
            logger.info("TOPOLOGY2 live read completed request_id=%s read_id=%s owner=%s property=%s "
                        "identity=%s elapsed_s=%.3f source_checks=%s", self.request_id, read_id,
                        type(owner).__name__, property_name, identity_text, perf_counter() - started,
                        json.dumps(checks, ensure_ascii=False))
            return result
        except Exception as exc:
            logger.warning("TOPOLOGY2 live read failed request_id=%s read_id=%s owner=%s property=%s "
                           "identity=%s elapsed_s=%.3f error_type=%s reason=%s", self.request_id, read_id,
                           type(owner).__name__, property_name, identity_text, perf_counter() - started,
                           type(exc).__name__, exc)
            raise

    def _read(self, owner: Any, read_id: str) -> Any:
        """Execute the owner's declared query and validate its schema-defined result."""
        if self.closed:
            raise LiveContextRequired("live request is closed")
        if isinstance(owner, ComponentLiveProperties):
            binding = self.component_bindings.get(id(owner))
            if binding is None:
                raise LiveUnavailable("component is outside this request's snapshot or has no declared binding")
            sources = tuple(LiveSource(host_name=s.checkmk_host_name, description=s.checkmk_description,
                                       check_command=s.check_command or "",
                                       observation=self.read(s, parent_read_id=read_id))
                            for s in binding.services)
            return observe_component(self.reader.catalogue, binding.name, sources, binding.issues)
        binding, spec = self.reader.catalogue.binding(owner)
        arguments = {}
        for name, attribute in spec["owners"][type(owner).__name__].items():
            value = getattr(owner, attribute, None)
            if not isinstance(value, str) or not value:
                raise LiveUnavailable(f"missing live argument binding {attribute}")
            arguments[name] = value
        future = asyncio.run_coroutine_threadsafe(
            self.reader.run(spec["query"], fresh=True, _read_id=read_id, **arguments), self.loop,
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
            return result
        finally:
            with self.lock:
                self.pending.discard(future)

    def close(self) -> None:
        """Stop in-flight reads and prevent inherited contexts from outliving a request."""
        with self.lock:
            self.closed = True
            for future in self.pending:
                future.cancel()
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
