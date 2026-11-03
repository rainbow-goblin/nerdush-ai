"""Build and consume generation-local indexes declared by the canonical schema.

Indexes contain record references, row postings and enclosing-owner relations.
They never retain another graph generation or execute Live properties. The
query compiler supplies typed predicates; indexed execution preserves the same
three-valued logic, row order, coverage and provenance as ordinary traversal.
"""
from __future__ import annotations

import ast
import ipaddress
import logging
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import perf_counter
from types import SimpleNamespace
from uuid import uuid4

import regex

from .query_common import OwnerContext, QueryError, member
from .query_expressions import path_parts
from .query_schema import QuerySchema, collection_type

logger = logging.getLogger(__name__)


class IndexBuildCancelled(RuntimeError):
    """Stop a cancelled worker before it can finish an obsolete staged bundle."""


def check_cancel(cancel):
    """Make thread cancellation cooperative without imposing a rebuild deadline."""
    if cancel is not None and cancel.is_set():
        raise IndexBuildCancelled("topology2 index rebuild cancelled")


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
    ip_postings: dict = field(default_factory=dict)
    ip_ordered: dict = field(default_factory=dict)
    ip_present: set = field(default_factory=set)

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
        """Sort numeric and parsed IP keys once, retaining invalid-IP unknowns."""
        if self.declared in {"int", "float", "decimal"}:
            self.ordered = sorted(self.postings)
        if collection_type(self.declared) or self.declared in {"int", "float", "decimal", "bool"}:
            return
        for value, rows in self.postings.items():
            if not isinstance(value, str):
                continue
            try:
                address = ipaddress.ip_interface(value).ip if "/" in value else ipaddress.ip_address(value)
            except ValueError:
                continue
            self.ip_postings.setdefault(address.version, {}).setdefault(int(address), set()).update(rows)
            self.ip_present.update(rows)
        self.ip_ordered = {version: sorted(postings) for version, postings in self.ip_postings.items()}

    def supports(self, op, scalar_types):
        """Plan an index lookup without reading records or executing a predicate."""
        if op in {"exists", "!exists"}:
            return True
        collection = collection_type(self.declared)
        if collection:
            return (collection[0] == "list" and collection[1] in {"str", "text", "ip", "ipv4", "ipv6", "mac"}
                    and op in {"=", "!=", ">=", "<", "<=", ">", "~", "~~", "!~", "!~~"})
        if self.declared not in scalar_types:
            return False
        if op in {"=", "!="}:
            return True
        if self.declared in {"int", "float", "decimal"}:
            return op in {">", ">=", "<", "<="}
        return self.declared != "bool" and op in {"=~", "!=~", "contains", "icontains", "~", "~~", "!~", "!~~", "in_cidr", "!in_cidr"}

    def lookup(self, op, expected, universe, budget):
        """Return true/unknown row sets only for exactly supported comparisons."""
        budget.check()
        unknown = universe - self.present
        if op in {"exists", "!exists"}:
            return (self.present if op == "exists" else unknown), set()
        if not self.supports(op, budget.index_scalar_types):
            return None
        if op in {"in_cidr", "!in_cidr"}:
            network = ipaddress.ip_network(expected, strict=False)
            keys = self.ip_ordered.get(network.version, [])
            left, right = bisect_left(keys, int(network.network_address)), bisect_right(keys, int(network.broadcast_address))
            matched = set()
            for key in keys[left:right]:
                budget.check()
                matched.update(self.ip_postings[network.version][key])
            return (self.ip_present - matched if op == "!in_cidr" else matched), universe - self.ip_present
        if op in {"contains", "icontains", "~", "~~", "!~", "!~~"}:
            folded = op == "icontains"
            values = self.folded if folded else self.postings
            needle = str(expected).casefold() if folded else str(expected)
            pattern = regex.compile(expected, regex.IGNORECASE if op in {"~~", "!~~"} else 0) if op not in {"contains", "icontains"} else None
            matched = set()
            for value, rows in values.items():
                budget.check()
                try:
                    found = (pattern.search(str(value), timeout=budget.limits.regex_timeout_seconds) is not None
                             if pattern is not None else needle in str(value))
                except TimeoutError as exc:
                    raise QueryError("regex_timeout") from exc
                if found:
                    matched.update(rows)
            return (self.present - matched if op.startswith("!") else matched), unknown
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
        if parts[0] == "host" and "host" not in expression.schema.kinds.get(self.kind, {}).get("fields", {}):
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

    def can_index(self, predicate):
        """Detect usable leaves even inside mixed Boolean/expression filters."""
        spec = getattr(predicate, "index_spec", None)
        if spec is None:
            return False
        if spec[0] == "leaf":
            resolved = self.resolve(spec[1])
            return resolved is not None and resolved[0].fields[resolved[1]].supports(spec[2], self.scalar_types)
        return any(self.can_index(child) for child in spec[1])

    def composite_partition(self, children, domain, budget, used):
        """Consume equality tuples even when optional constituent fields are absent.

        Tuple postings establish true rows. Presence/equality postings establish
        possible rows so a missing value remains unknown unless another term is
        false. No graph record is read, and unrelated filters remain available.
        """
        conditions = {}
        for child in children:
            spec = getattr(child, "index_spec", None)
            if spec and spec[0] == "leaf" and spec[2] == "=":
                resolved = self.resolve(spec[1])
                if resolved and resolved[0] is self:
                    conditions.setdefault(resolved[1], (spec[3], child))
        partitions, remaining = [], list(children)
        for paths, postings in sorted(self.composites.items(), key=lambda item: -len(item[0])):
            if not all(path in conditions for path in paths):
                continue
            budget.check()
            true = set(postings.get(tuple(conditions[path][0] for path in paths), ())) & domain
            possible = set(domain)
            for path in paths:
                index = self.fields[path]
                possible.intersection_update(index.postings.get(conditions[path][0], set()) | (domain - index.present))
            partitions.append((true, possible - true))
            used.add(f"{self.path}:({','.join(paths)})")
            for path in paths:
                remaining.remove(conditions.pop(path)[1])
        return partitions, remaining

    def partition(self, predicate, budget, used, domain, work):
        """Combine indexes and residual evaluation without changing null semantics."""
        spec = getattr(predicate, "index_spec", None)
        operation = spec[0] if spec else "residual"
        if operation == "leaf" and self.can_index(predicate):
            _, expression, op, expected = spec
            resolved = self.resolve(expression)
            scope, path = resolved
            found = scope.fields[path].lookup(op, expected, scope.universe, budget)
            if found is not None:
                used.add(f"{scope.path}:{path}")
                return tuple(self.lift(scope, ids) & domain for ids in found)
        if operation in {"leaf", "residual"}:
            true, unknown = set(), set()
            for row in sorted(domain):
                budget.check()
                work["evaluated"].add(row)
                work["evaluations"] += 1
                value = predicate(*self.rows[row])
                if value is None:
                    unknown.add(row)
                elif value:
                    true.add(row)
            return true, unknown
        children = list(spec[1])
        budget.check()
        if operation == "not":
            true, unknown = self.partition(children[0], budget, used, domain, work)
            return domain - true - unknown, unknown
        if operation == "and":
            # Flatten conjunctions so separately declared filters can share a
            # composite lookup. Indexed terms run before expression residuals.
            def flatten(child):
                """Keep OR/NOT intact while exposing only conjunctive leaves."""
                child_spec = getattr(child, "index_spec", None)
                return [leaf for part in child_spec[1] for leaf in flatten(part)] if child_spec and child_spec[0] == "and" else [child]
            children = [leaf for child in children for leaf in flatten(child)]
            parts, children = self.composite_partition(children, domain, budget, used)
            true, possible = set(domain), set(domain)
            for yes, unknown in parts:
                true.intersection_update(yes)
                possible.intersection_update(yes | unknown)
            for child in sorted(children, key=lambda item: not self.can_index(item)):
                if not possible:
                    break
                yes, unknown = self.partition(child, budget, used, possible, work)
                true.intersection_update(yes)
                possible.intersection_update(yes | unknown)
        else:
            true, possible = set(), set()
            for child in sorted(children, key=lambda item: not self.can_index(item)):
                domain_left = domain - true
                if not domain_left:
                    break
                yes, unknown = self.partition(child, budget, used, domain_left, work)
                true.update(yes)
                possible.update(yes | unknown)
        return true, possible - true

    def select(self, filters, budget):
        """Use every available filter index and evaluate only unresolved candidates."""
        budget.index_scalar_types = self.scalar_types
        if filters and not any(self.can_index(predicate) for predicate in filters):
            return None
        used = set()
        work = {"evaluations": 0, "evaluated": set()}
        from .query_common import combine
        true, unknown = self.partition(combine(filters, True), budget, used, self.universe, work)
        return IndexedSelection(self, true, unknown, sorted(used), work["evaluations"], len(work["evaluated"]))


