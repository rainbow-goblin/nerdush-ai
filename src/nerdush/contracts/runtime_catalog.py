"""Full immutable catalog metadata and its Stage 2 planning projection."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import model_validator

from .base import FrozenValue, digest
from .catalog import CapabilityDescriptor, RuntimeCatalogSnapshot
from .catalog_resources import CapabilityResources, CatalogBuildPolicy


def planning_snapshot(resources: tuple[CapabilityResources, ...], policy: CatalogBuildPolicy) -> RuntimeCatalogSnapshot:
    material = {"compiler": "nerdush-catalog-compiler/v1", "policy": policy.model_dump(mode="json"),
                "resources": [r.model_dump(mode="json") for r in resources]}
    linguistic = {"revision": policy.linguistic_revision, "grammar_schema": policy.grammar_schema,
                  "languages": policy.required_languages,
                  "resources": [{name: [v.model_dump(mode="json") for v in getattr(r, name)]
                                 for name in ("schemas", "actions", "data_types", "data_paths", "freshness", "datasets")}
                                for r in resources]}
    return RuntimeCatalogSnapshot(
        revision=digest(material), nlp_catalog_digest=digest(linguistic),
        capabilities=tuple(CapabilityDescriptor(
            capability_id=r.capability_id, revision=r.revision, engines=r.engines,
            tool_ids=tuple(t.tool_id for t in r.tools), action_ids=tuple(a.action_id for a in r.actions),
            data_paths=tuple(p.path_id for p in r.data_paths), schema_refs=tuple(s.schema_ref for s in r.schemas),
            function_ids=tuple(f.function_id for f in r.functions),
            knowledge_sources=tuple(k.collection_id for k in r.rag_collections),
            mutating_tools=tuple(t.tool_id for t in r.tools if t.effect == "mutate"),
        ) for r in resources),
    )


class RuntimeCatalogManifest(FrozenValue):
    schema_id: Literal["nerdush.runtime-catalog/v2"] = "nerdush.runtime-catalog/v2"
    compiler: Literal["nerdush-catalog-compiler/v1"] = "nerdush-catalog-compiler/v1"
    policy: CatalogBuildPolicy
    resources: tuple[CapabilityResources, ...]
    summary: RuntimeCatalogSnapshot

    @model_validator(mode="after")
    def coherent_projection(self) -> Self:
        if not self.resources:
            raise ValueError("runtime catalog must not be empty")
        if self.summary != planning_snapshot(self.resources, self.policy):
            raise ValueError("planning projection does not match full catalog metadata")
        return self
