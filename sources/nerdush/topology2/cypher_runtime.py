"""Validate and execute read-only Cypher pipelines over typed resident values.

Validation precedes every graph read, including empty selections. Execution
uses three-valued predicates, graph identity for DISTINCT, Cypher aggregation
and stable row lineage. Projection and presentation limits apply after complete
selection; intermediate rows are never silently cut off.
"""
from __future__ import annotations

import ipaddress
import hashlib
import math
from dataclasses import dataclass, field
from decimal import Decimal
from datetime import UTC, datetime

import regex

from .cypher_graph import GraphPath, Node, Relationship, serialize
from .cypher_parser import AGGREGATES, Expr, aggregated, walk
from .query_common import QueryError, member
from .query_schema import collection_type

FUNCTIONS = frozenset({"coalesce", "size", "length", "head", "last", "keys", "properties", "labels", "type",
    "nodes", "relationships", "startnode", "endnode", "tolower", "toupper", "trim", "ltrim", "rtrim",
    "tostring", "tointeger", "tofloat", "toboolean", "abs", "ceil", "ceiling", "floor", "round", "sqrt",
    "substring", "split", "replace", "reverse", "range", "elementid", "infra.entityref", "infra.incidr", "infra.perf",
    "datetime", "date", "timestamp", "duration", "duration.between", "log", "log10", "exp", "infra.percent",
    'infra.dbm', 'infra.milliwatts', *AGGREGATES})
FUNCTION_ARITIES = {name: (1,1) for name in FUNCTIONS} | {
    'coalesce': (1,None), 'range':(2,3), 'substring':(2,3), 'round':(1,2),
    'split':(2,2), 'replace':(3,3), 'infra.incidr':(2,2), 'infra.perf':(2,2), 'infra.percent':(2,2),
    'datetime':(0,1), 'date':(0,1), 'timestamp':(0,0), 'duration.between':(2,2),
    'percentilecont':(2,2), 'percentiledisc':(2,2)}

STRING_TYPES = frozenset({"str", "text", "mac", "ipv4", "ipv6", "cidr", "ip", "ip_network", "path", "url", "iso8601", "enum"})


def frozen(value):
    """Create exact DISTINCT/grouping keys without coercing identifier types."""
    if isinstance(value, Node):
        return "node", value.uid
    if isinstance(value, Relationship):
        return "relationship", value.uid
    if isinstance(value, GraphPath):
        return "path", tuple(node.uid for node in value.nodes), tuple(rel.uid for rel in value.relationships)
    if isinstance(value, dict):
        return "map", tuple(sorted((str(key), frozen(item)) for key, item in value.items()))
    if isinstance(value, (list, tuple, set, frozenset)):
        return "list", tuple(frozen(item) for item in value)
    return type(value).__name__, value


def property_path(expr):
    """Extract a pure variable/property chain for dependency and index planning."""
    parts = []
    while isinstance(expr, Expr) and expr.op == "property":
        parts.append(expr.value)
        expr = expr.args[0]
    return (expr.value, tuple(reversed(parts))) if isinstance(expr, Expr) and expr.op == "variable" else None


def bool_value(value):
    """Accept booleans and null only; numerical truthiness is not Cypher logic."""
    if value is not None and type(value) is not bool:
        raise QueryError("predicate_requires_boolean")
    return value


def expressions_in(query):
    """Expose clause expressions to parameter checks and dependency analysis."""
    for branch in query.branches:
        for clause in branch:
            if clause.kind in {"match", "optional"}:
                patterns, predicate = clause.data
                if predicate:
                    yield predicate
                for pattern in patterns:
                    for node in pattern.nodes:
                        yield from (value for _, value in node.properties)
                    for rel in pattern.relationships:
                        yield from (value for _, value in rel.properties)
            elif clause.kind in {"return", "with"}:
                projections, _, order, skip, limit, predicate = clause.data
                yield from (value for value, _ in projections)
                yield from (value for value, _ in order)
                yield from (value for value in (skip, limit, predicate) if value is not None)
            elif clause.kind == "unwind":
                yield clause.data[0]
            elif clause.kind == "call":
                _, args, _, predicate = clause.data
                yield from args
                if predicate:
                    yield predicate
            elif clause.kind == "subquery":
                yield from expressions_in(clause.data)


