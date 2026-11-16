"""Load source declarations and dispatch adapters without a source-name table.

Repository-owned YAML selects implementations in the topology2 adapter module.
Operator policy remains in config.yml; transport code never owns source names.
"""
from __future__ import annotations

import importlib
import re
from copy import copy


def adapter_type(reference):
    """Resolve an explicit adapter symbol from the trusted implementation module."""
    module, separator, name = reference.partition(":") if isinstance(reference, str) else ("", "", "")
    if module != "nerdush.topology2.collector_adapters" or not separator or not name.isidentifier():
        raise ValueError("collector adapter must name a topology2 collector_adapters class")
    implementation = getattr(importlib.import_module(module), name, None)
    if not isinstance(implementation, type) or not callable(getattr(implementation, "acquire", None)):
        raise ValueError(f"unknown collector adapter {name}")
    return implementation


class CollectorRegistry:
    """One YAML-derived set of sources, aliases, applicability and execution phases."""

    def __init__(self, document):
        """Validate source names and adapter capabilities before network execution."""
        self.document = document
        self.sources = document["sources"]
        self.aliases = {}
        for source, spec in self.sources.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]*", source):
                raise ValueError(f"invalid collector name {source!r}")
            for alias in [source, *spec.get("aliases", [])]:
                if alias in self.aliases:
                    raise ValueError(f"duplicate collector alias {alias}")
                self.aliases[alias] = source
            implementation = adapter_type(spec.get("adapter"))
            implementation.validate(spec)
            for probe in spec.get("probes", []):
                if probe.get("protocol") not in {"snmp", "agent", "tcp"} or not probe.get("enabled_setting"):
                    raise ValueError(f"{source}: unknown probe capability")
            if spec.get("phase") not in {"static", "remote", "domain"}:
                raise ValueError(f"{source}: invalid collection phase")
            if spec["phase"] == "domain" and (not isinstance(spec.get("root"), str)
                    or not spec["root"].isidentifier() or spec["root"].startswith("_")):
                raise ValueError(f"{source}: domain collector requires a declared root")
            if any(not isinstance(spec.get(key, []), list) for key in ("methods", "platforms", "requires")):
                raise ValueError(f"{source}: applicability and requirements must be lists")

    def canonical(self, name):
        """Normalize an existing spelling once at the declaration boundary."""
        if name not in self.aliases:
            raise ValueError(f"unknown topology collector {name}")
        return self.aliases[name]

    def configure(self, settings):
        """Validate switches/priorities and isolate disabled source contributions."""
        switches = {}
        for name, enabled in settings.collectors.model_dump().items():
            canonical = self.canonical(name)
            if canonical in switches:
                raise ValueError(f"collector {canonical} configured more than once")
            switches[canonical] = enabled
        priority = [self.canonical(name) for name in settings.enrichment.source_priority]
        if len(priority) != len(set(priority)):
            raise ValueError("collector source_priority contains duplicate aliases")
        enabled = {name for name, flag in switches.items() if flag and self.enabled(name, settings)}
        if not enabled:
            raise ValueError("topology.collectors has no available enabled source")
        if sum(self.sources[name]["phase"] == "static" for name in enabled) > 1:
            raise ValueError("topology supports one enabled static inventory backbone")
        roots = [self.sources[name]["root"] for name in enabled if self.sources[name]["phase"] == "domain"]
        if len(roots) != len(set(roots)):
            raise ValueError("domain collectors require independent canonical roots")
        if enabled - set(priority):
            raise ValueError("source_priority omits enabled collectors: " + ", ".join(sorted(enabled - set(priority))))
        policy = copy(settings.enrichment)
        policy.source_priority = [name for name in priority if name in enabled]
        return policy

    def enabled(self, source, settings):
        """Respect the source switch and any retained operator transport switch."""
        spec = self.sources[source]
        switch = any(flag and self.canonical(name) == source
                     for name, flag in settings.collectors.model_dump().items())
        return switch and all(bool(getattr(settings, name)) for name in spec.get("enabled_settings", []))

    def selected(self, source, target):
        """Evaluate YAML applicability without naming a particular collector."""
        spec = self.sources[source]
        methods = spec.get("methods", [])
        probe = spec.get("available_probe")
        platforms = spec.get("platforms", [])
        applies = not platforms or target.platform == "unknown" or target.platform in platforms
        return applies and (not methods or target.method in methods or
                            bool(probe and target.probes.get(probe, {}).get("available")))

    def phase(self, phase, settings, *, sources=None):
        """Yield configured adapters in declaration order for one execution phase."""
        selected = None
        if sources is not None:
            if isinstance(sources, str):
                raise ValueError("collector source selection must be a sequence")
            selected = {self.canonical(source) for source in sources}
            if any(self.sources[source]["phase"] != phase for source in selected):
                raise ValueError("collector source selection crosses collection phases")
        for source, spec in self.sources.items():
            if (spec["phase"] == phase and (selected is None or source in selected)
                    and self.enabled(source, settings)):
                yield source, spec, adapter_type(spec["adapter"])(source, spec)
