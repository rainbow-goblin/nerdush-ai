"""A compiled, immutable generation: coherent metadata, indexes and bindings."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from nerdush.contracts.base import FrozenValue, JsonObject
from nerdush.contracts.catalog_resources import CatalogBuildPolicy, CollectorSpec, ToolSpec
from nerdush.contracts.policy import Engine
from nerdush.contracts.runtime_catalog import RuntimeCatalogManifest

from .compiler import RESOURCE_IDS, compile_manifest
from .registration import CapabilityRegistration, HandlerBinding, SchemaBinding


@dataclass(frozen=True, slots=True, init=False)
class RuntimeCatalog:
    manifest: RuntimeCatalogManifest
    _indexes: Mapping
    _schemas: Mapping[str, SchemaBinding]
    _handlers: Mapping[str, HandlerBinding]
    _fingerprint: str

    def __init__(self, registrations: tuple[CapabilityRegistration, ...], policy: CatalogBuildPolicy):
        manifest = compile_manifest(registrations, policy)
        indexes = {category: MappingProxyType({getattr(v, key): v for r in manifest.resources
                                              for v in getattr(r, category)})
                   for category, key in RESOURCE_IDS.items()}
        object.__setattr__(self, "manifest", manifest)
        object.__setattr__(self, "_indexes", MappingProxyType(indexes))
        object.__setattr__(self, "_schemas", MappingProxyType({s.schema_ref: s for r in registrations for s in r.schemas}))
        object.__setattr__(self, "_handlers", MappingProxyType({h.spec.handler_id: h for r in registrations for h in r.handlers}))
        object.__setattr__(self, "_fingerprint", manifest.summary.fingerprint())

    @property
    def fingerprint(self) -> str:
        """Use this same planning snapshot fingerprint at intake and publication."""
        return self._fingerprint

    def lookup(self, category: str, identifier: str) -> FrozenValue:
        try:
            return self._indexes[category][identifier]
        except KeyError:
            raise KeyError(f"catalog resource not found: {category}/{identifier}") from None

    def visible_tools(self, engine: Engine, granted_permissions: frozenset[str]) -> tuple[ToolSpec, ...]:
        if type(granted_permissions) is not frozenset:
            raise TypeError("permissions must be an explicit immutable grant set")
        # Filtering the model surface never deletes internal collectors/indexes.
        return tuple(tool for _, tool in sorted(self._indexes["tools"].items())
                     if tool.model_visible and engine in tool.model_engines
                     and set(tool.permission_ids) <= granted_permissions)

    def validate_payload(self, payload: JsonObject) -> FrozenValue:
        try:
            schema = self._schemas[payload.schema_ref]
        except KeyError:
            raise KeyError(f"unknown payload schema: {payload.schema_ref}") from None
        return schema.validate(payload)

    def collectors_for(self, path_id: str) -> tuple[CollectorSpec, ...]:
        """Derived provider index: extensions need not edit the path's owner."""
        self.lookup("data_paths", path_id)
        return tuple(value for _, value in sorted(self._indexes["collectors"].items())
                     if path_id in value.data_paths)

    def handler(self, handler_id: str) -> HandlerBinding:
        """Trusted executor lookup only; this does not grant invocation permission."""
        try:
            return self._handlers[handler_id]
        except KeyError:
            raise KeyError(f"unknown handler: {handler_id}") from None

    def required_permissions(self, category: str, identifier: str) -> frozenset[str]:
        """Transitive declaration closure, not runtime actor authorization."""
        value = self.lookup(category, identifier)
        if category == "tools":
            result = set(value.permission_ids)
            for child in value.internal_tools:
                result.update(self.required_permissions("tools", child))
            return frozenset(result)
        if category == "collectors":
            return self.required_permissions("tools", value.tool_id)
        if category == "rag_collections":
            return frozenset(value.permission_ids)
        if category == "actions":
            result = set()
            for step in value.steps:
                child_category = {"tool": "tools", "collector": "collectors", "action": "actions"}.get(step.kind)
                if child_category is not None:
                    result.update(self.required_permissions(child_category, step.binding_id))
            return frozenset(result)
        if category == "functions":
            return frozenset()
        raise ValueError(f"resource has no execution permission policy: {category}")