class Validator:
    """Type-check every clause and declared field before executing the query."""

    def __init__(self, graph, parameters, procedures):
        """Use the query's schema and prepared procedure output declarations."""
        self.graph, self.parameters, self.procedures = graph, parameters, procedures
        self.variables = {}
        # Query planning reuses validated types instead of reinterpreting names
        # or literals to decide which native source domains are referenced.
        self.read_kinds, self.record_reads, self.resident_variables = set(), set(), set()
        self.unscoped_resident = False

    def resident_expression(self, expression):
        """Track resident operands without borrowing the types of retained rows."""
        return any(node.op == "variable" and node.value in self.resident_variables
                   for node in walk(expression))

    def expression(self, expr, variables=None):
        """Infer a declared result type while rejecting unknown fields/functions."""
        variables = self.variables if variables is None else variables
        if expr is None:
            return "unknown"
        if expr.op == "literal":
            return "bool" if type(expr.value) is bool else "int" if type(expr.value) is int else "float" if isinstance(expr.value, (float, Decimal)) else "str" if isinstance(expr.value, str) else "unknown"
        if expr.op == "parameter":
            if expr.value not in self.parameters:
                raise QueryError(f"missing_parameter: ${expr.value}")
            value = self.parameters[expr.value]
            if isinstance(value, list):
                return "list[unknown]"
            if isinstance(value, dict):
                return "map"
            return self.expression(Expr("literal", value=value), variables)
        if expr.op == "variable":
            if expr.value not in variables:
                raise QueryError(f"unknown_variable: {expr.value}")
            if expr.value in self.resident_variables:
                self.read_kinds.add(variables[expr.value])
            return variables[expr.value]
        if expr.op == "star":
            return "unknown"
        if expr.op == "property":
            kind = self.expression(expr.args[0], variables)
            if kind == "node":
                raise QueryError("property_validation_requires_node_label; bind an explicit declared label in MATCH")
            if kind in self.graph.kinds:
                declared = self.graph.field(kind, expr.value)
                if self.resident_expression(expr.args[0]):
                    self.read_kinds.add(declared)
                return declared
            if kind in {"map", "unknown", "relationship"} or kind.startswith("map["):
                if str(expr.value).startswith("_"):
                    raise QueryError("private_fields_unavailable")
                return "unknown"
            raise QueryError(f"property_requires_record: {kind}.{expr.value}; expand collections with UNWIND or MATCH")
        if expr.op in {"call", "aggregate"}:
            name = str(expr.value).lower()
            if name not in FUNCTIONS:
                raise QueryError(f"unsupported_function: {expr.value}")
            if expr.op == "aggregate" and name not in AGGREGATES:
                raise QueryError("DISTINCT_requires_aggregate")
            types = [self.expression(arg, variables) for arg in expr.args]
            if name == "properties" and types and self.resident_expression(expr.args[0]):
                self.record_reads.add(types[0])
            if name in AGGREGATES:
                percentile = name in {'percentilecont', 'percentiledisc'}
                if len(types) != (2 if percentile else 1) or (expr.args[0].op == "star" and name != "count"):
                    raise QueryError("aggregate_requires_one_argument; only count(*) accepts star")
                if expr.op == "aggregate" and expr.args[0].op == "star":
                    raise QueryError("DISTINCT_requires_aggregate_value")
                if any(aggregated(arg) for arg in expr.args):
                    raise QueryError("nested_aggregate_not_supported")
                if (name in {"sum", "avg", "stdev", "stdevp"} or percentile) and types[0] not in {"int", "float", "decimal", "unknown"}:
                    raise QueryError("aggregate_requires_numbers")
                if percentile:
                    if types[1] not in {'int', 'float', 'decimal', 'unknown'} or any(
                            node.op in {'variable', 'property', 'aggregate', 'exists'} for node in walk(expr.args[1])):
                        raise QueryError('percentile_requires_constant_or_parameter_fraction')
                    fraction = expr.args[1].value if expr.args[1].op=='literal' else self.parameters.get(expr.args[1].value) if expr.args[1].op=='parameter' else None
                    if expr.args[1].op in {'literal','parameter'} and (isinstance(fraction,bool)
                            or not isinstance(fraction,(int,float,Decimal)) or not 0<=fraction<=1):
                        raise QueryError('percentile_fraction_requires_0_to_1')
                return "int" if name == "count" else f"list[{types[0]}]" if name == "collect" else types[0]
            if name in {'datetime', 'date', 'duration', 'duration.between', 'timestamp'}:
                bounds = FUNCTION_ARITIES[name]
                if not bounds[0] <= len(types) <= bounds[1]:
                    raise QueryError('invalid_function_arity: ' + name)
                return 'int' if name == 'timestamp' else 'map'
            if name == "coalesce":
                if not types:
                    raise QueryError("coalesce_requires_arguments")
                return next((kind for kind in types if kind != "unknown"), "unknown")
            if not types:
                raise QueryError(f"function_requires_arguments: {name}")
            minimum, maximum = FUNCTION_ARITIES[name]
            if not minimum <= len(types) <= maximum:
                raise QueryError(f"invalid_function_arity: {name}; expected {minimum}..{maximum}")
            if name in {"keys", "properties"} and types[0] not in {"map", "unknown", "node", "relationship", *self.graph.kinds} and not types[0].startswith("map["):
                raise QueryError(f"{name}_requires_map_or_record; typed entry collections use UNWIND entries AS entry and entry.key")
            if name in {"infra.incidr", "tolower", "toupper", "trim", "ltrim", "rtrim", "substring", "split", "replace"}:
                checked = types if name == "infra.incidr" else types[:1]
                if any(kind not in STRING_TYPES | {"unknown"} for kind in checked):
                    raise QueryError(f"function_requires_strings: {name}")
            if name == "infra.perf":
                if types[0] not in STRING_TYPES | {"map", "unknown", *self.graph.kinds} or types[1] not in STRING_TYPES | {"unknown"}:
                    raise QueryError("infra.perf_requires_performance_data_and_metric_name")
                return "float"
            if name == "infra.entityref":
                if types[0] not in {"unknown", "node", *self.graph.kinds}:
                    raise QueryError("infra.entityRef_requires_node")
                return "str"
            if name == "keys":
                return "list[str]"
            return "list[unknown]" if name in {"keys", "labels", "nodes", "relationships", "range", "split"} else "map" if name == "properties" else "int" if name in {"size", "length", "tointeger"} else "bool" if name in {"infra.incidr", "toboolean"} else "str" if name in {"tolower", "toupper", "trim", "ltrim", "rtrim", "tostring", "replace", "substring", "elementid", "type"} else "unknown"
        if expr.op in {"binary", "unary"}:
            types = [self.expression(arg, variables) for arg in expr.args]
            if expr.value in {"+", "-", "*", "/", "%", "^"}:
                if expr.value == "+" and all(kind == "str" for kind in types):
                    return "str"
                if any(kind not in {"int", "float", "decimal", "unknown"} for kind in types):
                    raise QueryError("arithmetic_requires_numbers")
                return "float" if expr.value == "/" else types[0]
            if expr.value in {"AND", "OR", "XOR", "NOT"} and any(kind not in {"bool", "unknown"} for kind in types):
                raise QueryError("predicate_requires_boolean")
            if expr.value in {"CONTAINS", "STARTS WITH", "ENDS WITH", "=~"} and any(kind not in STRING_TYPES | {"unknown"} for kind in types):
                raise QueryError("string_operator_requires_strings")
            return "bool"
        if expr.op == "index":
            kind = self.expression(expr.args[0], variables)
            self.expression(expr.args[1], variables)
            collection = collection_type(kind)
            return collection[1] if collection else "unknown"
        if expr.op == "slice":
            for arg in expr.args:
                self.expression(arg, variables)
            return self.expression(expr.args[0], variables)
        if expr.op == "list":
            types = [self.expression(arg, variables) for arg in expr.args]
            return f"list[{types[0]}]" if types and len(set(types)) == 1 else "list[unknown]"
        if expr.op == "map":
            for _, arg in expr.args:
                self.expression(arg, variables)
            return "map"
        if expr.op == "projection":
            kind = self.expression(expr.args[0], variables)
            for name, value in expr.args[1]:
                if value is not None:
                    self.expression(value, variables)
                elif name != "*" and kind in self.graph.kinds:
                    declared = self.graph.field(kind, name)
                    if self.resident_expression(expr.args[0]):
                        self.read_kinds.add(declared)
                elif name == "*" and self.resident_expression(expr.args[0]):
                    self.record_reads.add(kind)
            return "map"
        if expr.op in {"comprehension", "quantifier", "reduce"}:
            collection = expr.args[1] if expr.op == "reduce" else expr.args[0]
            declared = self.expression(collection, variables)
            item = collection_type(declared)
            if item is None and declared != "unknown":
                raise QueryError("list_expression_requires_list")
            scope = dict(variables)
            if expr.op == "reduce":
                accumulator, name = expr.value
                scope[accumulator] = self.expression(expr.args[0], variables)
                scope[name] = item[1] if item else "unknown"
                return self.expression(expr.args[2], scope)
            name = expr.value[1] if expr.op == "quantifier" else expr.value
            scope[name] = item[1] if item else "unknown"
            predicate = self.expression(expr.args[1], scope)
            if predicate not in {"bool", "unknown"}:
                raise QueryError("predicate_requires_boolean")
            return "bool" if expr.op == "quantifier" else f"list[{self.expression(expr.args[2], scope)}]"
        if expr.op == "case":
            base, choices, otherwise = expr.args
            self.expression(base, variables)
            types = []
            for condition, value in choices:
                self.expression(condition, variables)
                types.append(self.expression(value, variables))
            types.append(self.expression(otherwise, variables))
            return next((kind for kind in types if kind != "unknown"), "unknown")
        if expr.op == "exists":
            saved = self.variables
            resident_saved = set(self.resident_variables)
            self.validate(expr.value, variables)
            self.variables = saved
            self.resident_variables = resident_saved
            return "bool"
        raise QueryError(f"unsupported_expression: {expr.op}")

    def validate(self, query, inherited=None):
        """Validate scope transitions and UNION output compatibility on empty data."""
        outputs = []
        inherited_resident = set(self.resident_variables) if inherited is not None else set()
        output_resident = set()
        for branch in query.branches:
            self.variables = dict(inherited or {})
            self.resident_variables = set(inherited_resident)
            for clause in branch:
                if clause.kind in {"match", "optional"}:
                    patterns, predicate = clause.data
                    for pattern in patterns:
                        for index, node in enumerate(pattern.nodes):
                            for label in node.labels:
                                self.graph.label(label)
                            inferred = node.labels[0] if node.labels else self.variables.get(node.name, "node")
                            if inferred == "node" and index:
                                previous = pattern.nodes[index-1]
                                rel = pattern.relationships[index-1]
                                previous_kind = self.variables.get(previous.name, previous.labels[0] if previous.labels else "unknown")
                                candidates = {end if rel.direction != "in" else start
                                    for typ in rel.types for start, _, end in self.graph.relationships.get(typ, ())
                                    if (start if rel.direction != "in" else end) == previous_kind}
                                if len(candidates) == 1:
                                    inferred = candidates.pop()
                            self.read_kinds.add(inferred)
                            if inferred == "node" and (not node.name or node.name not in self.variables):
                                self.unscoped_resident = True
                            if node.name:
                                old = self.variables.get(node.name)
                                if old is not None and old not in {inferred, "node"} and inferred != "node":
                                    raise QueryError(f"variable_label_conflict: {node.name}")
                                self.variables[node.name] = inferred if old == "node" else old or inferred
                                self.resident_variables.add(node.name)
                            for name, value in node.properties:
                                if inferred in self.graph.kinds:
                                    self.graph.field(inferred, name)
                                self.expression(value)
                        for rel in pattern.relationships:
                            for typ in rel.types:
                                if typ not in self.graph.relationships:
                                    raise QueryError(f"unknown_relationship_type: {typ}")
                            if rel.minimum < 0 or rel.maximum is not None and rel.maximum < rel.minimum:
                                raise QueryError("invalid_path_length")
                            if rel.name:
                                self.variables[rel.name] = "list[relationship]" if rel.variable else "relationship"
                            for _, value in rel.properties:
                                self.expression(value)
                        # Reject only paths that the declared graph cannot contain.
                        # This checks label/edge structure, never the user's intent.
                        for index, rel in enumerate(pattern.relationships):
                            if rel.variable or not rel.types:
                                continue
                            left, right = pattern.nodes[index:index + 2]
                            start = self.variables.get(left.name, left.labels[0] if left.labels else "node")
                            end = self.variables.get(right.name, right.labels[0] if right.labels else "node")
                            if start not in self.graph.kinds or end not in self.graph.kinds:
                                continue
                            edges = [(a, b) for typ in rel.types for a, _, b in self.graph.relationships[typ]]
                            allowed = ((start, end) in edges if rel.direction == "out" else
                                       (end, start) in edges if rel.direction == "in" else
                                       (start, end) in edges or (end, start) in edges)
                            if not allowed:
                                paths = [f"{a}-[:{typ}]->{b}" for typ in rel.types
                                         for a, _, b in self.graph.relationships[typ]]
                                raise QueryError(f"incompatible_relationship_path: {start} {rel.types} {end}; declared={paths}; use CALL topology.schema(['{start}','{end}'])")
                        if pattern.name:
                            self.variables[pattern.name] = "path"
                    if predicate and (aggregated(predicate) or self.expression(predicate) not in {"bool", "unknown"}):
                        raise QueryError("MATCH_WHERE_requires_nonaggregate_boolean")
                elif clause.kind == "unwind":
                    expr, name = clause.data
                    kind = self.expression(expr)
                    collection = collection_type(kind)
                    if not collection and kind != "unknown":
                        raise QueryError("UNWIND_requires_list")
                    self.variables[name] = collection[1] if collection else "unknown"
                    if self.resident_expression(expr):
                        self.resident_variables.add(name)
                    else:
                        self.resident_variables.discard(name)
                elif clause.kind in {"return", "with"}:
                    projections, distinct, order, skip, limit, predicate = clause.data
                    variables = {}
                    resident_variables = set()
                    for expr, label in projections:
                        if expr.op == "star":
                            variables.update(self.variables)
                            resident_variables.update(self.resident_variables)
                        else:
                            if label in variables:
                                raise QueryError(f"duplicate_result_column: {label}")
                            variables[label] = self.expression(expr)
                            if self.resident_expression(expr):
                                resident_variables.add(label)
                    if any(aggregated(expr) for expr, _ in projections):
                        keys = [expr for expr, _ in projections if not aggregated(expr) and expr.op in {"variable", "property"}]
                        if any(expr.op == "star" for expr, _ in projections):
                            keys.extend(Expr("variable", value=name) for name in self.variables)
                        for expr, _ in projections:
                            if aggregated(expr):
                                self.grouping_operands(expr, keys)
                    scope = {**self.variables, **variables} if not distinct and not any(aggregated(expr) for expr, _ in projections) else variables
                    self.resident_variables = (self.resident_variables | resident_variables
                        if scope is not variables else resident_variables)
                    for expr, _ in order:
                        self.expression(expr, scope)
                    for expr in (skip, limit):
                        if expr is not None:
                            if any(node.op in {"variable", "property"} for node in walk(expr)):
                                raise QueryError("SKIP_LIMIT_require_constant_or_parameter")
                            if self.expression(expr) not in {"int", "unknown"}:
                                raise QueryError("SKIP_LIMIT_require_nonnegative_integer")
                    self.variables = variables
                    self.resident_variables = resident_variables
                    if predicate and (aggregated(predicate) or self.expression(predicate) not in {"bool", "unknown"}):
                        raise QueryError("WITH_WHERE_requires_boolean")
                elif clause.kind == "call":
                    name, args, yields, predicate = clause.data
                    if name not in self.procedures:
                        raise QueryError(f"unknown_procedure: {name}")
                    descriptor = self.procedures.get(id(clause), self.procedures[name])
                    for arg in args:
                        self.expression(arg)
                    for source, target in yields or tuple((key, key) for key in descriptor):
                        if source == "*":
                            self.variables.update(descriptor)
                            self.resident_variables.difference_update(descriptor)
                        elif source not in descriptor:
                            raise QueryError(f"unknown_procedure_column: {name}.{source}; available={sorted(descriptor)}")
                        else:
                            self.variables[target] = descriptor[source]
                            self.resident_variables.discard(target)
                    if predicate and (aggregated(predicate) or self.expression(predicate) not in {"bool", "unknown"}):
                        raise QueryError("CALL_WHERE_requires_nonaggregate_boolean")
                elif clause.kind == "subquery":
                    saved = dict(self.variables)
                    saved_resident = set(self.resident_variables)
                    outputs_nested = self.validate(clause.data, saved)
                    self.variables = {**saved, **outputs_nested}
                    self.resident_variables.update(saved_resident)
            outputs.append(dict(self.variables))
            output_resident.update(self.resident_variables)
        if any(tuple(output) != tuple(outputs[0]) for output in outputs[1:]):
            raise QueryError("UNION_requires_matching_column_names_and_order")
        self.resident_variables = output_resident
        return outputs[0]

    def grouping_operands(self, expression, keys, bound=frozenset()):
        """Reject row-dependent operands outside explicit aggregation keys."""
        if isinstance(expression, Expr):
            if expression in keys or expression.op in {"call", "aggregate"} and str(expression.value).lower() in AGGREGATES:
                return
            if expression.op == "variable" and expression.value not in bound:
                raise QueryError("non_grouping_aggregate_operand; project the grouping key with WITH first")
            if expression.op == "exists":
                raise QueryError("EXISTS_requires_projection_before_aggregation")
            if expression.op in {"comprehension", "quantifier", "reduce"}:
                if expression.op == "reduce":
                    accumulator, name = expression.value
                    self.grouping_operands(expression.args[:2], keys, bound)
                    self.grouping_operands(expression.args[2], keys, bound | {accumulator, name})
                else:
                    name = expression.value[1] if expression.op == "quantifier" else expression.value
                    self.grouping_operands(expression.args[0], keys, bound)
                    self.grouping_operands(expression.args[1:], keys, bound | {name})
                return
            self.grouping_operands(expression.args, keys, bound)
        elif isinstance(expression, (tuple, list)):
            for item in expression:
                self.grouping_operands(item, keys, bound)


