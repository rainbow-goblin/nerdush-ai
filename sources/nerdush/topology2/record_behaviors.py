"""Algorithms attached to schema-generated records; this module declares no fields."""

from typing import Any


class LiveProperties:
    """Resolve virtual observations lazily without a factory/import cycle."""

    __slots__ = ()

    @property
    def live(self) -> Any:
        from .live import current_request
        return current_request().read(self)

    @property
    def metrics(self):
        from .live import current_request
        return current_request().read(self, property_name="metrics").metrics

    def __getattr__(self, name: str) -> Any:
        """Expose only YAML-bound properties through the active request."""
        from .catalogue import default_catalogue
        from .live import _CONTEXT, current_request
        context = _CONTEXT.get()
        catalogue = context.reader.catalogue if context is not None else default_catalogue()
        if not catalogue.exposed(self, name):
            raise AttributeError(name)
        return getattr(current_request().read(self, property_name=name), name)


class HostLiveProperties(LiveProperties):
    """Identify host owners without declaring static graph fields."""

    __slots__ = ()


class ServiceLiveProperties(LiveProperties):
    """Identify source service owners in request-time dispatch."""

    __slots__ = ()


class ComponentLiveProperties(LiveProperties):
    """Select request-owned component bindings rather than source service reads."""

    __slots__ = ()


class SnapshotOperations:
    """Keep graph operations independent of the schema's root fields."""

    __slots__ = ()

    async def request(self, reader, consumer, *args, **kwargs):
        """Evaluate a consumer with request-scoped live observations."""
        from .live import request
        return await request(self, reader, consumer, *args, **kwargs)

    def host_names(self) -> dict[str, str]:
        """Return the current resident name-to-asset mapping."""
        return {host.name: asset for asset, host in self.hosts.items() if host.name}
