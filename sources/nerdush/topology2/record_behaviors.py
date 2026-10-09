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

    @property
    def extensions(self):
        """Compatibility view; published evidence lives only under sources.raw."""
        if not hasattr(type(self), "_extensions"):
            return {}
        if self._extensions is not None and (self._extensions or not self.sources):
            return self._extensions
        return {("checkmk" if source == "check_mk" else source): evidence.raw
                for source, evidence in self.sources.items() if evidence.raw is not None}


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

    @property
    def inventory_observations(self):
        """Return staging state while building, then a derived source view."""
        if self._inventory_observations is not None:
            return self._inventory_observations
        from .source_views import observations
        return observations(self)

    @inventory_observations.setter
    def inventory_observations(self, value):
        """Keep build-time compatibility without retaining published duplicates."""
        self._inventory_observations = value

    @property
    def inventory_origins(self):
        """Return staging state while building, then a derived source view."""
        if self._inventory_origins is not None:
            return self._inventory_origins
        from .source_views import origins
        return origins(self)

    @inventory_origins.setter
    def inventory_origins(self, value):
        """Keep build-time compatibility without retaining published duplicates."""
        self._inventory_origins = value

    @property
    def inventory_lldp(self):
        """Return staging state while building, then a derived source view."""
        if self._inventory_lldp is not None:
            return self._inventory_lldp
        from .source_views import lldp
        return lldp(self)

    @inventory_lldp.setter
    def inventory_lldp(self, value):
        """Keep build-time compatibility without retaining published duplicates."""
        self._inventory_lldp = value

    @property
    def inventory_report(self):
        """Return staging state while building, then a derived source view."""
        if self._inventory_report is not None:
            return self._inventory_report
        from .source_views import report
        return report(self)

    @inventory_report.setter
    def inventory_report(self, value):
        """Keep build-time compatibility without retaining published duplicates."""
        self._inventory_report = value
