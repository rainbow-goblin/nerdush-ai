"""Explicit, trusted monorepo registrations; never import code named by data."""

from __future__ import annotations

from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass, is_dataclass
from typing import Any, Callable, get_args, get_origin

from nerdush.contracts.base import FrozenValue, JsonObject
from nerdush.contracts.catalog_resources import CapabilityResources, HandlerSpec, NlpDatasetSpec, SchemaSpec


def _immutable_model(kind: type[FrozenValue], visited: set[type] | None = None) -> None:
    if not isinstance(kind, type) or not issubclass(kind, FrozenValue) or kind is FrozenValue:
        raise ValueError("registered schemas require a concrete FrozenValue model")
    visited = set() if visited is None else visited
    if kind in visited:
        return
    visited.add(kind)
    if any(kind.model_config.get(k) != v for k, v in
           (("frozen", True), ("strict", True), ("extra", "forbid"))):
        raise ValueError("registered models must retain frozen/strict/closed configuration")

    def visit(annotation):
        if annotation is Any or (get_origin(annotation) or annotation) in (list, dict, set, bytearray):
            raise ValueError("registered schema fields must be immutable and typed")
        origin = get_origin(annotation) or annotation
        if isinstance(origin, type):
            if issubclass(origin, (Mapping, Sequence, Set)) and not issubclass(origin, (str, bytes, tuple, frozenset)):
                raise ValueError("registered schema fields must use immutable collections")
            if is_dataclass(origin):
                raise ValueError("nested schema objects must inherit FrozenValue, not dataclass")
        if isinstance(annotation, type) and issubclass(annotation, FrozenValue):
            _immutable_model(annotation, visited)
        elif isinstance(annotation, type) and hasattr(annotation, "model_fields"):
            raise ValueError("nested schema models must inherit FrozenValue")
        else:
            for child in get_args(annotation):
                visit(child)

    for field in kind.model_fields.values():
        visit(field.annotation)


@dataclass(frozen=True, slots=True)
class SchemaBinding:
    schema_ref: str
    model: type[FrozenValue]

    def __post_init__(self):
        _immutable_model(self.model)
        # Validate the identifier and generate, without loading remote schemas.
        self.describe()

    def describe(self) -> SchemaSpec:
        document = self.model.model_json_schema()
        document.update({"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": self.schema_ref})
        return SchemaSpec(schema_ref=self.schema_ref, document=JsonObject.from_value(
            "json-schema/draft-2020-12", document))

    def validate(self, payload: JsonObject) -> FrozenValue:
        if payload.schema_ref != self.schema_ref:
            raise ValueError("payload schema does not match the registered binding")
        # JsonObject already rejects duplicates and non-finite JSON numbers.
        return self.model.model_validate_json(payload.encoded, strict=True)


@dataclass(frozen=True, slots=True)
class HandlerBinding:
    spec: HandlerSpec
    implementation: Callable[..., object]

    def __post_init__(self):
        if not isinstance(self.spec, HandlerSpec) or not callable(self.implementation):
            raise ValueError("handler requires typed metadata and an explicitly supplied callable")


@dataclass(frozen=True, slots=True)
class CapabilityRegistration:
    resources: CapabilityResources
    schemas: tuple[SchemaBinding, ...] = ()
    handlers: tuple[HandlerBinding, ...] = ()

    def __post_init__(self):
        if not isinstance(self.resources, CapabilityResources):
            raise ValueError("capability resources must be typed")
        for values, kind in ((self.schemas, SchemaBinding), (self.handlers, HandlerBinding)):
            if type(values) is not tuple or any(not isinstance(value, kind) for value in values):
                raise ValueError("registration bindings must be immutable typed tuples")

    def declaration(self) -> CapabilityResources:
        schemas = tuple(s.describe() for s in self.schemas)
        handlers = tuple(h.spec for h in self.handlers)
        if self.resources.schemas and self.resources.schemas != schemas:
            raise ValueError("schema declaration differs from its registered implementation")
        if self.resources.handlers and self.resources.handlers != handlers:
            raise ValueError("handler declaration differs from its registered implementation")
        return self.resources.model_copy(update={"schemas": schemas, "handlers": handlers})


def dataset_from_json(text: str) -> NlpDatasetSpec:
    """Load explicit resource content, not files discovered on arbitrary paths."""
    value = JsonObject(schema_ref="nerdush.nlp-dataset/v1", encoded=text)
    return NlpDatasetSpec.model_validate_json(value.encoded, strict=True)


def discover(registrations: tuple[CapabilityRegistration, ...]) -> tuple[CapabilityRegistration, ...]:
    """Discovery is the composition root's explicit tuple; no entry points/globs."""
    if type(registrations) is not tuple or not registrations:
        raise ValueError("startup requires a nonempty explicit tuple of capabilities")
    if any(not isinstance(item, CapabilityRegistration) for item in registrations):
        raise ValueError("unsupported capability registration")
    ids = [item.resources.capability_id for item in registrations]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate capability id")
    return tuple(sorted(registrations, key=lambda item: item.resources.capability_id))