@dataclass(slots=True)
class IndexedSelection:
    """Keep full-scope coverage separate from the smaller matching record set."""
    scope: IndexedScope
    matching: set
    unknown: set
    used: list
    evaluations: int = 0
    evaluated_rows: int = 0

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
    context_addresses: dict = field(default_factory=dict)
    reference_links: dict = field(default_factory=dict)
    reference_link_issues: dict = field(default_factory=dict)
    semantic: object | None = None
    references: dict = field(default_factory=dict)
    reference_patterns: tuple = ()
    build_id: str = field(default_factory=lambda: uuid4().hex)
    built_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    identity_generation: str = ""
    entities: object | None = None

    def report(self):
        """Expose structure/counts for diagnostics without dumping indexed values."""
        scopes = {path: {"rows": len(scope.rows), "fields": len(scope.fields),
                         "composites": len(scope.composites),
                         "indexed_fields": sorted(scope.fields),
                         "composite_fields": [list(paths) for paths in scope.composites],
                         "ip_fields": sorted(name for name, index in scope.fields.items() if index.ip_present)}
                  for path, scope in self.scopes.items() if path}
        source_scopes = {path: value for path, value in scopes.items() if path.startswith("hosts.sources")}
        diagnostic_scopes = {path: value for path, value in scopes.items() if path.startswith("hosts.resolution")}
        canonical_scopes = {path: value for path, value in scopes.items() if path not in source_scopes and path not in diagnostic_scopes}
        semantic = self.semantic.report() if self.semantic is not None else {}
        return {"scopes": scopes, "canonical_scopes": canonical_scopes, "source_scopes": source_scopes,
                "diagnostic_scopes": diagnostic_scopes,
                "build_id": self.build_id, "built_at": self.built_at,
                "build_seconds": self.build_seconds,
                "semantic": semantic,
                "entities": self.entities.report() if self.entities is not None else {},
                "field_indexes": sum(row["fields"] for row in scopes.values())}


