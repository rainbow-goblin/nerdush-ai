"""Compile schema.yml into nested dataclasses without evaluating YAML as code.

The schema owns fields, aliases, defaults and mutability. Collection algorithms
receive ordinary slotted objects; dataclasses.replace and existing object queries
therefore work with generated and recursively nested records alike.
"""

from __future__ import annotations

import json
import keyword
import re
from copy import deepcopy
from dataclasses import MISSING, field, fields, is_dataclass, make_dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from types import UnionType
from typing import Any, Union, get_args, get_origin

from .record_behaviors import (HostLiveProperties, ServiceLiveProperties,
                               ComponentLiveProperties, CpuInventoryProperties, SnapshotOperations)
from .metrics import ComponentObservation, PerformanceProperties
from .schema import Declaration, SchemaError, load_declaration
from .field_references import ReferenceFields, alias_paths

_SCALARS = {name: str for name in (
    "str", "text", "enum", "mac", "ipv4", "ipv6", "cidr", "ip",
    "ip_network", "path", "url", "iso8601",
)} | {"int": int, "float": float, "decimal": Decimal, "bool": bool, "any": Any}
_BEHAVIORS = {"host_live": HostLiveProperties, "service_live": ServiceLiveProperties,
              "component_live": ComponentLiveProperties, "cpu_inventory": CpuInventoryProperties, "snapshot": SnapshotOperations,
              "performance": PerformanceProperties, "component_observation": ComponentObservation}


class RecordError(ValueError):
    """A mapping cannot be represented by its declared generated class."""


