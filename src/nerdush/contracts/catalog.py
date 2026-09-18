"""Serializable runtime catalog snapshot; descriptors, never Python callables."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import Digest, FrozenValue, Identifier, unique
from .policy import Engine


class CapabilityDescriptor(FrozenValue):
    capability_id: Identifier
    revision: Identifier
    engines: tuple[Engine, ...]
    tool_ids: tuple[Identifier, ...] = ()
    action_ids: tuple[Identifier, ...] = ()
    data_paths: tuple[Identifier, ...] = ()
    schema_refs: tuple[Identifier, ...] = ()
    function_ids: tuple[Identifier, ...] = ()
    knowledge_sources: tuple[Identifier, ...] = ()
    mutating_tools: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def unique_declarations(self) -> Self:
        for name in ("engines", "tool_ids", "action_ids", "data_paths",
                     "schema_refs", "function_ids", "knowledge_sources", "mutating_tools"):
            unique(getattr(self, name), name)
        if not self.engines:
            raise ValueError("capability must declare supported engines")
        if not set(self.mutating_tools) <= set(self.tool_ids):
            raise ValueError("mutating tool must be declared by its capability")
        return self


class RuntimeCatalogSnapshot(FrozenValue):
    schema_id: Literal["nerdush.runtime-catalog/v1"] = "nerdush.runtime-catalog/v1"
    revision: Identifier
    nlp_catalog_digest: Digest
    capabilities: tuple[CapabilityDescriptor, ...] = ()

    @model_validator(mode="after")
    def unique_catalog(self) -> Self:
        unique(tuple(c.capability_id for c in self.capabilities), "capability ids")
        for name in ("tool_ids", "action_ids", "data_paths", "function_ids", "knowledge_sources"):
            unique(tuple(item for c in self.capabilities for item in getattr(c, name)), name)
        return self
