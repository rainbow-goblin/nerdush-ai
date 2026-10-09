"""Build and consume generation-local indexes declared by the canonical schema.

Indexes contain record references, row postings and enclosing-owner relations.
They never retain another graph generation or execute Live properties. The
query compiler supplies typed predicates; indexed execution preserves the same
three-valued logic, row order, coverage and provenance as ordinary traversal.
"""
from __future__ import annotations

import ast
import logging
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from time import perf_counter
from types import SimpleNamespace

from .query_common import OwnerContext, member
from .query_expressions import path_parts
from .query_schema import QuerySchema, collection_type

logger = logging.getLogger(__name__)


def read_field(record, path):
    """Read only declared static attributes, preserving absent single records."""
    for name in path.split("."):
        if record is None:
            return None
        record = member(record, name)
    return record


def surface_fields(kind, declaration, prefix="", seen=()):
    """Derive scalar, membership, presence and cardinality indexes from forms."""
    if kind in seen:
        return
    for name, spec in declaration.kinds[kind]["fields"].items():
        path = f"{prefix}.{name}".strip(".")
        declared = spec["type"].removesuffix("?")
        yield path, declared, False
        collection = collection_type(declared)
        if collection:
            yield f"len({path})", "int", True
        elif declared in declaration.kinds:
            yield from surface_fields(declared, declaration, path, (*seen, kind))


@dataclass(slots=True)
class FieldIndex:
    """Keep known rows and typed equality, casefold, membership and range postings."""
    declared: str
    present: set = field(default_factory=set)
    postings: dict = field(default_factory=dict)
    folded: dict = field(default_factory=dict)
    empty: set = field(default_factory=set)
    ordered: list = field(default_factory=list)

    def add(self, row, value, scalar_types):
        """Index values without coercing numeric-looking text or missing evidence."""
        if value is None:
            return
        self.present.add(row)
        collection = collection_type(self.declared)
        if collection:
            if not value:
                self.empty.add(row)
            if collection[1] not in scalar_types or collection[0] != "list":
                return
            values = value
        elif self.declared in scalar_types:
            values = (value,)
        else:
            return  # Record/map fields still have a useful presence index.
        for item in values:
            self.postings.setdefault(item, set()).add(row)
            if isinstance(item, str):
                self.folded.setdefault(item.casefold(), set()).add(row)

    def finish(self):
        """Sort distinct numeric keys once per normalized graph generation."""
        if self.declared in {"int", "float", "decimal"}:
            self.ordered = sorted(self.postings)

    def lookup(self, op, expected, universe, budget):
        """Return true/unknown row sets only for exactly supported comparisons."""
        budget.check()
        unknown = universe - self.present
        if op in {"exists", "!exists"}:
            return (self.present if op == "exists" else unknown), set()
        collection = collection_type(self.declared)
        if collection:
            if collection[0] != "list" or collection[1] not in {"str", "text", "ip", "ipv4", "ipv6", "mac"}:
                return None
            if op in {"=", "!="} and expected == "":
                matched = self.empty
            elif op in {">=", "<"}:
                matched = self.postings.get(expected, set())
            elif op in {"<=", ">"}:
                matched = self.folded.get(str(expected).casefold(), set())
            else:
                return None
            negative = op in {"!=", "<", ">"}
        elif op in {"=", "!="}:
            if self.declared not in budget.index_scalar_types:
                return None
            matched, negative = self.postings.get(expected, set()), op == "!="
        elif op in {"=~", "!=~"} and self.declared not in {"int", "float", "decimal", "bool"}:
            if self.declared not in budget.index_scalar_types:
                return None
            matched, negative = self.folded.get(str(expected).casefold(), set()), op == "!=~"
        elif op in {">", ">=", "<", "<="} and self.declared in {"int", "float", "decimal"}:
            left, right = bisect_left(self.ordered, expected), bisect_right(self.ordered, expected)
            values = (self.ordered[right:] if op == ">" else self.ordered[left:] if op == ">=" else
                      self.ordered[:left] if op == "<" else self.ordered[:right])
            matched, negative = set(), False
            for value in values:
                budget.check()
                matched.update(self.postings[value])
        else:
            return None
        return (self.present - matched if negative else matched), unknown