class ClassFactory:
    """One immutable class registry for a schema's record construction policy."""

    def __init__(self, kinds: dict[str, dict]) -> None:
        """Create class shells, then bind resolved annotations and write paths."""
        self.kinds = kinds
        self.storage_links = []
        self.storage_owners = {}
        self.classes: dict[str, type] = {}
        self.branch_types: dict[str, type] = {}
        self.keyed_branches: set[str] = set()
        for name, kind in kinds.items():
            if not name.isidentifier() or keyword.iskeyword(name) or name in _SCALARS:
                raise SchemaError(f"invalid class identifier {name!r}")
            policy = kind.get("construction", {})
            if not isinstance(policy, dict) or set(policy) - {
                "mutable", "keyword_only", "behavior", "collection", "item_type",
            }:
                raise SchemaError(f"{name}: invalid construction policy")
            if any(type(policy[key]) is not bool for key in ("mutable", "keyword_only") if key in policy):
                raise SchemaError(f"{name}: construction switches must be booleans")
            if "collection" in policy:
                if policy["collection"] != "set" or kind["fields"] or policy.get("item_type") not in _SCALARS:
                    raise SchemaError(f"{name}: invalid collection construction")
                continue
            behavior = policy.get("behavior")
            if behavior and behavior not in _BEHAVIORS:
                raise SchemaError(f"{name}: unknown construction behavior {behavior!r}")
            runtime = kind.get("runtime_fields", {})
            if not isinstance(runtime, dict) or set(runtime).intersection(kind["fields"]):
                raise SchemaError(f"{name}: runtime fields must be separate from graph fields")
            specs = {**kind["fields"], **runtime}
            declared, aliases = [], {}
            for key, spec in specs.items():
                attribute = spec.get("python_name", key)
                if not isinstance(attribute, str) or not attribute.isidentifier() or keyword.iskeyword(attribute):
                    raise SchemaError(f"{name}.{key}: invalid Python field name")
                if attribute in aliases.values():
                    raise SchemaError(f"{name}.{key}: duplicate Python field name")
                aliases[key] = attribute
                default = self._default(spec)
                if 'constructor_keyword_only' in spec:
                    default.kw_only = spec['constructor_keyword_only']
                declared.append((attribute, Any, default))
            storage = kind.get("storage_aliases", {}).get("fields", {})
            field_groups = {
                key: (tuple(tuple(p.split('.')[:-1]) for p in alias_paths(path)),
                      alias_paths(path)[0].split('.')[-1] if isinstance(path, list) else None)
                for key, path in storage.items()}
            groups = tuple(dict.fromkeys(field_groups.values()))
            bases = ((ReferenceFields,) if storage else ()) + ((_BEHAVIORS[behavior],) if behavior else ())
            cls = make_dataclass(
                name, declared, bases=bases,
                namespace={"__module__": "nerdush.topology2.records",
                           "__doc__": kind.get("description", ""),
                           "_ALIASES": {k: v for k, v in aliases.items() if k != v},
                           "_FACTORY": self, "__post_init__": self._post_init,
                           "_STORAGE_GROUPS": groups,
                           "_STORAGE_ALIASES": {
                               aliases[key]: (1 << index, (groups.index(field_groups[key]), alias_paths(path)[0].split('.')[-1]))
                               for index, (key, path) in enumerate(storage.items())},
                           **({"__getstate__": ReferenceFields.__getstate__,
                               "__setstate__": ReferenceFields.__setstate__} if storage else {})},
                frozen=not policy.get("mutable", False), slots=True,
                kw_only=policy.get("keyword_only", True),
            )
            self.classes[name] = cls
        # Resolve references only after every class exists, including Dataset
        # referring to itself and maps whose item type is declared later.
        for name, cls in self.classes.items():
            kind = kinds[name]
            specs = {**kind["fields"], **kind.get("runtime_fields", {})}
            hints = {}
            for key, spec in specs.items():
                attribute = spec.get("python_name", key)
                annotation = self.annotation(spec)
                hints[attribute] = annotation
                cls.__dataclass_fields__[attribute].type = annotation
            cls.__annotations__ = hints
            cls.__init__.__annotations__.update(hints)
        if "sources" in kinds["Host"]["fields"]:
            original_init = self.classes["Host"].__init__
            def host_init(record, *args, extensions=None, **kwargs):
                """Accept legacy raw captures without creating independent storage."""
                original_init(record, *args, **kwargs)
                if extensions:
                    for source, raw in extensions.items():
                        canonical = "check_mk" if source == "checkmk" else source
                        record.sources[canonical] = self.classes["SourceEvidence"](raw=raw)
                    record._extensions = None
            host_init.__annotations__ = original_init.__annotations__
            self.classes["Host"].__init__ = host_init
        self._branches("Host")

    def _default(self, spec: dict):
        """Allocate each collection/container separately for each instance."""
        if spec.get("construct") and (spec["type"] not in self.kinds or "default" in spec):
            raise SchemaError("constructed fields need a record type and no literal default")
        for key in ("construct", "constructor_required", "constructor_keyword_only", "mutable_list", "pair_keys"):
            if key in spec and type(spec[key]) is not bool:
                raise SchemaError(f"construction field {key} must be boolean")
        if spec.get("construct"):
            target = spec["type"]
            return field(default_factory=lambda: self.classes[target]())
        if "default" in spec:
            value = spec["default"]
            return field(default_factory=lambda: deepcopy(value))
        declared = spec["type"]
        if declared.startswith("map["):
            return field(default_factory=dict)
        if declared.startswith("list["):
            return field(default_factory=list if spec.get("mutable_list") else tuple)
        if spec.get("constructor_required", spec.get("required", False)):
            return field(default=MISSING)
        return field(default=None)

    def annotation(self, spec: dict) -> Any:
        """Translate the restricted schema type grammar into actual type objects."""
        declared = spec["type"]
        item = re.fullmatch(r"(list|map)\[(?:str -> )?([A-Za-z_0-9]+)\]", declared)
        if item:
            target = self._type(item[2])
            if item[1] == "map":
                return dict[tuple[str, str] if spec.get("pair_keys") else str, target]
            return list[target] if spec.get("mutable_list") else tuple[target, ...]
        target = self._type(declared)
        return (target if spec.get("construct") or spec.get("constructor_required", spec.get("required", False))
                or target is Any else target | None)

    def _type(self, name: str) -> Any:
        """Resolve a known scalar or record; never import a YAML-selected symbol."""
        policy = self.kinds.get(name, {}).get("construction", {})
        if policy.get("collection") == "set":
            item_type = _SCALARS[policy["item_type"]]
            return set[item_type]
        if name in _SCALARS:
            return _SCALARS[name]
        try:
            return self.classes[name]
        except KeyError as exc:
            raise SchemaError(f"unknown construction type {name!r}") from exc

    @staticmethod
    def _post_init(record) -> None:
        """Preserve schema-declared relational checks for constructed records."""
        if isinstance(record, ReferenceFields):
            object.__setattr__(record, "_storage_target", None)
            object.__setattr__(record, "_storage_mask", 0)
        factory = type(record)._FACTORY
        kind = factory.kinds[type(record).__name__]
        aliases = getattr(type(record), "_ALIASES", {})
        for group in kind.get("require_one_of", []):
            if not any(getattr(record, aliases.get(name, name)) for name in group):
                raise RecordError(f"{type(record).__name__}: one of {sorted(group)} is required")
        for name, selector in kind.get("typed_fields", {}).items():
            from .schema import _is_scalar_ok
            scalar = selector["types"].get(getattr(record, selector["by"]))
            value = getattr(record, aliases.get(name, name))
            if scalar is None or not _is_scalar_ok(scalar, value):
                raise RecordError(f"{type(record).__name__}.{name}: invalid typed value")

    def field_at(self, path: str, root: str = "Host") -> tuple[str, dict]:
        """Resolve an arbitrary declared object path without a Python owner table."""
        owner = root
        parts = [part for part in path.split(".") if part and part != "*"]
        for index, part in enumerate(parts):
            spec = self.kinds.get(owner, {}).get("fields", {}).get(part)
            if spec is None:
                raise RecordError(f"{path}: {owner} does not declare {part}")
            if index == len(parts) - 1:
                return owner, spec
            target = re.fullmatch(r"(?:list|map)\[(?:str -> )?([A-Za-z_0-9]+)\]", spec["type"])
            owner = target[1] if target else spec["type"]
        raise RecordError("empty branch path")

    def _branches(self, owner: str, prefix: str = "", ancestors: tuple = ()) -> None:
        """Derive record write paths from fields, stopping at keyed/list records."""
        if owner in ancestors or owner not in self.kinds:
            return
        for name, spec in self.kinds[owner]["fields"].items():
            declared = spec["type"]
            collection = re.fullmatch(r"(list|map)\[(?:str -> )?([A-Za-z_0-9]+)\]", declared)
            target = collection[2] if collection else declared
            if target not in self.classes:
                continue
            path = f"{prefix}.{name}".lstrip(".")
            self.branch_types[path] = self.classes[target]
            if collection and collection[1] == "map":
                self.keyed_branches.add(path)
            if not collection:
                self._branches(target, path, (*ancestors, owner))

    def branch(self, path: str, value: Any) -> Any:
        """Construct a branch using its schema field, including maps and lists."""
        if path not in self.branch_types:
            raise RecordError(f"{path} is not a declared record branch")
        _, spec = self.field_at(path)
        return convert(self.annotation(spec), value, "Host", path)