@dataclass
class Frame:
    """A pipeline row with evidence dependencies carried through aliases."""
    values: dict = field(default_factory=dict)
    reads: dict = field(default_factory=dict)
    selection: list = field(default_factory=list)
    semantics: dict = field(default_factory=dict)
    targets: set = field(default_factory=set)

    def bind(self, name, value, reads=()):
        """Return an independent binding row, preserving earlier lineage."""
        targets = set(self.targets)
        if isinstance(value, Node):
            owner = value.host if value.host is not None else value.value
            target = member(owner, "name") if value.host is not None or value.kind in {"Host", "MonitoringTarget"} else (
                owner.get("host_name", owner.get("host")) if isinstance(owner, dict) else None)
            if isinstance(target, str):
                targets.add(target)
        return Frame({**self.values, name: value}, {**self.reads, name: list(reads)}, list(self.selection), dict(self.semantics), targets)


class Executor:
    """Run validated pipelines, preserving exact results and per-cell evidence."""

    def __init__(self, graph, parameters=None, procedures=None, *, reference_sources=()):
        """Bind procedure materializations and parameters to one pinned graph view."""
        self.graph, self.budget = graph, graph.budget
        self.parameters, self.procedures = parameters or {}, procedures or {}
        self.reference_sources = reference_sources
        self.current_reads, self.unknown_filters, self.limited, self.matched = [], 0, False, 0
        self.unknown_operands = 0
        self.aggregate_coverage = {}
        self._matched_frames = []
        self.dependency_reads, self.scanned_labels = set(), set()
        self.query_time = graph.budget.cache.setdefault('query_time', datetime.now(UTC))

    def evaluate(self, expr, frame, group=None):
        """Evaluate pure expressions with explicit null and type semantics."""
        self.budget.check()
        if expr is None:
            return None
        op = expr.op
        if op == "literal":
            return expr.value
        if op == "parameter":
            if expr.value not in self.parameters:
                raise QueryError(f"missing_parameter: ${expr.value}")
            return self.parameters[expr.value]
        if op == "variable":
            self.current_reads.extend(frame.reads.get(expr.value, ()))
            return frame.values.get(expr.value)
        if op == "property":
            value = self.evaluate(expr.args[0], frame, group)
            if isinstance(value, Node):
                # Traversing a container is not evidence that every sibling
                # field was read. Preserve actual operands, discard only the
                # ancestor reads used to reach this particular child node.
                def ancestor(read):
                    node, field = read
                    path = ".".join(part for part in (node.path, field) if part)
                    return node.host is value.host and node.origin == value.origin and (
                        path == value.path or value.path.startswith(path + ".") or not path)
                self.current_reads = [read for read in self.current_reads if not ancestor(read)]
            result = self.graph.property(value, expr.value)
            if isinstance(value, Node):
                self.current_reads.append((value, str(expr.value)))
                spec = self.graph.schema.kinds.get(value.kind, {}).get("fields", {}).get(str(expr.value), {})
                self.current_reads.extend((value, dependency) for dependency in spec.get("dependencies", []))
            return result
        if op == "star":
            return frame.values
        if op == "unary":
            value = self.evaluate(expr.args[0], frame, group)
            if expr.value == "IS NULL":
                return value is None
            if expr.value == "IS NOT NULL":
                return value is not None
            if value is None:
                return None
            if expr.value == "NOT":
                return not bool_value(value)
            if not isinstance(value, (int, float, Decimal)) or isinstance(value, bool):
                raise QueryError("arithmetic_requires_numbers")
            return value if expr.value == "+" else -value
        if op == "binary":
            left, right = (self.evaluate(arg, frame, group) for arg in expr.args)
            name = expr.value
            if name in {"AND", "OR", "XOR"}:
                left, right = bool_value(left), bool_value(right)
                if name == "AND":
                    return False if left is False or right is False else None if left is None or right is None else True
                if name == "OR":
                    return True if left is True or right is True else None if left is None or right is None else False
                return None if left is None or right is None else left != right
            if name == "IN":
                if right is None:
                    return None
                if not isinstance(right, (list, tuple)):
                    raise QueryError("IN_requires_list")
                if not right:
                    return False
                if left is None:
                    return None
                return True if left in right else None if None in right else False
            if left is None or right is None:
                return None
            if name in {"=", "<>", "!="}:
                equal = left == right and (not isinstance(left, bool) or type(right) is bool) and (not isinstance(right, bool) or type(left) is bool)
                return equal if name == "=" else not equal
            if name in {"CONTAINS", "STARTS WITH", "ENDS WITH", "=~"}:
                if not isinstance(left, str) or not isinstance(right, str):
                    raise QueryError("string_operator_requires_strings")
                if name == "CONTAINS":
                    return right in left
                if name == "STARTS WITH":
                    return left.startswith(right)
                if name == "ENDS WITH":
                    return left.endswith(right)
                try:
                    return regex.fullmatch(right, left, timeout=self.budget.limits.regex_timeout_seconds) is not None
                except TimeoutError as exc:
                    raise QueryError("regex_timeout") from exc
                except regex.error as exc:
                    raise QueryError("invalid_regular_expression") from exc
            if name in {"<", "<=", ">", ">="}:
                try:
                    return {"<": lambda: left < right, "<=": lambda: left <= right,
                            ">": lambda: left > right, ">=": lambda: left >= right}[name]()
                except TypeError as exc:
                    raise QueryError("comparison_requires_compatible_types") from exc
            if name == "+" and isinstance(left, (str, list)) and isinstance(right, type(left)):
                return left + right
            if any(not isinstance(value, (int, float, Decimal)) or isinstance(value, bool) for value in (left, right)):
                raise QueryError("arithmetic_requires_numbers")
            if isinstance(left, Decimal) or isinstance(right, Decimal):
                left, right = Decimal(str(left)), Decimal(str(right))
            if name in {"/", "%"} and right == 0:
                raise QueryError("division_by_zero")
            if name == "^" and abs(right) > self.budget.limits.max_expression_nodes:
                raise QueryError("exponent_work_limit")
            integer_pair = type(left) is int and type(right) is int
            quotient = (abs(left) // abs(right)) * (-1 if (left < 0) != (right < 0) else 1) if integer_pair and name in {"/", "%"} else None
            result = {"+": lambda: left + right, "-": lambda: left - right, "*": lambda: left * right,
                      "/": lambda: quotient if integer_pair else left / right,
                      "%": lambda: left - quotient * right if integer_pair else left % right if isinstance(left, Decimal) else math.fmod(left, right),
                      "^": lambda: math.pow(left, right)}[name]()
            if isinstance(result, float) and not math.isfinite(result):
                raise QueryError("nonfinite_expression_result")
            return result
        if op in {"list", "map"}:
            return [self.evaluate(arg, frame, group) for arg in expr.args] if op == "list" else {
                key: self.evaluate(arg, frame, group) for key, arg in expr.args}
        if op in {"index", "slice"}:
            value = self.evaluate(expr.args[0], frame, group)
            indices = [self.evaluate(arg, frame, group) for arg in expr.args[1:]]
            if value is None or (op == "index" and indices[0] is None):
                return None
            if op == "slice":
                if any(index is not None and type(index) is not int for index in indices):
                    raise QueryError("slice_requires_integer_bounds")
                return value[slice(*indices)]
            index = indices[0]
            if isinstance(value, Node):
                return self.graph.property(value, str(index))
            if isinstance(value, dict):
                return value.get(index)
            if type(index) is not int:
                raise QueryError("list_index_requires_integer")
            return value[index] if -len(value) <= index < len(value) else None
        if op == "projection":
            value = self.evaluate(expr.args[0], frame, group)
            if value is None:
                return None
            result = {}
            for name, expression in expr.args[1]:
                if name == "*" and expression is None:
                    if isinstance(value, Node):
                        for key in self.graph.schema.kinds[value.kind]["fields"]:
                            result[key] = self.graph.property(value, key)
                            self.current_reads.append((value, key))
                    else:
                        result.update(value)
                else:
                    result[name] = self.evaluate(expression, frame, group) if expression else self.graph.property(value, name)
                    if expression is None and isinstance(value, Node):
                        self.current_reads.append((value, name))
            return result
        if op in {"comprehension", "quantifier", "reduce"}:
            collection = self.evaluate(expr.args[1] if op == "reduce" else expr.args[0], frame, group)
            if collection is None:
                return None
            if not isinstance(collection, (list, tuple)):
                raise QueryError("list_expression_requires_list")
            if op == "reduce":
                accumulator, name = expr.value
                value = self.evaluate(expr.args[0], frame, group)
                for item in collection:
                    self.budget.check()
                    value = self.evaluate(expr.args[2], frame.bind(name, item).bind(accumulator, value), group)
                return value
            values = []
            name = expr.value[1] if op == "quantifier" else expr.value
            for item in collection:
                self.budget.check()
                row = frame.bind(name, item)
                predicate = True if expr.args[1] is None else bool_value(self.evaluate(expr.args[1], row, group))
                if op == "quantifier":
                    values.append(predicate)
                elif predicate is True:
                    values.append(self.evaluate(expr.args[2], row, group))
            if op == "comprehension":
                return values
            fn = expr.value[0]
            if fn == "any":
                return True if True in values else None if None in values else False
            if fn == "all":
                return False if False in values else None if None in values else True
            if fn == "none":
                return False if True in values else None if None in values else True
            return False if values.count(True) > 1 else None if None in values else values.count(True) == 1
        if op == "case":
            base, choices, otherwise = expr.args
            reference = self.evaluate(base, frame, group) if base else None
            for condition, value in choices:
                tested = self.evaluate(condition, frame, group)
                matched = reference is not None and tested is not None and reference == tested if base else bool_value(tested) is True
                if matched:
                    return self.evaluate(value, frame, group)
            return self.evaluate(otherwise, frame, group)
        if op == "exists":
            return bool(self.run(expr.value, [frame]))
        if op in {"call", "aggregate"}:
            name = str(expr.value).lower()
            if name in AGGREGATES:
                if group is None:
                    raise QueryError("aggregate_outside_projection")
                if name in {'percentilecont','percentiledisc'}:
                    fraction = self.evaluate(expr.args[1], frame)
                    if isinstance(fraction,bool) or not isinstance(fraction,(int,float,Decimal)) or not 0<=fraction<=1:
                        raise QueryError('percentile_fraction_requires_0_to_1')
                values = []
                for row in group:
                    self.budget.check()
                    self.current_reads.extend(row.selection)
                    value, operand_reads = (1, []) if expr.args[0].op == "star" else self.measured(expr.args[0], row)
                    self.current_reads.extend(operand_reads)
                    values.append(value)
                    # OPTIONAL MATCH contributes a null binding when no edge
                    # matched. Collecting that empty set is known; a missing
                    # property on an existing record remains unknown evidence.
                    path = property_path(expr.args[0])
                    empty_binding = path is not None and row.values.get(path[0]) is None
                    if (name != "count" and value is None and not empty_binding
                            and any(key and self.graph.property(node, key) is None for node, key in operand_reads)):
                        self.unknown_operands += 1
                values = [value for value in values if value is not None]
                if op == "aggregate":
                    unique = {}
                    for value in values:
                        unique.setdefault(frozen(value), value)
                    values = list(unique.values())
                if name == "count":
                    return len(values)
                if name == "collect":
                    return values
                if name == "sum" and not values:
                    return 0
                if not values:
                    return None
                if name in {"min", "max"}:
                    return (min if name == "min" else max)(values)
                if any(not isinstance(value, (int, float, Decimal)) or isinstance(value, bool) for value in values):
                    raise QueryError("aggregate_requires_numbers")
                if any(isinstance(value, Decimal) for value in values):
                    values = [Decimal(str(value)) for value in values]
                if name in {'percentilecont', 'percentiledisc'}:
                    values.sort()
                    if name == 'percentiledisc':
                        return values[max(0, math.ceil(fraction * len(values)) - 1)]
                    position = float(fraction) * (len(values) - 1)
                    lower = math.floor(position)
                    upper = math.ceil(position)
                    weight = Decimal(str(position - lower)) if isinstance(values[lower], Decimal) else position - lower
                    return values[lower] + (values[upper] - values[lower]) * weight
                total = sum(values)
                if name == "sum":
                    return total
                mean = total / len(values)
                if name == "avg":
                    return mean
                denominator = len(values) - (name == "stdev")
                if denominator <= 0:
                    return 0.0
                variance = sum((value - mean) ** 2 for value in values) / denominator
                return variance.sqrt() if isinstance(variance, Decimal) else math.sqrt(variance)
            args = [self.evaluate(arg, frame, group) for arg in expr.args]
            try:
                return self.function(name, args)
            except (TypeError, ValueError, IndexError, OverflowError, AttributeError) as exc:
                raise QueryError(f"invalid_function_arguments: {name}: {exc}") from exc
        raise QueryError(f"unsupported_expression: {op}")

    def function(self, name, args):
        """Implement only pure documented functions; no I/O or arbitrary dispatch."""
        if name == "coalesce":
            return next((value for value in args if value is not None), None)
        if any(value is None for value in args):
            return None
        if name in {'datetime', 'date', 'duration', 'duration.between', 'timestamp'}:
            from .cypher_temporal import temporal
            return temporal(name, args, self.query_time)
        value = args[0]
        if name in {'infra.dbm','infra.milliwatts'}:
            if isinstance(value,bool) or not isinstance(value,(int,float,Decimal)):
                raise ValueError('optical power requires a number in the declared input unit')
            if name=='infra.dbm':
                return 10*math.log10(value) if value>0 else None
            try:
                return 10**(float(value)/10)
            except OverflowError:
                return None
        if name == 'infra.percent':
            if any(not isinstance(x, (int, float, Decimal)) or isinstance(x, bool) for x in args):
                raise ValueError('infra.percent requires numbers')
            return value / args[1] * 100 if args[1] != 0 else None
        if name == "size":
            return len(value)
        if name == "length":
            return len(value.relationships) if isinstance(value, GraphPath) else len(value)
        if name == "head":
            return value[0] if value else None
        if name == "last":
            return value[-1] if value else None
        if name == "properties":
            if isinstance(value, Node):
                self.current_reads.extend((value, key) for key in self.graph.schema.kinds[value.kind]["fields"])
            return {key: self.graph.property(value, key) for key in self.graph.schema.kinds[value.kind]["fields"]} if isinstance(value, Node) else dict(value.value) if isinstance(value, Relationship) else dict(value)
        if name == "keys":
            if not isinstance(value, (Node, Relationship, dict)):
                raise QueryError("keys_requires_map_or_record")
            return list(self.graph.schema.kinds[value.kind]["fields"]) if isinstance(value, Node) else list(value.value) if isinstance(value, Relationship) else list(value)
        if name == "labels":
            return [value.kind]
        if name == "type":
            return value.type
        if name == "nodes":
            return list(value.nodes)
        if name == "relationships":
            return list(value.relationships)
        if name == "startnode":
            return value.start
        if name == "endnode":
            return value.end
        if name == "elementid":
            return repr(value.uid)
        if name == "infra.entityref":
            if not isinstance(value, Node):
                raise QueryError("infra.entityRef_requires_node")
            from .retained_values import node_identity
            self.current_reads.append((value, "key"))
            identity = node_identity(value, self.graph)
            return identity[0] if identity is not None else None
        if name in {"tolower", "toupper", "trim", "ltrim", "rtrim"}:
            if not isinstance(value, str):
                raise QueryError("string_function_requires_string")
            return {"tolower": str.lower, "toupper": str.upper, "trim": str.strip, "ltrim": str.lstrip, "rtrim": str.rstrip}[name](value)
        if name == "tostring":
            return str(value).lower() if type(value) is bool else str(value)
        if name in {"tointeger", "tofloat", "toboolean"}:
            try:
                if name == "tointeger":
                    return int(value)
                if name == "tofloat":
                    return float(value)
                return value if type(value) is bool else {"true": True, "false": False}.get(str(value).lower())
            except (ValueError, TypeError):
                return None
        if name in {"abs", "ceil", "ceiling", "floor", "sqrt", "round", 'log', 'log10', 'exp'}:
            if not isinstance(value, (int, float, Decimal)) or isinstance(value, bool):
                raise QueryError("numeric_function_requires_number")
            if name in {'log','log10'} and value <= 0 or name=='sqrt' and value < 0:
                return None
            return round(value, args[1] if len(args) > 1 else 0) if name == "round" else {
                "abs": abs, "ceil": math.ceil, "ceiling": math.ceil, "floor": math.floor, "sqrt": math.sqrt,
                'log': math.log, 'log10': math.log10, 'exp': math.exp}[name](value)
        if name == "substring":
            return value[args[1]:args[1]+args[2]] if len(args) == 3 else value[args[1]:]
        if name == "split":
            return value.split(args[1])
        if name == "replace":
            return value.replace(args[1], args[2])
        if name == "reverse":
            return value[::-1]
        if name == "range":
            start, end = args[:2]
            step = args[2] if len(args) == 3 else 1
            if any(type(item) is not int for item in (start, end, step)) or step == 0:
                raise QueryError("range_requires_integer_bounds_and_nonzero_step")
            values = []
            for item in range(start, end + (1 if step > 0 else -1), step):
                self.budget.check()
                values.append(item)
                if len(values) > self.budget.limits.max_rows:
                    raise QueryError("range_result_row_limit")
            return values
        if name == "infra.incidr":
            if not isinstance(value, str) or not isinstance(args[1], str):
                raise QueryError("infra.inCidr_requires_address_and_CIDR_strings")
            try:
                return ipaddress.ip_interface(str(value)).ip in ipaddress.ip_network(args[1], strict=False)
            except ValueError:
                return None
        if name == "infra.perf":
            from nerdush.observations.perfdata import parse_perf_data
            if isinstance(value, Node):
                value = value.value
            if not isinstance(value, (str, dict)):
                raise QueryError("infra.perf_requires_performance_data_and_metric_name")
            parsed = parse_perf_data(value) if isinstance(value, str) else value
            metric = parsed.get(args[1])
            return metric.get("value") if isinstance(metric, dict) else getattr(metric, "value", None)
        raise QueryError(f"unsupported_function: {name}")

    def measured(self, expr, frame, group=None, *, retain_containers=True):
        """Capture operand lineage for one expression without leaking another cell."""
        previous = self.current_reads
        self.current_reads = []
        value = self.evaluate(expr, frame, group)
        reads = list(dict.fromkeys(self.current_reads))
        for node, field_name in reads:
            declared = self.graph.schema.kinds.get(node.kind, {}).get("fields", {}).get(field_name, {}).get("type", "").removesuffix("?")
            collection = collection_type(declared)
            child = collection[1] if collection else declared
            if retain_containers or child not in self.graph.schema.kinds:
                self.dependency_reads.add((node, field_name))
        self.current_reads = previous
        return value, reads

    def column_metadata(self, expression, frame):
        """Carry measurement identity through aliases, never through display labels."""
        if expression.op == 'map':
            fields = {key: self.column_metadata(value, frame) for key, value in expression.args}
            return {'record_fields': fields,
                    'source_backed': any(value.get('source_backed') for value in fields.values())}
        if expression.op in {'slice', 'index'}:
            source = self.column_metadata(expression.args[0], frame)
            if expression.op == 'index' and expression.args[1].op == 'literal':
                key = expression.args[1].value
                if isinstance(key, str):
                    return source.get('record_fields', {}).get(key, {})
            return source
        if expression.op in {"call", "aggregate"} and str(expression.value).lower() == "count":
            argument = expression.args[0]
            if argument.op != "star":
                value = self.evaluate(argument, frame)
                metadata = self.column_metadata(argument, frame)
                kind = value.kind if isinstance(value, Node) else metadata.get("kind")
                return {"derived": True, "source_backed": bool(kind), "unit": "count", "aggregation": {
                    "function": "count", "kind": kind, "distinct": expression.op == "aggregate"}}
            return {"derived": True, "source_backed": False, "unit": "count", "aggregation": {"function": "count", "kind": "row"}}
        if expression.op in {"call", "aggregate"} and str(expression.value).lower() == "collect":
            return {**self.column_metadata(expression.args[0], frame), "derived": True,
                    "map_values": any(node.op == "map" for node in walk(expression.args[0]))}
        if expression.op in {'call', 'aggregate'} and str(expression.value).lower() in AGGREGATES:
            source = self.column_metadata(expression.args[0], frame)
            result = {'derived': True, 'source_backed': bool(source.get('source_backed')),
                      'aggregation': {'function': str(expression.value).lower(),
                                      'input_field': source.get('field')},
                      'operands': [source]}
            if source.get('unit'):
                result['unit'] = source['unit']
            return result
        if expression.op == "variable":
            return frame.semantics.get(expression.value, {})
        if expression.op == "property":
            owner = self.evaluate(expression.args[0], frame)
            if isinstance(owner, Node):
                spec = self.graph.schema.kinds.get(owner.kind, {}).get("fields", {}).get(expression.value, {})
                metadata = dict(spec.get("column_semantics", {"kind": owner.kind, "field": expression.value,
                                                              "unknown_values": spec.get("unknown_values", [])}))
                if spec.get("unit"):
                    metadata.setdefault("unit", spec["unit"])
                if owner.origin is None and owner.host is not None:
                    metadata.setdefault("source_backed", True)
                return metadata
            parent = expression.args[0]
            result = self.column_metadata(parent, frame)
            if expression.value in result.get('record_fields', {}):
                return result['record_fields'][expression.value]
            if result.get('temporal_type') in {'datetime','date','duration','duration.between'}:
                result = dict(result)
                unit = ('second' if expression.value in {'seconds', 'totalSeconds'} else
                        'unix_second' if expression.value == 'epochSeconds' else
                        'unix_millisecond' if expression.value == 'epochMillis' else None)
                if unit:
                    result['unit'] = unit
                return result
        if expression.op == "call" and str(expression.value).lower() == "infra.perf":
            metric = self.evaluate(expression.args[1], frame)
            if isinstance(metric, str):
                source = self.column_metadata(expression.args[0], frame)
                raw = self.evaluate(expression.args[0], frame)
                if isinstance(raw, Node):
                    raw = raw.value
                from nerdush.observations.perfdata import parse_perf_data
                parsed = parse_perf_data(raw) if isinstance(raw, str) else raw
                observation = parsed.get(metric) if isinstance(parsed, dict) else None
                unit = observation.get("unit") if isinstance(observation, dict) else getattr(observation, "unit", None)
                return {"measurement": {"metric": metric, "source_unit": unit,
                                        "source_backed": bool(source.get("source_backed")) and source.get("field") == "perf_data"}}
        return self.derived_metadata(expression, frame)

    def derived_metadata(self, expression, frame):
        """Describe arithmetic operands without assigning source-field identity."""
        def children(value):
            if isinstance(value,Expr):
                yield value
            elif isinstance(value,tuple):
                for child in value:
                    yield from children(child)
        arguments = list(children(expression.args))
        operands = [self.column_metadata(arg, frame) for arg in arguments]
        result = {'source_backed': any(x.get('source_backed') for x in operands), 'derived': True}
        if operands:
            result['operands'] = [{key: value for key, value in operand.items() if key != 'operands'}
                                  for operand in operands]
        units = [x.get('unit') or x.get('measurement', {}).get('unit') for x in operands]
        units = ['byte' if x=='bytes' else 'second' if x=='s' else x for x in units]
        unit = None
        if expression.op == 'binary' and expression.value in {'+', '-'}:
            known = {x for x in units if x}
            if len(known) == 1 and all(unit or argument.op=='literal' for unit,argument in zip(units,arguments,strict=True)):
                unit = next(iter(known))
        elif expression.op == 'binary' and expression.value in {'*', '/'} and len(units) == 2:
            left, right = units
            if expression.value == '*':
                unit = left if not right else right if not left else None
            elif left and left == right:
                unit = 'ratio'
            elif left and not right:
                unit = left
            elif left in {'byte', 'bytes', 'bit'} and right in {'second', 's'}:
                unit = ('byte' if left == 'bytes' else left) + '_per_second'
        elif expression.op == 'unary' and expression.value in {'+', '-'} and units:
            unit = units[0]
        elif expression.op == 'call':
            name = str(expression.value).lower()
            if name in {'abs','ceil','ceiling','floor','round','tointeger','tofloat','head','last'} and units:
                unit = units[0]
            if name == 'infra.percent':
                unit = 'percent'
            if name == 'timestamp':
                unit = 'unix_millisecond'
            if name in {'datetime','date','duration','duration.between'}:
                result['temporal_type'] = name
            if name in {'infra.dbm','infra.milliwatts'}:
                unit = 'decibel_milliwatt' if name=='infra.dbm' else 'milliwatt'
        if unit:
            result['unit'] = unit
        return result

    def filter(self, frames, predicate):
        """Treat null as unselected and report predicate uncertainty separately."""
        if predicate is None:
            return frames
        selected = []
        for frame in frames:
            value, reads = self.measured(predicate, frame)
            if bool_value(value) is True:
                frame.selection.extend(reads)
                selected.append(frame)
            elif value is None:
                self.unknown_filters += 1
        return selected

    def matches_node(self, node, pattern, frame):
        """Match node labels, existing bindings and property equalities exactly."""
        if node is None or not isinstance(node, Node):
            return False
        if pattern.labels and any(label != node.kind for label in pattern.labels):
            return False
        if pattern.name in frame.values and frame.values[pattern.name] != node:
            return False
        for key, expression in pattern.properties:
            wanted = self.evaluate(expression, frame)
            value = self.graph.property(node, key)
            self.dependency_reads.add((node, key))
            if value is None or wanted is None or value != wanted:
                return False
        return True

    def seeds(self, pattern, frame, predicate):
        """Use property postings before scanning rows when equality is indexable."""
        if pattern.name in frame.values:
            return [frame.values[pattern.name]]
        self.scanned_labels.update(pattern.labels or ("*",))
        candidates = self.graph.scan(pattern.labels[0] if pattern.labels else None)
        constraints = [(key, expression, False) for key, expression in pattern.properties]
        def equalities(expr):
            """Extract only conjunctions whose rejected rows cannot match WHERE."""
            if expr and expr.op == "binary" and expr.value == "AND":
                yield from equalities(expr.args[0])
                yield from equalities(expr.args[1])
            elif expr and expr.op == "binary" and expr.value == "=":
                for left, right in (expr.args, tuple(reversed(expr.args))):
                    path = property_path(left)
                    if path and path[0] == pattern.name and path[1] and all(
                            node.op != "variable" or node.value in frame.values for node in walk(right)):
                        yield ".".join(path[1]), right, False
            elif expr and expr.op == "binary" and expr.value == "IN":
                left, right = expr.args
                path = property_path(left)
                if path and path[0] == pattern.name and path[1] and all(
                        node.op != "variable" or node.value in frame.values for node in walk(right)):
                    yield ".".join(path[1]), right, True
        constraints.extend(equalities(predicate))
        bundle = getattr(self.graph.snapshot, "indexes", None)
        if bundle is None or not constraints or not pattern.labels:
            return candidates
        selected_ids, indexed_ids = None, set()
        for path, scope in bundle.scopes.items():
            if scope.kind != pattern.labels[0] or not self.graph.canonical(path):
                continue
            ids = None
            indexed_ids.update(id(row[0]) for row in scope.rows)
            for key, expr, membership in constraints:
                index = scope.fields.get(key)
                if index is None or collection_type(index.declared) or not index.supports("=", scope.scalar_types):
                    continue
                value = self.evaluate(expr, frame)
                try:
                    if membership:
                        if not isinstance(value, (list, tuple)):
                            continue
                        found = set().union(*(index.postings.get(item, set()) for item in value if item is not None)) | (scope.universe - index.present)
                    else:
                        found = (index.postings.get(value, set()) | (scope.universe - index.present)) if value is not None else scope.universe
                except TypeError:
                    continue
                ids = set(found) if ids is None else ids & found
                marker = f"{path}:{key}"
                if marker not in self.graph.metrics["indexed_fields"]:
                    self.graph.metrics["indexed_fields"].append(marker)
            if ids is not None:
                values = {id(scope.rows[index][0]) for index in ids}
                selected_ids = values if selected_ids is None else selected_ids | values
        if selected_ids is not None:
            candidates = [node for node in candidates if id(node.value) in selected_ids or id(node.value) not in indexed_ids]
        return candidates

    def pattern(self, pattern, frame, predicate=None):
        """Enumerate complete pattern matches with relationship-unique paths."""
        first = pattern.nodes[0]
        results = []
        def rejected(row, expression):
            """Push down only fully bound conjuncts; retain unknown predicate inputs.

            This is an execution optimization over the supplied expression,
            independent of domain, names and the model's interpretation.
            """
            if expression is None:
                return False
            if expression.op == "binary" and expression.value == "AND":
                return any(rejected(row, item) for item in expression.args)
            nodes = tuple(walk(expression))
            if any(item.op in {"exists", "aggregate"} or
                   item.op == "variable" and item.value not in row.values for item in nodes):
                return False
            return self.measured(expression, row)[0] is False

        def advance(position, current, row, nodes, rels, used):
            """Expand adjacency with an explicit work deadline and no silent quota."""
            self.budget.check()
            if rejected(row, predicate):
                return
            if position == len(pattern.relationships):
                if pattern.name:
                    row = row.bind(pattern.name, GraphPath(tuple(nodes), tuple(rels)))
                results.append(row)
                return
            relation = pattern.relationships[position]
            target = pattern.nodes[position+1]
            maximum = relation.maximum
            peer_hosts = None
            if ("LLDP" in relation.types and not relation.variable
                    and position + 1 < len(pattern.relationships)):
                containment = pattern.relationships[position + 1]
                owner = pattern.nodes[position + 2]
                if (containment.direction == "in" and set(containment.types) <= {"HAS_PORT", "HAS_INTERFACE"}
                        and "Host" in owner.labels):
                    peer_hosts = {candidate for candidate in self.seeds(owner, row, predicate)
                                  if self.matches_node(candidate, owner, row)
                                  and not rejected(row.bind(owner.name, candidate), predicate)}
            def paths(node, traversed, visited, reached):
                """Enumerate bounded or finite relationship-unique variable paths."""
                self.budget.check()
                depth = len(traversed)
                if depth >= relation.minimum and self.matches_node(node, target, row):
                    child = row.bind(target.name, node) if target.name else row
                    dependencies = [(edge.start, path) for edge in traversed
                                    for path in edge.value.get("observation_paths", [])]
                    if dependencies:
                        child = Frame(dict(child.values), dict(child.reads),
                                      list(dict.fromkeys([*child.selection, *dependencies])),
                                      dict(child.semantics), set(child.targets))
                    if relation.name:
                        value = list(traversed) if relation.variable else traversed[0]
                        if relation.name in child.values and child.values[relation.name] != value:
                            return
                        child = child.bind(relation.name, value)
                    advance(position+1, node, child, nodes + reached, rels + traversed, used | visited)
                if maximum is not None and depth >= maximum:
                    return
                for edge, peer in self.graph.neighbors(node, relation.types, relation.direction, peer_hosts=peer_hosts):
                    self.budget.check()
                    if edge.uid in used or edge.uid in visited:
                        continue
                    if any(self.graph.property(edge, key) != self.evaluate(value, row)
                           for key, value in relation.properties):
                        continue
                    paths(peer, traversed + [edge], visited | {edge.uid}, reached + [peer])
            paths(current, [], set(), [])
        for node in self.seeds(first, frame, predicate):
            self.budget.check()
            if self.matches_node(node, first, frame):
                row = frame.bind(first.name, node) if first.name else frame
                advance(0, node, row, [node], [], set())
        return results

    def projection(self, frames, data, *, materialize_nodes=True):
        """Group complete inputs, project, deduplicate, sort, then page explicitly."""
        projections, distinct, order, skip, limit, predicate = data
        has_aggregate = any(aggregated(expr) for expr, _ in projections)
        groups = []
        if has_aggregate:
            grouping = [(expr, label) for expr, label in projections if not aggregated(expr)]
            buckets = {}
            for frame in frames:
                key = tuple(frozen(self.measured(expr, frame)[0]) for expr, _ in grouping)
                buckets.setdefault(key, []).append(frame)
            if not grouping and not frames:
                buckets[()] = []
            groups = list(buckets.values())
        else:
            groups = [[frame] for frame in frames]
        projected = []
        for group in groups:
            self.budget.check()
            source = group[0] if group else Frame()
            values, reads, semantics = {}, {}, {}
            for expr, label in projections:
                if expr.op == "star":
                    values.update(source.values)
                    reads.update(source.reads)
                    semantics.update(source.semantics)
                else:
                    before = self.unknown_operands
                    value, evidence = self.measured(expr, source, group if has_aggregate else None,
                                                    retain_containers=materialize_nodes)
                    if has_aggregate and not aggregated(expr):
                        # A grouping value represents every row in its bucket.
                        # Retaining only the representative row's reads would
                        # identify an arbitrary member as the whole group.
                        evidence = list(dict.fromkeys([
                            *evidence,
                            *(read for member in group[1:]
                              for read in self.measured(expr, member)[1]),
                        ]))
                    if aggregated(expr) and self.unknown_operands > before:
                        self.aggregate_coverage.setdefault(label, {"unknown": 0})["unknown"] += self.unknown_operands - before
                    if isinstance(value, Node) and materialize_nodes:
                        evidence.append((value, ""))
                    values[label], reads[label] = value, evidence
                    if metadata := self.column_metadata(expr, source):
                        semantics[label] = metadata
            selection = list(dict.fromkeys(read for frame in group for read in frame.selection))
            targets = {target for frame in group for target in frame.targets}
            projected.append((Frame(values, reads, selection, semantics, targets), source))
        if distinct:
            unique = {}
            for frame, source in projected:
                key = frozen(frame.values)
                if key not in unique:
                    unique[key] = (frame, source)
                else:
                    previous = unique[key][0]
                    for label in frame.reads:
                        previous.reads.setdefault(label, []).extend(frame.reads[label])
                    previous.selection.extend(frame.selection)
            projected = list(unique.values())
        if predicate:
            selected_ids = {id(frame) for frame in self.filter([frame for frame, _ in projected], predicate)}
            projected = [(frame, source) for frame, source in projected if id(frame) in selected_ids]
        self.matched = len(projected)
        self._matched_frames = [frame for frame, _ in projected]
        for expression, descending in reversed(order):
            decorated = []
            for frame, source in projected:
                scope = Frame({**source.values, **frame.values}, {**source.reads, **frame.reads}, frame.selection)
                value = self.measured(expression, scope)[0]
                if isinstance(value, (Node, Relationship, dict, list, tuple)):
                    raise QueryError("ORDER_BY_requires_scalar")
                # Ascending places null last; descending places null first.
                key = (value is None, 0 if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool) else 1,
                       value if value is not None else 0)
                decorated.append((key, frame, source))
            try:
                projected = [(frame, source) for _, frame, source in sorted(decorated, key=lambda item: item[0], reverse=descending)]
            except TypeError as exc:
                raise QueryError("ORDER_BY_requires_compatible_scalar_values") from exc
        bounds = []
        for expr in (skip, limit):
            value = self.evaluate(expr, Frame()) if expr is not None else None
            if value is not None and (type(value) is not int or value < 0):
                raise QueryError("SKIP_LIMIT_require_nonnegative_integer")
            bounds.append(value)
        start, count = bounds
        start = start or 0
        result = projected[start:] if count is None else projected[start:start+count]
        self.limited |= len(result) < len(projected)
        return [frame for frame, _ in result]

    def run(self, query, inherited=None):
        """Execute every pipeline and combine UNION branches with exact semantics."""
        combined, matched_values = [], []
        for branch_index, branch in enumerate(query.branches):
            frames = list(inherited) if inherited is not None else [Frame()]
            for clause in branch:
                self.budget.check()
                if clause.kind in {"match", "optional"}:
                    patterns, predicate = clause.data
                    next_frames = []
                    for frame in frames:
                        matches = [frame]
                        for pattern in patterns:
                            matches = [matched for row in matches for matched in self.pattern(pattern, row, predicate)]
                        matches = self.filter(matches, predicate)
                        if not matches and clause.kind == "optional":
                            missing = frame
                            for pattern in patterns:
                                for node in pattern.nodes:
                                    if node.name and node.name not in frame.values:
                                        missing = missing.bind(node.name, None)
                                for rel in pattern.relationships:
                                    if rel.name and rel.name not in frame.values:
                                        missing = missing.bind(rel.name, None)
                                if pattern.name:
                                    missing = missing.bind(pattern.name, None)
                            matches = [missing]
                        next_frames.extend(matches)
                    frames = next_frames
                elif clause.kind == "unwind":
                    expr, name = clause.data
                    next_frames = []
                    for frame in frames:
                        values, reads = self.measured(expr, frame, retain_containers=False)
                        if not values:
                            self.dependency_reads.update(reads)
                        if values is not None:
                            if not isinstance(values, (list, tuple)):
                                raise QueryError("UNWIND_requires_list")
                            for value in values:
                                self.budget.check()
                                child = frame.bind(name, value, reads)
                                child.semantics[name] = self.column_metadata(expr, frame)
                                next_frames.append(child)
                    frames = next_frames
                elif clause.kind in {"return", "with"}:
                    # WITH passes node identity into the next stage. It does
                    # not read every attribute or attach all sibling origins.
                    frames = self.projection(frames, clause.data, materialize_nodes=clause.kind == 'return')
                elif clause.kind == "call":
                    name, args, yields, predicate = clause.data
                    materialized = self.procedures.get(id(clause))
                    if materialized is None:
                        raise QueryError(f"procedure_not_prepared: {name}")
                    next_frames = []
                    for frame in frames:
                        reads = []
                        if callable(materialized):
                            values = []
                            for argument in args:
                                value, operands = self.measured(argument, frame)
                                values.append(value)
                                reads.extend(operands)
                            returned_rows = materialized(values)
                        else:
                            returned_rows = materialized
                        for returned in returned_rows:
                            self.budget.check()
                            row = frame
                            for source, alias in yields or tuple((key, key) for key in returned):
                                if source == "*":
                                    for key, value in returned.items():
                                        row = row.bind(key, value, reads)
                                else:
                                    row = row.bind(alias, returned.get(source), reads)
                            next_frames.append(row)
                    frames = self.filter(next_frames, predicate)
                elif clause.kind == "subquery":
                    next_frames = []
                    for frame in frames:
                        for returned in self.run(clause.data, [frame]):
                            next_frames.append(Frame({**frame.values, **returned.values}, {**frame.reads, **returned.reads},
                                                     [*frame.selection, *returned.selection], {**frame.semantics, **returned.semantics}, frame.targets | returned.targets))
                    frames = next_frames
            combined.extend(frames)
            matched_values.extend(frozen(frame.values) for frame in (self._matched_frames
                                  if branch and branch[-1].kind in {"return", "with"} else frames))
            if branch_index and not query.union_all[branch_index-1]:
                matched_values = list(dict.fromkeys(matched_values))
                unique = {}
                for frame in combined:
                    key = frozen(frame.values)
                    if key not in unique:
                        unique[key] = frame
                    else:
                        for label, reads in frame.reads.items():
                            unique[key].reads.setdefault(label, []).extend(reads)
                combined = list(unique.values())
        self.matched = len(matched_values)
        return combined

    def result(self, frames):
        """Serialize full results and expose limits, null coverage and graph access."""
        if len(frames) > self.budget.limits.max_rows:
            raise QueryError("result_row_limit")
        rows = [{label: serialize(value, self.budget) for label, value in frame.values.items()} for frame in frames]
        from .retained_values import merge_shape, value_shape, node_identity, value_references
        graph_value_schema = {}
        entity_references = {}
        entity_locators = {}
        graph_entity_references = {}
        for index, frame in enumerate(frames):
            merge_shape(graph_value_schema, value_shape(frame.values, self.budget))
            anchors = list(value_references(frame.values, self.graph, reference_sources=self.reference_sources))
            if anchors:
                graph_entity_references[str(index)] = anchors
                entity_references.update((entry["reference"], entry["generation"]) for entry in anchors)
                entity_locators.update((entry["reference"], entry["locators"]) for entry in anchors if entry.get("locators"))
            for entries in frame.reads.values():
                bindings = {}
                for node, _ in entries:
                    self.budget.check()
                    if isinstance(node, Node) and (identity := node_identity(node, self.graph)) is not None:
                        bindings.setdefault(node.kind, {})[identity] = node
                # A summary depending on many objects does not identify one
                # object. Explicitly returned Node collections retain all refs.
                for candidates in bindings.values():
                    if len(candidates) != 1:
                        continue
                    identity, node = next(iter(candidates.items()))
                    entity_references[identity[0]] = identity[1]
                    if node.kind == "Host":
                        from .identity import host_identity_evidence
                        evidence = {key: value for key, value in host_identity_evidence(node.value).items() if value}
                        if evidence:
                            entity_locators[identity[0]] = evidence
        labels = list(rows[0]) if rows else []
        field_counts, semantics = {}, {}
        for label in labels:
            missing = sum(row[label] is None for row in rows)
            uncertain, origins = 0, {}
            for frame in frames:
                for node, key in frame.reads.get(label, []):
                    spec = self.graph.schema.kinds.get(node.kind, {}).get("fields", {}).get(key, {})
                    if spec.get("type") in self.graph.schema.kinds:
                        continue
                    origin = spec.get("column_semantics", {"kind": node.kind, "field": key,
                                                          "unknown_values": spec.get("unknown_values", [])})
                    if origin.get("kind") and origin.get("field"):
                        origins[(origin["kind"], origin["field"])] = origin
                if frame.values.get(label) is not None and any(
                        frame.values[label] in self.graph.schema.kinds.get(node.kind, {}).get("fields", {}).get(key, {}).get("unknown_values", [])
                        for node, key in frame.reads.get(label, [])):
                    uncertain += 1
            field_counts[label] = {"known": len(rows) - missing - uncertain, "unknown": missing + uncertain,
                                   "present": len(rows) - missing, "missing": missing, "uncertain": uncertain}
            declared = [frame.semantics.get(label, {}) for frame in frames]
            # Operand lineage is not the type/identity of a computed result.
            # In particular count(p) may depend on a Host.name predicate, but
            # its output must never become a host grouping column.
            if len(origins) == 1 and not any(item.get("derived") for item in declared):
                semantics[label] = next(iter(origins.values()))
            record_kinds = set()
            if all(frame.values.get(label) is None or isinstance(frame.values[label], Node) for frame in frames):
                for frame in frames:
                    value = frame.values.get(label)
                    if isinstance(value, Node) and value.kind in self.graph.schema.schema.kinds:
                        record_kinds.add(value.kind)
                    elif isinstance(value, Node):
                        record_kinds.update(metadata["record_kind"]
                            for node, key in frame.reads.get(label, [])
                            if (metadata := self.graph.schema.kinds.get(node.kind, {}).get("fields", {}).get(key, {}).get("column_semantics", {})).get("record_kind"))
            if len(record_kinds) == 1:
                semantics[label] = {"record_kind": next(iter(record_kinds))}
            members = [item for frame in frames for item in (frame.values.get(label) or [])
                       if isinstance(item, Node)] if all(frame.values.get(label) is None or isinstance(frame.values[label], list) for frame in frames) else []
            if members and len({item.kind for item in members}) == 1 and all(
                    isinstance(item, Node) for frame in frames for item in frame.values.get(label) or []):
                kind = members[0].kind
                semantics.setdefault(label, {}).update(collection_kind=kind,
                    record_fields={key: {"kind": kind, "field": key, **spec.get("column_semantics", {})}
                                   for key, spec in self.graph.schema.kinds[kind]["fields"].items()})
            if declared and all(value == declared[0] for value in declared) and declared[0]:
                semantics.setdefault(label, {}).update(declared[0])
            scopes = {"source_patch" if "sources" in node.path.split(".") else "canonical"
                      for frame in frames for node, _ in frame.reads.get(label, [])}
            if scopes:
                semantics.setdefault(label, {})["source_scope"] = next(iter(scopes)) if len(scopes) == 1 else "mixed"
            owners = sorted({type(node.host).__name__ for frame in frames
                             for node, _ in frame.reads.get(label, []) if node.host is not None})
            if owners:
                semantics.setdefault(label, {})["owner_kinds"] = owners
            spec = dict(semantics.get(label, {}))
            if spec:
                semantics[label] = spec
            # A field type is not an object identity. Pin an ordered projection
            # to the actual owner/component read in every row, using no values
            # or captions. Missing/ambiguous/derived origins prove no equality.
            spec.pop("object_scope", None)
            if spec.get("kind") and spec.get("field") and not spec.get("derived"):
                digest = hashlib.sha256()
                for frame in frames:
                    objects = {node.uid for node, _ in frame.reads.get(label, [])
                               if node.kind == spec["kind"]}
                    if len(objects) != 1:
                        break
                    digest.update(repr(next(iter(objects))).encode("utf-8"))
                    digest.update(b"\0")
                else:
                    spec["object_scope"] = digest.hexdigest()
            nodes = [frame.values[label] for frame in frames if isinstance(frame.values.get(label), Node)]
            if nodes and len(nodes) == len(frames) and len({node.kind for node in nodes}) == 1:
                record_fields = {key: spec["column_semantics"] for key, spec in self.graph.schema.kinds[nodes[0].kind]["fields"].items()
                                 if spec.get("column_semantics")}
                if record_fields:
                    semantics.setdefault(label, {})["record_fields"] = record_fields
        missing = [label for label in labels if field_counts[label]["unknown"] or label in self.aggregate_coverage]
        complete = not self.graph.issues and not self.unknown_filters and not missing
        return {"rows": rows, "columns": labels, "query_language": "cypher",
                "graph_value_schema": graph_value_schema,
                "entity_references": entity_references,
                "entity_locators": entity_locators,
                "graph_entity_references": graph_entity_references,
                "query_complete": complete, "execution_status": "complete", "column_semantics": semantics,
                "source": "topology", "issues": list(self.graph.issues), "selection_limited": self.limited,
                "matched_row_count": self.matched, "execution_metrics": self.graph.metrics,
                "target_coverage": sorted({target for frame in frames for target in frame.targets}),
                "coverage": {"objects": "partial" if self.graph.issues else "complete",
                             "fields": "partial" if missing else "complete",
                             "predicates": "partial" if self.unknown_filters else "complete",
                             "missing_fields": missing, "unknown_filters": self.unknown_filters,
                             "aggregate_operands": self.aggregate_coverage, "field_counts": field_counts,
                             "details": {"fields": field_counts}},
                "_frames": frames}