@dataclass(slots=True)
class IndexedScope:
    """Ordered records plus field indexes and relations to every ancestor scope."""
    path: str
    kind: str
    rows: list
    parents: tuple
    owner_rows: dict
    scalar_types: frozenset
    fields: dict = field(default_factory=dict)
    composites: dict = field(default_factory=dict)
    universe: set = field(default_factory=set)

    def resolve(self, expression):
        """Resolve expanded field aliases, host/parent owners and collection counts."""
        node, count = expression.tree, False
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "len" and len(node.args) == 1:
            node, count = node.args[0], True
        if not isinstance(node, (ast.Name, ast.Attribute)):
            return None
        parts, scope = path_parts(node), self
        if parts[0] == "host":
            choices = [item for item in (*self.parents, self) if item.kind in {"Host", "MonitoringTarget"}]
            if not choices:
                return None
            scope, parts = choices[-1], parts[1:]
        elif parts[0] == "parent":
            depth = 0
            while parts and parts[0] == "parent":
                depth, parts = depth + 1, parts[1:]
            if depth > len(self.parents):
                return None
            scope = self.parents[-depth]
        elif parts[0] in {parent.kind.lower() for parent in self.parents if parent.kind != "Snapshot"}:
            alias, parts = parts[0], parts[1:]
            scope = next(parent for parent in reversed(self.parents) if parent.kind.lower() == alias)
        elif parts[0] == "value" and "value" not in expression.schema.kinds.get(self.kind, {}).get("fields", {}):
            parts = parts[1:]
        path = ".".join(parts)
        if count:
            path = f"len({path})"
        return (scope, path) if path in scope.fields else None

    def lift(self, scope, ids):
        """Map ancestor hits to actual descendants without walking graph records."""
        if scope is self:
            return ids
        result, relation = set(), self.owner_rows[scope.path]
        for row in ids:
            result.update(relation.get(row, ()))
        return result

    def partition(self, predicate, budget, used):
        """Execute a compiled filter tree with exactly the ordinary null semantics."""
        spec = getattr(predicate, "index_spec", None)
        if spec is None:
            return None
        operation = spec[0]
        if operation == "leaf":
            _, expression, op, expected = spec
            resolved = self.resolve(expression)
            if resolved is None:
                return None
            scope, path = resolved
            found = scope.fields[path].lookup(op, expected, scope.universe, budget)
            if found is None:
                return None
            used.add(f"{scope.path}:{path}")
            return tuple(self.lift(scope, ids) for ids in found)
        children = spec[1]
        parts = [self.partition(child, budget, used) for child in children]
        if any(part is None for part in parts):
            return None
        budget.check()
        if operation == "not":
            true, unknown = parts[0]
            return self.universe - true - unknown, unknown
        if operation == "and":
            true, possible = set(self.universe), set(self.universe)
            for yes, unknown in parts:
                true.intersection_update(yes)
                possible.intersection_update(yes | unknown)
        else:
            true, possible = set(), set()
            for yes, unknown in parts:
                true.update(yes)
                possible.update(yes | unknown)
        return true, possible - true

    def select(self, filters, budget):
        """Use exact indexes only when the entire predicate plan is supported."""
        budget.index_scalar_types = self.scalar_types
        used = set()
        partitions = [self.partition(predicate, budget, used) for predicate in filters]
        if any(part is None for part in partitions):
            return None
        true, possible = set(self.universe), set(self.universe)
        for yes, unknown in partitions:
            true.intersection_update(yes)
            possible.intersection_update(yes | unknown)
        # Composite postings are genuinely consumed when all fields are known.
        leaves = []
        def flatten(predicate):
            spec = getattr(predicate, "index_spec", None)
            if spec and spec[0] == "and":
                return all(flatten(child) for child in spec[1])
            if spec and spec[0] == "leaf" and spec[2] == "=":
                resolved = self.resolve(spec[1])
                if resolved and resolved[0] is self:
                    leaves.append((resolved[1], spec[3]))
                    return True
            return False
        if filters and all(flatten(predicate) for predicate in filters):
            conditions = dict(leaves)
            for paths, postings in self.composites.items():
                if all(path in conditions and len(self.fields[path].present) == len(self.rows) for path in paths):
                    budget.check()
                    true.intersection_update(postings.get(tuple(conditions[path] for path in paths), ()))
                    used.add(f"{self.path}:({','.join(paths)})")
        return IndexedSelection(self, true, possible - true, sorted(used))


@dataclass(slots=True)
class IndexedSelection:
    """Keep full-scope coverage separate from the smaller matching record set."""
    scope: IndexedScope
    matching: set
    unknown: set
    used: list

    @property
    def rows(self):
        """Preserve the original traversal order before explicit OrderBy."""
        return [self.scope.rows[row] for row in sorted(self.matching)]

    def coverage(self, expression):
        """Count known operands using presence/owner postings, never source reads."""
        resolved = self.scope.resolve(expression)
        if resolved is None:
            return None
        scope, path = resolved
        known = self.scope.lift(scope, scope.fields[path].present)
        return len(known), len(known & self.matching)