@lru_cache(maxsize=16)
def _compile(kinds_json: str, aliases_json: str = "{}", links_json: str = "[]") -> ClassFactory:
    """Share classes across separately loaded identical declarations."""
    factory = ClassFactory(json.loads(kinds_json))
    factory.query_aliases = json.loads(aliases_json)
    factory.storage_links = json.loads(links_json)
    for rule in factory.storage_links:
        _, spec = factory.field_at(rule["owners"], root="Snapshot")
        owner = spec["type"].removeprefix("map[str -> ").removesuffix("]")
        factory.storage_owners.setdefault(owner, []).append(rule)
    return factory


def factory_for(declaration: Declaration) -> ClassFactory:
    """Attach the registry once to its parsed declaration for hot merge paths."""
    factory = getattr(declaration, "record_factory", None)
    if factory is None:
        factory = _compile(json.dumps(declaration.kinds), json.dumps(getattr(declaration, "query_aliases", {})),
                           json.dumps(getattr(declaration, "storage_links", [])))
        declaration.record_factory = factory
    return factory


@lru_cache(maxsize=1)
def default_declaration() -> Declaration:
    """Load the single shipped schema without importing collectors or Live."""
    return load_declaration(Path(__file__).resolve().parents[2] / "YAML/schema.yml")


