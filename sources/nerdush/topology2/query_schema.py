"""Describe direct topology paths from the authoritative static declaration."""
from __future__ import annotations

import re
from copy import copy, deepcopy

from .query_language import QueryError


def collection_type(declared: str) -> tuple[str, str] | None:
    """Identify collection element types without executing declaration text."""
    if declared == "AssetSet":
        return "list", "str"
    match = re.fullmatch(r"(list|map)\[(?:str -> )?([A-Za-z_0-9]+)\]", declared)
    return (match[1], match[2]) if match else None


class QuerySchema:
    """Keep static paths distinct from socket-backed Live observations."""

    def __init__(self, catalogue):
        """Copy static declarations without adding virtual monitoring aliases."""
        self.declaration = catalogue.declaration
        self.ipv6_enabled = getattr(catalogue.declaration, "ipv6_enabled", True)
        self.kinds = deepcopy(catalogue.declaration.kinds)
        self.scalars = tuple(sorted(getattr(catalogue.declaration, "scalars", ())))
        for owner, aliases in getattr(catalogue.declaration, "query_aliases", {}).items():
            self.kinds[owner]["fields"].update(deepcopy(aliases))
        self.roots = self.kinds["Snapshot"]["fields"]
        self.ancestors = ()
        self.aliases = {}
        self.key_type = "str"
        self.ancestor_keys = ()

    def scoped(self, ancestors=(), aliases=None):
        """Make per-query context without mutating the shared resident catalogue."""
        result = copy(self)
        result.ancestors = tuple(ancestors)
        result.aliases = dict(aliases or {})
        return result

    def traversal(self, path):
        """Return the selected kind and every enclosing declared record kind."""
        kind, ancestors, keys, key_type = "Snapshot", [], [], "str"
        for name in path:
            ancestors.append(kind)
            keys.append(key_type)
            spec = self.kinds.get(kind, {}).get("fields", {}).get(name)
            if spec is None:
                raise QueryError(f"unknown_static_field: {kind}.{name}")
            declared = spec["type"].removesuffix("?")
            collection = collection_type(declared)
            kind = collection[1] if collection else declared
            key_type = "int" if collection and collection[0] == "list" else "str"
        if kind not in self.kinds:
            raise QueryError("GET_requires_record_collection")
        scoped = self.scoped(ancestors)
        scoped.key_type = key_type
        scoped.ancestor_keys = tuple(keys)
        return kind, scoped

    def root_kind(self, path: list[str]) -> str:
        """Validate a collection traversal and return its record type."""
        return self.traversal(path)[0]

    def validate_path(self, kind: str, path: list[str]) -> None:
        """Reject unknown fields independently of the presence of runtime values."""
        self.path_type(kind, path)

    def canonical_traversal(self, path: list[str]) -> list[str]:
        """Resolve aliases across GET collection boundaries before resident lookup."""
        kind, result = "Snapshot", []
        for name in path:
            spec = self.kinds.get(kind, {}).get("fields", {}).get(name)
            if spec is None:
                raise QueryError(f"unknown_static_field: {kind}.{name}")
            result.append(spec.get("alias_of", name))
            declared = spec["type"].removesuffix("?")
            collection = collection_type(declared)
            kind = collection[1] if collection else declared
        return result

    def canonical_path(self, kind: str, path: list[str]) -> list[str]:
        """Resolve explicit owner-scoped aliases; never infer meaning from spelling."""
        result = []
        for index, name in enumerate(path):
            # Type discovery is not a data operand. DependencySchema records
            # only the final canonical path during the ordinary validation.
            owner = QuerySchema.path_type(self, kind, path[:index]) if index else kind
            spec = self.kinds.get(owner, {}).get("fields", {}).get(name, {})
            result.append(spec.get("alias_of", name))
        return result

    def path_type(self, kind: str, path: list[str]) -> str:
        """Resolve field types, owner aliases and parent keys before reading data."""
        path = list(path)
        ancestors = list(self.ancestors)
        keys, key_type = list(self.ancestor_keys), self.key_type
        if path and path[0] == "value" and "value" not in self.kinds.get(kind, {}).get("fields", {}):
            path = path[1:]
        if (path and path[0] == "host" and "host" not in self.kinds.get(kind, {}).get("fields", {})
                and "Host" in self.kinds):
            kind = next((k for k in reversed(ancestors + [kind]) if k in {"Host", "MonitoringTarget"}), "Host")
            path = path[1:]
        elif path and path[0] == "parent":
            while path and path[0] == "parent":
                if not ancestors:
                    raise QueryError("parent_context_unavailable")
                kind, path = ancestors.pop(), path[1:]
                key_type = keys.pop() if keys else "str"
        elif path and path[0] in {k.lower() for k in ancestors if k != "Snapshot"}:
            alias = path.pop(0)
            index = next(i for i in reversed(range(len(ancestors))) if ancestors[i].lower() == alias)
            kind = ancestors[index]
            key_type = keys[index] if index < len(keys) else "str"
        if path == ["key"] and "key" not in self.kinds.get(kind, {}).get("fields", {}):
            return key_type
        if not path:
            return kind
        for index, name in enumerate(path):
            spec = self.kinds.get(kind, {}).get("fields", {}).get(name)
            if name.startswith("_") or spec is None:
                raise QueryError(f"unknown_static_field: {kind}.{name}")
            declared = spec["type"].removesuffix("?")
            if collection_type(declared) and index < len(path) - 1:
                raise QueryError("collection_requires_GET_traversal")
            kind = declared
        return kind

    def child_scope(self, kind, path):
        """Compile collection predicates with the same typed traversal as GET."""
        declared = self.path_type(kind, path)
        collection = collection_type(declared)
        if not collection:
            raise QueryError("collection_function_requires_collection")
        # All intervening single records also become addressable parents.
        ancestors, keys, current, key_type = list(self.ancestors), list(self.ancestor_keys), kind, self.key_type
        for name in path:
            ancestors.append(current)
            keys.append(key_type)
            spec = self.kinds.get(current, {}).get("fields", {}).get(name)
            if spec is None:
                raise QueryError("collection_function_requires_local_path")
            declared = spec["type"].removesuffix("?")
            nested = collection_type(declared)
            current = nested[1] if nested else declared
            key_type = "int" if nested and nested[0] == "list" else "str"
        scoped = self.scoped(ancestors)
        scoped.key_type = "int" if collection[0] == "list" else "str"
        scoped.ancestor_keys = tuple(keys)
        return collection[1], scoped

    def inventory_scope(self) -> dict:
        """Expose configured source omissions without reading or filtering data."""
        return {"excluded_source_roots": deepcopy(
            self.declaration.inventory_extensions.get("excluded_source_roots", {}))}

    def document(self, kinds: list[str] | None = None) -> dict:
        """Provide detailed fields on demand without loading them into every prompt."""
        if kinds and any(kind not in self.kinds for kind in kinds):
            raise QueryError("unknown_schema_kind")
        return {"roots": self.roots, "kinds": {k: v for k, v in self.kinds.items() if not kinds or k in kinds},
                "query_language": "cypher", "source": "topology", "query_complete": True,
                "inventory_scope": self.inventory_scope()}

    def model_catalogue(self) -> str:
        """Render every queryable record and field from the validated declaration.

        This is a stable model-facing index, not a second maintained schema. It
        includes generated projection kinds such as SourcePatch and query aliases,
        while omitting private runtime fields that queries cannot traverse.
        """
        lines = ["DECLARED TOPOLOGY TYPES (field:type; enum choices in brackets):",
                 ("shared_when_equal marks conditional reads of an existing canonical field, not independent evidence. "
                 "Owner/key/context must match; unequal observations remain independent. "
                 "first_present lists declared fallback paths in priority order; values keep their ordinary types.")]
        if self.scalars:
            lines.append("Scalars: " + ", ".join(self.scalars))
        for kind in sorted(self.kinds):
            definition = self.kinds[kind]
            summary = str(definition.get("description") or "").strip().replace("\n", " ")
            fields = []
            for name, field in sorted(definition["fields"].items()):
                declared = str(field["type"])
                choices = field.get("values")
                if choices:
                    declared += "[" + "|".join(map(str, choices)) + "]"
                if field.get("unknown_values"):
                    declared += "{uncertain:" + "|".join(map(str, field["unknown_values"])) + "}"
                metadata = []
                for attribute in ("description", "unit", "ref", "alias_of"):
                    if field.get(attribute):
                        metadata.append(f"{attribute}=" + str(field[attribute]).strip().replace("\n", " "))
                shared = field.get('storage_alias_of')
                if shared:
                    target = ('first_present(' + ', '.join(shared) + ')') if isinstance(shared, list) else shared
                    metadata.append('shared_when_equal=' + target)
                if field.get('storage_alias_when'):
                    metadata.append('shared_if=' + ', '.join(f'{k}={v}' for k,v in field['storage_alias_when'].items()))
                if field.get("key"):
                    metadata.append("entry key=" + str(field["key"]))
                if metadata:
                    declared += " (" + "; ".join(metadata) + ")"
                fields.append(f"{name}:{declared}")
            lines.append(f"{kind}" + (f" — {summary}" if summary else "") + ": " + ", ".join(fields))
        for rule in getattr(getattr(self, 'declaration', None), 'storage_links', ()):
            owner = collection_type(self.declaration.kinds['Snapshot']['fields'][rule['owners']]['type'])[1]
            context = ', '.join(rule['identity'])
            guard = ', '.join(f'{k}={v}' for k, v in rule.get('target_values', {}).items())
            lines.append(f"Shared field owner: {owner}.{rule['source']}[key] -> "
                         f"{owner}.{rule['target']}[same key]; equal context: {context}" +
                         (f'; target role: {guard}' if guard else '') + '.')
        return "\n".join(lines)

    def description(self, *, page_size: int | None = None) -> str:
        """Publish a compact typed path catalogue and the direct query grammar."""
        from pathlib import Path

        from nerdush.prompts import load_prompt_file
        guide = load_prompt_file(Path(__file__).resolve().parents[2] / "YAML/prompts/topology.yml")
        from .cypher_graph import GraphSchema
        lines = [guide, GraphSchema(self).catalogue()]
        if page_size is not None:
            lines.append(f"Model preview: at most {page_size} rows; result_ref retains the complete selection.")
        return "\n".join(lines)