@dataclass(slots=True)
class GraphIndexes:
    """One immutable-by-publication bundle for one normalized graph generation."""
    scopes: dict
    context_paths: dict
    build_seconds: float
    references: dict = field(default_factory=dict)
    reference_patterns: tuple = ()

    def report(self):
        """Expose structure/counts for diagnostics without dumping indexed values."""
        scopes = {path: {"rows": len(scope.rows), "fields": len(scope.fields),
                         "composites": len(scope.composites)}
                  for path, scope in self.scopes.items() if path}
        source_scopes = {path: value for path, value in scopes.items() if path.startswith("hosts.sources")}
        canonical_scopes = {path: value for path, value in scopes.items() if not path.startswith("hosts.sources")}
        return {"scopes": scopes, "canonical_scopes": canonical_scopes, "source_scopes": source_scopes,
                "build_seconds": self.build_seconds,
                "field_indexes": sum(row["fields"] for row in scopes.values())}


def build_indexes(snapshot, declaration):
    """Rebuild typed scopes and all postings after canonical normalization finishes."""
    started = perf_counter()
    policy, scopes, contexts = declaration.indexing, {}, {}
    if not policy:
        return None
    scalar_types = frozenset(policy["scalar_types"])
    schema = QuerySchema(SimpleNamespace(declaration=declaration))
    root_owner = OwnerContext(None, record=snapshot)
    root = IndexedScope("", "Snapshot", [(snapshot, root_owner)], (), {}, scalar_types, universe={0})
    scopes[""] = root
    contexts[id(root_owner)] = ""
    paths = {""}
    for path in policy["scopes"]:
        parts = path.split(".")
        paths.update(".".join(parts[:index]) for index in range(1, len(parts) + 1))
    for path in sorted(paths - {""}, key=lambda item: (item.count("."), item)):
        parent_path, _, name = path.rpartition(".")
        parent = scopes[parent_path]
        kind, _ = schema.traversal(path.split("."))
        rows, parent_ids = [], []
        for row, (record, owner) in enumerate(parent.rows):
            value = member(record, name)
            items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, (list, tuple, set, frozenset)) else [(None, value)]
            for key, child in items:
                if child is None:
                    continue
                child_owner = owner.child(child, key)
                location = f"{contexts[id(owner)]}.{name}".strip(".") if owner.host is not None else ""
                if owner.host is not None and key is not None:
                    location += "." + str(key)
                contexts[id(child_owner)] = location
                rows.append((child, child_owner))
                parent_ids.append(row)
        relation = {ancestor.path: {} for ancestor in (*parent.parents, parent)}
        parent_owners = {ancestor.path: {child: owner for owner, children in parent.owner_rows[ancestor.path].items() for child in children}
                         for ancestor in parent.parents}
        for row, parent_id in enumerate(parent_ids):
            relation[parent.path].setdefault(parent_id, set()).add(row)
            for ancestor in parent.parents:
                relation[ancestor.path].setdefault(parent_owners[ancestor.path][parent_id], set()).add(row)
        scope = IndexedScope(path, kind, rows, (*parent.parents, parent), relation, scalar_types,
                             universe=set(range(len(rows))))
        scopes[path] = scope
    for scope in scopes.values():
        fields = list(surface_fields(scope.kind, declaration))
        if "key" not in declaration.kinds[scope.kind]["fields"]:
            key_type = schema.traversal(scope.path.split("."))[1].key_type if scope.path else "str"
            fields.append(("key", key_type, False))
        for path, declared, count in fields:
            field_index = FieldIndex(declared)
            for row, (record, owner) in enumerate(scope.rows):
                value = owner.key if path == "key" and "key" not in declaration.kinds[scope.kind]["fields"] else read_field(record, path[4:-1] if count else path)
                field_index.add(row, len(value) if count and value is not None else value, scalar_types)
            field_index.finish()
            scope.fields[path] = field_index
        for paths in policy["composites"].get(scope.path, []):
            postings = {}
            for row, (record, _) in enumerate(scope.rows):
                values = tuple(read_field(record, path) for path in paths)
                if all(value is not None for value in values):
                    postings.setdefault(values, set()).add(row)
            scope.composites[tuple(paths)] = postings
    references = {namespace: {} for namespace in policy["references"]}
    for namespace, rules in policy["references"].items():
        for rule in rules:
            scope = scopes[rule["scope"]]
            for path in rule["fields"]:
                for value, rows in scope.fields[path].postings.items():
                    if not isinstance(value, str) or not value:
                        continue
                    assets = {scope.rows[row][1].host.asset for row in rows}
                    references[namespace].setdefault(value, set()).update(assets)
                    if rule.get("short_names"):
                        references[namespace].setdefault(value.split(".")[0], set()).update(assets)
    result = GraphIndexes(scopes, contexts, perf_counter() - started, references)
    logger.info("TOPOLOGY2 indexes rebuilt scopes=%s fields=%s rows=%s elapsed_s=%.3f",
                len(scopes) - 1, sum(len(scope.fields) for scope in scopes.values()),
                sum(len(scope.rows) for scope in scopes.values()), result.build_seconds)
    return result