def from_mapping(cls: type, value: Any) -> Any:
    """Convert a mapping recursively with resolved schema-generated annotations."""
    if isinstance(value, cls):
        return value
    if not isinstance(value, dict):
        raise RecordError(f"{cls.__name__}: expected a mapping, got {type(value).__name__}")
    from .field_references import expand_aliases
    expanded = expand_aliases(cls, value)
    portable = expanded is not value
    value = expanded
    aliases = getattr(cls, "_ALIASES", {})
    arguments = {}
    for key, item in value.items():
        name = aliases.get(key, key)
        annotation = cls.__annotations__.get(name)
        if annotation is None:
            raise RecordError(f"{cls.__name__}: field {key!r} is not declared")
        arguments[name] = convert(annotation, item, cls.__name__, name)
    try:
        result = cls(**arguments)
        if portable:
            from .field_references import compact_owner
            result = compact_owner(result, cls._FACTORY.storage_owners.get(cls.__name__, ()))
        return result
    except TypeError as exc:
        raise RecordError(f"{cls.__name__}: {exc}") from exc


def convert(annotation: Any, value: Any, owner: str, name: str) -> Any:
    """Build nested records and collections, preserving exact scalar types."""
    origin, arguments = get_origin(annotation), get_args(annotation)
    if origin in (Union, UnionType):
        for candidate in arguments:
            try:
                return convert(candidate, value, owner, name)
            except RecordError:
                pass
    elif annotation is type(None) and value is None:
        return None
    elif is_dataclass(annotation):
        return from_mapping(annotation, value)
    elif origin is dict and isinstance(value, dict):
        return {convert(arguments[0], key, owner, name): convert(arguments[1], item, owner, name)
                for key, item in value.items()}
    elif origin in (tuple, list, set) and isinstance(value, (tuple, list, set)):
        return origin(convert(arguments[0], item, owner, name) for item in value)
    elif annotation is Any or annotation in (str, int, float, bool, Decimal) and type(value) is annotation:
        return value
    raise RecordError(f"{owner}.{name}: expected {annotation}, got {type(value).__name__}")


def to_mapping(value: Any, declaration: Declaration | None = None, *, compact: bool = False) -> Any:
    """Serialize filled schema fields; runtime side tables never become records."""
    if compact:
        from .field_references import compact_mapping
        return compact_mapping(value, declaration or default_declaration())
    if is_dataclass(value) and not isinstance(value, type):
        declaration = declaration or default_declaration()
        aliases = {v: k for k, v in getattr(type(value), "_ALIASES", {}).items()}
        specs = declaration.kinds.get(type(value).__name__, {}).get("fields", {})
        out = {}
        for item in fields(value):
            name = aliases.get(item.name, item.name)
            if name not in specs:
                continue
            content = getattr(value, item.name)
            if content is None or content in ((), {}, []) and not specs[name].get("required"):
                continue
            out[name] = to_mapping(content, declaration)
        return out
    if isinstance(value, dict):
        return {str(key): to_mapping(item, declaration) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_mapping(item, declaration) for item in (sorted(value) if isinstance(value, set) else value)]
    return value