def build_reference_indexes(snapshot, declaration, *, cancel=None):
    """Build only YAML-declared locator postings while a graph is being staged."""
    policy = declaration.indexing
    if not policy:
        return None
    references = {namespace: {} for namespace in policy["references"]}
    rows = {"": [(snapshot, OwnerContext(None, record=snapshot))]}

    def scope(path):
        if path not in rows:
            parent, _, name = path.rpartition(".")
            found = []
            for record, owner in scope(parent):
                check_cancel(cancel)
                value = member(record, name)
                children = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, (list, tuple)) else [(None, value)]
                found.extend((child, owner.child(child, key)) for key, child in children if child is not None)
            rows[path] = found
        return rows[path]

    from .normalization import unspecified_address
    from .dns_enrichment import reported_address_names
    reported = {}
    for namespace, rules in policy["references"].items():
        for rule in rules:
            for record, owner in scope(rule["scope"]):
                for path in rule["fields"]:
                    value = owner.key if path == "key" else read_field(record, path)
                    values = value if isinstance(value, (list, tuple, set, frozenset)) else (value,)
                    for item in values:
                        if not isinstance(item, str) or not item or owner.host is None:
                            continue
                        if namespace == "by_ip" and unspecified_address(item):
                            continue
                        if namespace == "by_name" and type(record).__name__ == "Address" and path == "dns_names":
                            host = owner.host
                            if host.asset not in reported:
                                reported[host.asset] = reported_address_names(host)
                            if item in host.dns_names and item not in reported[host.asset].get(owner.key, set()):
                                continue
                        references[namespace].setdefault(item, set()).add(owner.host.asset)
                        if rule.get("short_names"):
                            references[namespace].setdefault(item.split(".")[0], set()).add(owner.host.asset)
    return references


def build_indexes(snapshot, declaration, *, cancel=None):
    """Rebuild typed scopes and all postings after canonical normalization finishes."""
    started = perf_counter()
    check_cancel(cancel)
    policy, scopes, contexts, addresses = declaration.indexing, {}, {}, {}
    if not policy:
        return None
    scalar_types = frozenset(policy["scalar_types"])
    schema = QuerySchema(SimpleNamespace(declaration=declaration))
    root_owner = OwnerContext(None, record=snapshot)
    root = IndexedScope("", "Snapshot", [(snapshot, root_owner)], (), {}, scalar_types, universe={0})
    scopes[""] = root
    contexts[id(root_owner)] = ""
    addresses[id(root_owner)] = ()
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
            check_cancel(cancel)
            value = member(record, name)
            items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, (list, tuple, set, frozenset)) else [(None, value)]
            for key, child in items:
                if child is None:
                    continue
                child_owner = owner.child(child, key)
                location = f"{contexts[id(owner)]}.{name}".strip(".")
                address = (*addresses[id(owner)], name)
                if key is not None:
                    location += "." + str(key)
                    address = (*address, key)
                if type(child).__name__ in {"Host", "MonitoringTarget"}:
                    location = ""
                    address = ()
                contexts[id(child_owner)] = location
                addresses[id(child_owner)] = address
                rows.append((child, child_owner))
                parent_ids.append(row)
        relation = {ancestor.path: {} for ancestor in (*parent.parents, parent)}
        parent_owners = {ancestor.path: {child: owner for owner, children in parent.owner_rows[ancestor.path].items() for child in children}
                         for ancestor in parent.parents}
        for row, parent_id in enumerate(parent_ids):
            check_cancel(cancel)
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
                check_cancel(cancel)
                value = owner.key if path == "key" and "key" not in declaration.kinds[scope.kind]["fields"] else read_field(record, path[4:-1] if count else path)
                field_index.add(row, len(value) if count and value is not None else value, scalar_types)
            field_index.finish()
            scope.fields[path] = field_index
        for paths in policy["composites"].get(scope.path, []):
            check_cancel(cancel)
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
                    if namespace == "by_ip":
                        from .normalization import unspecified_address
                        if unspecified_address(value):
                            continue
                    assets = {scope.rows[row][1].host.asset for row in rows}
                    if namespace == "by_name" and scope.kind == "Address" and path == "dns_names":
                        # DNS-only aliases are indexed from Host.dns_names with
                        # their TTL. Address display projections must not grant
                        # permanent (or automatically shortened) aliases.
                        from .dns_enrichment import reported_address_names
                        assets = {scope.rows[row][1].host.asset for row in rows
                                  if value not in scope.rows[row][1].host.dns_names
                                  or value in reported_address_names(scope.rows[row][1].host).get(scope.rows[row][1].key, set())}
                    if not assets:
                        continue
                    references[namespace].setdefault(value, set()).update(assets)
                    if rule.get("short_names"):
                        references[namespace].setdefault(value.split(".")[0], set()).update(assets)
    result = GraphIndexes(scopes, contexts, perf_counter() - started, context_addresses=addresses, references=references)
    check_cancel(cancel)
    logger.info("TOPOLOGY2 indexes rebuilt scopes=%s fields=%s rows=%s elapsed_s=%.3f",
                len(scopes) - 1, sum(len(scope.fields) for scope in scopes.values()),
                sum(len(scope.rows) for scope in scopes.values()), result.build_seconds)
    return result

