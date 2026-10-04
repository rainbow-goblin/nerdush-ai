"""Bounded deterministic relational queries over one resident topology2 graph.

The executor validates every path before reading data, pins one generation and
materializes Live observations once per owner. It never evaluates caller code,
guesses graph edges, mutates the snapshot or reads a different topology.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal, localcontext
from functools import cmp_to_key
from typing import Any
from uuid import uuid4

from .metrics import MetricSet
from .query_schema import QuerySchema, collection_type
from .repository import Topology2Repository, Topology2Unavailable

UNKNOWN = object()
UNARY = {"not", "exists", "is_null", "len", "lower"}
BINARY = {
    "eq",
    "ne",
    "gt",
    "ge",
    "lt",
    "le",
    "in",
    "contains",
    "starts_with",
    "ends_with",
    "add",
    "sub",
    "mul",
    "div",
}
AGGREGATES = {"count", "count_distinct", "sum", "avg", "min", "max", "collect"}


class QueryError(ValueError):
    """An actionable invalid query, incompatible operation or exhausted budget."""


class ExecutionLimit(QueryError):
    """A fatal execution bound; never downgrade it to an ordinary missing value."""


@dataclass(frozen=True)
class Bound:
    """A typed row binding with its original collection key."""

    value: Any
    kind: str
    key: Any = None


def segments(path: Any) -> list[str | int]:
    """Parse dotted field paths or unambiguous literal JSON segment arrays."""
    parts = path.split(".") if isinstance(path, str) else path
    if (
        not isinstance(parts, list)
        or not parts
        or any(type(x) not in {str, int} or x == "" for x in parts)
    ):
        raise QueryError(
            "path must be nonempty dotted text or an array of string/integer segments"
        )
    return parts


def shape(value: Any, allowed: set[str], required: set[str]) -> None:
    """Reject typos and incomplete syntax instead of silently ignoring options."""
    if not isinstance(value, dict) or set(value) - allowed or required - set(value):
        raise QueryError(
            f"expected object with required {sorted(required)}, allowed {sorted(allowed)}"
        )


class Evaluator:
    """Validate and execute a query inside Snapshot.request's synchronous consumer."""

    def __init__(self, schema: QuerySchema, limits: Any, *, live_enabled: bool) -> None:
        self.schema, self.limits, self.live_enabled = schema, limits, live_enabled
        self.work = 0
        self.started = time.monotonic()
        self.observations: dict[int, Any] = {}
        self.uses_live = False
        self.issues: dict[str, dict[str, Any]] = {}
        self.provenance: list[dict[str, Any]] = []
        self.coverage = {
            "base_rows": 0,
            "matched_rows": 0,
            "unknown_filters": 0,
            "unknown_joins": 0,
        }
        self.aggregate_coverage: list[dict[str, Any]] = []

    def tick(self) -> None:
        """Bound CPU work and elapsed time, including serialization and joins."""
        self.work += 1
        if (
            self.work > self.limits.max_work
            or time.monotonic() - self.started > self.limits.timeout_seconds
        ):
            raise ExecutionLimit(
                "execution_limit: narrow pre_where, joins or projection; no partial totals were returned"
            )

    def issue(self, path: str, reason: str) -> None:
        """Retain distinct gaps with occurrence counts instead of repeated payloads."""
        key = f"{path}:{reason}"
        item = self.issues.setdefault(
            key, {"path": path, "reason": reason, "occurrences": 0}
        )
        item["occurrences"] += 1

    def path_type(self, path: Any, scope: dict[str, str]) -> str:
        """Check all segments against declared types even when the graph is empty."""
        parts = segments(path)
        if parts[0] not in scope:
            raise QueryError(f"unknown alias {parts[0]!r}; available: {sorted(scope)}")
        kind = scope[parts[0]]
        wildcard = False
        for index, part in enumerate(parts[1:], 1):
            if index == 1 and part in {"$key", "$value"}:
                kind = "any" if part == "$key" else kind
                continue
            collection = collection_type(kind)
            if collection:
                if (
                    collection[0] == "list"
                    and part != "*"
                    and not (type(part) is int and part >= 0)
                ):
                    raise QueryError(
                        f"{path}: list requires * or a nonnegative integer segment"
                    )
                if collection[0] == "map" and not isinstance(part, str):
                    raise QueryError(f"{path}: map requires an exact string key or *")
                wildcard |= part == "*"
                kind = collection[1]
            elif kind == "any":
                raise QueryError(f"{path}: cannot traverse an untyped key/literal")
            elif part in self.schema.kinds.get(kind, {}).get("fields", {}):
                self.uses_live |= (kind, part) in self.schema.live_fields
                kind = self.schema.kinds[kind]["fields"][part]["type"]
            elif (
                kind == "MetricSet"
                and isinstance(part, str)
                and not part.startswith("_")
            ):
                kind = "Metric"
            else:
                choices = list(self.schema.kinds.get(kind, {}).get("fields", {}))
                raise QueryError(
                    f"{path}: {kind} has no field {part!r}; available: {choices}"
                )
        return f"list[{kind}]" if wildcard else kind

    def expression(self, expr: Any, scope: dict[str, str], depth: int = 0) -> str:
        """Validate recursive expressions and correlated collection scopes."""
        self.tick()
        if depth > self.limits.max_depth:
            raise QueryError("expression nesting exceeds max_depth")
        if not isinstance(expr, dict):
            raise QueryError("expression must be an object")
        if set(expr) == {"path"}:
            if len(segments(expr["path"])) > self.limits.max_depth:
                raise QueryError("path exceeds max_depth")
            return self.path_type(expr["path"], scope)
        if set(expr) == {"literal"}:
            try:
                json.dumps(expr["literal"], allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise QueryError("literal must be finite JSON") from exc
            return "any"
        op = expr.get("op")
        if not isinstance(op, str):
            raise QueryError("expression op must be text")
        if op in {"any", "all", "none"}:
            shape(
                expr,
                {"op", "collection", "as", "where"},
                {"op", "collection", "as", "where"},
            )
            kind = self.expression(expr["collection"], scope, depth + 1)
            element = collection_type(kind)
            if not element:
                raise QueryError(
                    "quantifier collection must have a declared collection type"
                )
            alias = self.alias(expr["as"], scope)
            self.expression(expr["where"], {**scope, alias: element[1]}, depth + 1)
            return "bool"
        shape(expr, {"op", "args"}, {"op", "args"})
        args = expr["args"]
        if not isinstance(args, list) or not (
            op in UNARY
            and len(args) == 1
            or op in BINARY
            and len(args) == 2
            or op in {"and", "or"}
            and len(args) >= 2
            or op == "coalesce"
            and len(args) >= 1
        ):
            raise QueryError(f"unsupported operator or arity: {op}")
        for arg in args:
            self.expression(arg, scope, depth + 1)
        return "any"

    @staticmethod
    def alias(alias: Any, scope: dict[str, Any]) -> str:
        """Require explicit unique aliases; no shadowing or private identifiers."""
        if (
            not isinstance(alias, str)
            or not alias.isidentifier()
            or alias.startswith("_")
            or alias in scope
        ):
            raise QueryError(f"alias must be a unique public identifier: {alias!r}")
        return alias

    def source_type(self, source: Any, scope: dict[str, str]) -> str:
        """Type a graph root or a collection path in a previously bound alias."""
        if isinstance(source, dict) and set(source) == {"root"}:
            root = source["root"]
            if not isinstance(root, str):
                raise QueryError("root must be text")
            if root == "graph":
                return "Snapshot"
            if root not in self.schema.roots:
                raise QueryError(
                    f"unknown root {root!r}; available: graph, {list(self.schema.roots)}"
                )
            return self.schema.roots[root]["type"]
        shape(source, {"path"}, {"path"})
        return self.path_type(source["path"], scope)

    def validate(self, query: dict[str, Any]) -> None:
        """Validate the whole pipeline before any network property can activate."""
        shape(
            query,
            {
                "operation",
                "from",
                "pre_where",
                "joins",
                "where",
                "select",
                "group_by",
                "aggregates",
                "having",
                "distinct",
                "order_by",
                "page_size",
            },
            {"operation", "from"},
        )
        source = query["from"]
        shape(source, {"root", "as"}, {"root", "as"})
        kind = self.source_type({"root": source["root"]}, {})
        element = collection_type(kind)
        scope = {self.alias(source["as"], {}): element[1] if element else kind}
        if "pre_where" in query:
            self.expression(query["pre_where"], scope)
        joins = query.get("joins", [])
        if not isinstance(joins, list) or len(joins) > self.limits.max_depth:
            raise QueryError("joins must be a bounded list")
        for join in joins:
            shape(join, {"from", "as", "type", "on"}, {"from", "as"})
            if join.get("type", "inner") not in {"inner", "left"}:
                raise QueryError("join type must be inner or left")
            if not isinstance(join["from"], dict):
                raise QueryError("join from must be a root/path object")
            if "root" in join["from"] and "on" not in join:
                raise QueryError("cross-root joins require an explicit on predicate")
            kind = self.source_type(join["from"], scope)
            element = collection_type(kind)
            scope[self.alias(join["as"], scope)] = element[1] if element else kind
            if "on" in join:
                self.expression(join["on"], scope)
        if "where" in query:
            self.expression(query["where"], scope)
        grouped = "group_by" in query or "aggregates" in query
        if grouped and "select" in query:
            raise QueryError("use either select or group_by/aggregates")
        names: set[str] = set()
        for key in ("group_by", "aggregates") if grouped else ("select",):
            specs = query.get(key, [])
            if not isinstance(specs, list):
                raise QueryError(f"{key} must be a list")
            for spec in specs:
                shape(
                    spec,
                    {"name", "op", "value"}
                    if key == "aggregates"
                    else {"name", "value"},
                    {"name", "op"} if key == "aggregates" else {"name", "value"},
                )
                name = spec["name"]
                if not isinstance(name, str) or not name or name in names:
                    raise QueryError("projection names must be nonempty and unique")
                names.add(name)
                if key == "aggregates" and (
                    spec["op"] not in AGGREGATES
                    or spec["op"] != "count"
                    and "value" not in spec
                ):
                    raise QueryError("invalid aggregate or missing value expression")
                if "value" in spec:
                    self.expression(spec["value"], scope)
        if not names:
            raise QueryError("provide select or group_by/aggregates columns")
        # Projected rows are typed by the actual column names, never by arbitrary attributes.
        self.schema.kinds["QueryRow"] = {
            "fields": {name: {"type": "any"} for name in names}
        }
        if "having" in query:
            self.expression(query["having"], {"r": "QueryRow"})
        if "distinct" in query and type(query["distinct"]) is not bool:
            raise QueryError("distinct must be boolean")
        if not isinstance(query.get("order_by", []), list):
            raise QueryError("order_by must be a list")
        for order in query.get("order_by", []):
            shape(order, {"column", "direction"}, {"column"})
            if order["column"] not in names or order.get("direction", "asc") not in {
                "asc",
                "desc",
            }:
                raise QueryError(
                    "order_by requires a projected column and asc/desc direction"
                )

    def live(self, owner: Any, path: str) -> Any:
        """Read a fresh observation once per owner for this query, retaining gaps."""
        key = id(owner)
        if key not in self.observations:
            if not self.live_enabled:
                self.issue(path, "checkmk source disabled")
                self.observations[key] = UNKNOWN
            else:
                if len(self.observations) >= self.limits.max_live_reads:
                    raise QueryError(
                        "live_read_limit: narrow pre_where or Live projection"
                    )
                self.tick()
                try:
                    observation = owner.live
                    self.observations[key] = observation
                    identity = {
                        name: object.__getattribute__(owner, name)
                        for name in ("name", "checkmk_host_name", "checkmk_description")
                        if name in {field.name for field in fields(owner)}
                    }
                    self.provenance.append(
                        {
                            "owner": type(owner).__name__,
                            "identity": identity,
                            "observed_at": getattr(observation, "observed_at", None),
                            "sources": self.serialize(
                                getattr(observation, "sources", ())
                            ),
                            "issues": self.serialize(
                                getattr(observation, "issues", ())
                            ),
                        }
                    )
                except ExecutionLimit:
                    raise
                except (RuntimeError, ValueError, OSError) as exc:
                    self.observations[key] = UNKNOWN
                    self.issue(path, f"Live unavailable: {exc}")
        return self.observations[key]

    def read(self, value: Any, kind: str, parts: list, path: str) -> Any:
        """Traverse only validated fields and exact keys, without incidental Live reads."""
        self.tick()
        if not parts:
            return value
        if value is UNKNOWN:
            return UNKNOWN
        if value is None:
            self.issue(path, "parent is null or unpopulated")
            return UNKNOWN
        part, *rest = parts
        collection = collection_type(kind)
        if collection:
            if part == "*":
                values = (
                    value.values()
                    if isinstance(value, Mapping)
                    else sorted(value, key=repr)
                    if isinstance(value, set)
                    else value
                )
                return [self.read(item, collection[1], rest, path) for item in values]
            try:
                item = (
                    sorted(value, key=repr)[part]
                    if isinstance(value, set)
                    else value[part]
                )
            except (KeyError, IndexError):
                self.issue(path, f"collection key absent: {part}")
                return UNKNOWN
            return self.read(item, collection[1], rest, path)
        field_spec = self.schema.kinds.get(kind, {}).get("fields", {}).get(part)
        if (kind, part) in self.schema.live_fields:
            observation = self.live(value, path)
            if part == "live":
                item = observation
            else:
                item = UNKNOWN if observation is UNKNOWN else getattr(observation, part)
        elif isinstance(value, MetricSet) and field_spec is None:
            try:
                item = value[part]
            except (KeyError, ValueError) as exc:
                self.issue(path, str(exc))
                return UNKNOWN
            field_spec = {"type": "Metric"}
        elif isinstance(value, dict):
            item = value.get(part, UNKNOWN)
        else:
            item = object.__getattribute__(
                value, "cls" if kind == "Controller" and part == "class" else part
            )
        if item is None or item is UNKNOWN:
            self.issue(
                path, "value unpopulated" if item is None else "value unavailable"
            )
            item = UNKNOWN
        return self.read(item, field_spec["type"], rest, path)

    def path(self, path: Any, row: dict[str, Bound]) -> Any:
        """Resolve one bound path, retaining the map key as a first-class value."""
        parts = segments(path)
        bound = row[parts[0]]
        tail = parts[1:]
        if tail and tail[0] == "$key":
            return bound.key
        if tail and tail[0] == "$value":
            tail = tail[1:]
        return self.read(bound.value, bound.kind, tail, str(path))

    @staticmethod
    def truth(value: Any) -> Any:
        """Require boolean predicates; null/UNKNOWN remain three-valued UNKNOWN."""
        if value is UNKNOWN or value is None:
            return UNKNOWN
        if type(value) is not bool:
            raise QueryError(
                "predicate must produce a boolean, not a scalar/collection"
            )
        return value

    @staticmethod
    def numeric(value: Any) -> Decimal:
        """Use exact decimals for arithmetic; reject booleans and nonfinite values."""
        if (
            type(value) not in {int, float, Decimal}
            or (isinstance(value, Decimal) and not value.is_finite())
            or (type(value) is float and not math.isfinite(value))
        ):
            raise QueryError("numeric operation requires finite numbers")
        return Decimal(str(value))

    def arithmetic(self, op: str, values: list[Decimal]) -> Decimal:
        """Preserve finite addition/multiplication digits; document rounded division."""
        width = (
            sum(
                len(value.as_tuple().digits) + abs(value.as_tuple().exponent)
                for value in values
            )
            + len(str(len(values)))
            + 2
        )
        if width > self.limits.max_result_bytes:
            raise ExecutionLimit("numeric_size_limit: narrow decimal magnitudes")
        with localcontext() as context:
            # Division may repeat forever; finite inputs/sums never round at 28 digits.
            context.prec = max(28, width)
            if op == "sum":
                return sum(values, Decimal(0))
            if op == "avg":
                return sum(values, Decimal(0)) / len(values)
            left, right = values
            return {
                "add": lambda: left + right,
                "sub": lambda: left - right,
                "mul": lambda: left * right,
                "div": lambda: left / right,
            }[op]()

    def eval(self, expr: dict, row: dict[str, Bound]) -> Any:
        """Evaluate the finite operator vocabulary, with correlated quantifiers."""
        self.tick()
        if "path" in expr:
            return self.path(expr["path"], row)
        if "literal" in expr:
            value = expr["literal"]
            if isinstance(value, dict) and set(value) == {"decimal"}:
                try:
                    result = Decimal(value["decimal"])
                    if result.is_finite():
                        return result
                except Exception as exc:
                    raise QueryError("invalid decimal literal") from exc
                raise QueryError("decimal literal must be finite")
            return value
        op = expr["op"]
        if op in {"any", "all", "none"}:
            values = self.eval(expr["collection"], row)
            if values is UNKNOWN or values is None:
                return UNKNOWN
            kind = self.expression(
                expr["collection"], {alias: value.kind for alias, value in row.items()}
            )
            results = []
            for bound in self.items(values, kind):
                test = self.truth(self.eval(expr["where"], {**row, expr["as"]: bound}))
                if op in {"any", "none"} and test is True:
                    return op == "any"
                if op == "all" and test is False:
                    return False
                results.append(test)
            if any(result is UNKNOWN for result in results):
                return UNKNOWN
            return op != "any"
        if op in {"and", "or", "coalesce"}:
            unknown = False
            for arg in expr["args"]:
                value = self.eval(arg, row)
                if op == "coalesce":
                    if value is not UNKNOWN and value is not None:
                        return value
                    unknown |= value is UNKNOWN
                    continue
                test = self.truth(value)
                if op == "and" and test is False or op == "or" and test is True:
                    return test
                unknown |= test is UNKNOWN
            if op == "coalesce":
                return UNKNOWN if unknown else None
            return UNKNOWN if unknown else op == "and"
        args = [self.eval(arg, row) for arg in expr["args"]]
        value = args[0]
        if op == "exists":
            return value is not UNKNOWN
        if op == "is_null":
            return UNKNOWN if value is UNKNOWN else value is None
        if any(arg is UNKNOWN or arg is None for arg in args):
            return UNKNOWN
        try:
            if op == "not":
                return not self.truth(value)
            if op == "len":
                if not isinstance(value, (Mapping, list, tuple, set, str)):
                    raise QueryError("len requires a collection or string")
                return len(value)
            if op == "lower":
                if not isinstance(value, str):
                    raise QueryError("lower requires text")
                return value.lower()
            left, right = args
            if op in {"add", "sub", "mul", "div"}:
                left, right = self.numeric(left), self.numeric(right)
                return self.arithmetic(op, [left, right])
            if op in {"gt", "ge", "lt", "le"}:
                if not (isinstance(left, str) and isinstance(right, str)):
                    left, right = self.numeric(left), self.numeric(right)
                return {
                    "gt": lambda: left > right,
                    "ge": lambda: left >= right,
                    "lt": lambda: left < right,
                    "le": lambda: left <= right,
                }[op]()
            if op in {"eq", "ne"}:
                if isinstance(left, (Mapping, list, tuple, set)) or isinstance(
                    right, (Mapping, list, tuple, set)
                ):
                    raise QueryError(
                        "compare collection items with quantifiers, not collection equality"
                    )
                equal = type(left) is type(right) and left == right
                if type(left) in {int, float, Decimal} and type(right) in {
                    int,
                    float,
                    Decimal,
                }:
                    equal = self.numeric(left) == self.numeric(right)
                return equal if op == "eq" else not equal
            if op == "in":
                return left in right
            if op == "contains":
                return right in left
            if op in {"starts_with", "ends_with"}:
                if not isinstance(left, str) or not isinstance(right, str):
                    raise QueryError("text matching requires two strings")
                return (
                    left.startswith(right)
                    if op == "starts_with"
                    else left.endswith(right)
                )
        except (TypeError, ArithmeticError) as exc:
            raise QueryError(f"incompatible values for {op}: {exc}") from exc
        raise QueryError(f"unsupported operation {op}")

    def items(self, value: Any, kind: str):
        """Enumerate a typed source with deterministic map/set ordering."""
        if value is UNKNOWN or value is None:
            return
        collection = collection_type(kind)
        if collection:
            pairs = (
                sorted(value.items(), key=lambda item: repr(item[0]))
                if isinstance(value, Mapping)
                else enumerate(
                    sorted(value, key=repr) if isinstance(value, set) else value
                )
            )
            for key, item in pairs:
                self.tick()
                yield Bound(item, collection[1], key)
        else:
            self.tick()
            yield Bound(value, kind)

    def source(
        self, source: dict, snapshot: Any, row: dict[str, Bound]
    ) -> tuple[Any, str]:
        """Read the pinned graph's root or a correlated collection path."""
        if "root" in source:
            root = source["root"]
            return (
                (snapshot, "Snapshot")
                if root == "graph"
                else (
                    object.__getattribute__(snapshot, root),
                    self.schema.roots[root]["type"],
                )
            )
        return self.path(source["path"], row), self.path_type(
            source["path"], {alias: bound.kind for alias, bound in row.items()}
        )

    def rows(self, query: dict, snapshot: Any):
        """Stream joins and filters so row/CPU limits precede materialization."""
        source, kind = self.source({"root": query["from"]["root"]}, snapshot, {})

        def joined(row: dict, position: int):
            self.tick()
            joins = query.get("joins", [])
            if position == len(joins):
                if self.keep(query.get("where"), row):
                    yield row
                return
            join = joins[position]
            value, declared = self.source(join["from"], snapshot, row)
            matched = False
            for bound in self.items(value, declared):
                candidate = {**row, join["as"]: bound}
                if self.keep(join.get("on"), candidate, join=True):
                    matched = True
                    yield from joined(candidate, position + 1)
            if not matched and join.get("type", "inner") == "left":
                element = collection_type(declared)
                yield from joined(
                    {
                        **row,
                        join["as"]: Bound(
                            UNKNOWN, element[1] if element else declared, UNKNOWN
                        ),
                    },
                    position + 1,
                )

        for bound in self.items(source, kind):
            self.coverage["base_rows"] += 1
            row = {query["from"]["as"]: bound}
            if self.keep(query.get("pre_where"), row):
                yield from joined(row, 0)

    def keep(self, expr: Any, row: dict, *, join: bool = False) -> bool:
        """Count UNKNOWN predicates without presenting them as false source facts."""
        value = True if expr is None else self.truth(self.eval(expr, row))
        if value is UNKNOWN:
            self.coverage["unknown_joins" if join else "unknown_filters"] += 1
        return value is True

    def serialize(self, value: Any, depth: int = 0) -> Any:
        """Return complete declared static data; never expand virtual Live fields."""
        self.tick()
        if depth > self.limits.max_depth:
            raise QueryError("serialization_limit: select a deeper/narrower branch")
        if value is UNKNOWN or value is None:
            return None
        if isinstance(value, Decimal):
            return {"decimal": str(value)}
        if isinstance(value, MetricSet):
            return {
                name: self.serialize(getattr(value, name), depth + 1)
                for name in ("raw", "observations", "issues")
            }
        if is_dataclass(value):
            kind = type(value).__name__
            result = {}
            for field in fields(value):
                name = (
                    "class"
                    if kind == "Controller" and field.name == "cls"
                    else field.name
                )
                if name in self.schema.kinds.get(kind, {}).get("fields", {}):
                    result[name] = self.serialize(
                        object.__getattribute__(value, field.name), depth + 1
                    )
            return result
        if isinstance(value, Mapping):
            # Run's compound keys cannot be flattened into lossy strings.
            if any(not isinstance(key, str) for key in value):
                return [
                    {
                        "key": self.serialize(key, depth + 1),
                        "value": self.serialize(item, depth + 1),
                    }
                    for key, item in value.items()
                ]
            return {key: self.serialize(item, depth + 1) for key, item in value.items()}
        if isinstance(value, (tuple, list, set)):
            return [
                self.serialize(item, depth + 1)
                for item in (
                    sorted(value, key=repr) if isinstance(value, set) else value
                )
            ]
        if type(value) in {str, int, float, bool}:
            return value
        raise QueryError(f"undeclared output value {type(value).__name__}")

    def aggregate(self, query: dict, rows: list[dict]) -> list[dict]:
        """Group correlated rows and retain the known/unknown input counts."""
        groups: OrderedDict[str, tuple[dict, list]] = OrderedDict()
        if not query.get("group_by"):
            groups["[]"] = ({}, [])
        for row in rows:
            values = {
                spec["name"]: self.eval(spec["value"], row)
                for spec in query.get("group_by", [])
            }
            key = json.dumps(self.serialize(values), sort_keys=True, ensure_ascii=False)
            groups.setdefault(key, (values, []))[1].append(row)
        result = []
        for index, (keys, members) in enumerate(groups.values()):
            item = dict(keys)
            for spec in query.get("aggregates", []):
                values = (
                    [self.eval(spec["value"], row) for row in members]
                    if "value" in spec
                    else [1] * len(members)
                )
                known = [
                    value
                    for value in values
                    if value is not UNKNOWN and value is not None
                ]
                op = spec["op"]
                self.aggregate_coverage.append(
                    {
                        "group": index,
                        "column": spec["name"],
                        "inputs": len(values),
                        "known": len(known),
                        "omitted": len(values) - len(known),
                    }
                )
                if op == "count":
                    value = len(known)
                elif op == "count_distinct":
                    value = len(
                        {
                            json.dumps(self.serialize(value), sort_keys=True)
                            for value in known
                        }
                    )
                elif op == "collect":
                    value = values
                elif not known:
                    value = None
                elif op in {"sum", "avg"}:
                    value = self.arithmetic(
                        op, [self.numeric(value) for value in known]
                    )
                elif op == "min":
                    value = min(known)
                else:
                    value = max(known)
                item[spec["name"]] = value
            result.append(item)
        return result

    def execute(self, snapshot: Any, query: dict) -> dict:
        """Materialize only a validated bounded result, with no misleading totals."""
        self.validate(query)
        rows = []
        for row in self.rows(query, snapshot):
            if len(rows) >= self.limits.max_rows:
                raise QueryError(
                    "row_limit: narrow joins/pre_where; no partial totals were returned"
                )
            rows.append(row)
        self.coverage["matched_rows"] = len(rows)
        if "aggregates" in query or "group_by" in query:
            projected = self.aggregate(query, rows)
        else:
            projected = [
                {
                    spec["name"]: self.eval(spec["value"], row)
                    for spec in query["select"]
                }
                for row in rows
            ]
        projected = [
            row
            for row in projected
            if self.keep(query.get("having"), {"r": Bound(row, "QueryRow")})
        ]
        if query.get("distinct"):
            seen = set()
            distinct = []
            for row in projected:
                key = json.dumps(
                    self.serialize(row), sort_keys=True, ensure_ascii=False
                )
                if key not in seen:
                    distinct.append(row)
                    seen.add(key)
            projected = distinct

        def compare(left: dict, right: dict) -> int:
            self.tick()
            for spec in query.get("order_by", []):
                a, b = left[spec["column"]], right[spec["column"]]
                absent_a, absent_b = (
                    a is UNKNOWN or a is None,
                    b is UNKNOWN or b is None,
                )
                if absent_a or absent_b:
                    if absent_a != absent_b:
                        return 1 if absent_a else -1
                    continue
                try:
                    order = (a > b) - (a < b)
                except TypeError as exc:
                    raise QueryError(
                        "sorting requires comparable scalar column values"
                    ) from exc
                if order:
                    return -order if spec.get("direction", "asc") == "desc" else order
            return 0

        if query.get("order_by"):
            projected.sort(key=cmp_to_key(compare))
        return {
            "rows": self.serialize(projected),
            "query_complete": not self.issues
            and not self.coverage["unknown_filters"]
            and not self.coverage["unknown_joins"],
            "coverage": {
                **self.coverage,
                "result_rows": len(projected),
                "work": self.work,
            },
            "issues": list(self.issues.values()),
            "live_provenance": self.provenance,
            "aggregate_coverage": self.aggregate_coverage,
        }


class QueryReader:
    """Apply the query's network budget to actual named reads, including sources."""

    def __init__(self, reader: Any, limits: Any) -> None:
        self.reader, self.limits = reader, limits
        self.catalogue, self.timeout_seconds = reader.catalogue, reader.timeout_seconds
        self.reads = 0

    async def run(self, *args: Any, **kwargs: Any) -> Any:
        """Count underlying reads before submitting them to the existing reader."""
        self.reads += 1
        if self.reads > self.limits.max_live_reads:
            raise ExecutionLimit(
                "live_read_limit: narrow owners or source component projections"
            )
        return await self.reader.run(*args, **kwargs)


class GraphQueryService:
    """Own bounded, scope-isolated cursors for exact materialized query results."""

    def __init__(self, repository: Topology2Repository, limits: Any) -> None:
        self.repository, self.limits = repository, limits
        self.schema = QuerySchema(repository.reader.catalogue)
        self.cursors: OrderedDict[str, tuple[float, str, list[dict], dict]] = (
            OrderedDict()
        )
        self.results: OrderedDict[str, tuple[float, str, dict]] = OrderedDict()
        self.active_scopes: set[str] = set()
        self.pending_results: dict[str, int] = {}

    def begin_scope(self, scope: str) -> None:
        """Retain this bounded turn's results through slow model calls."""
        self.active_scopes.add(scope)

    def result(self, reference: str, *, scope: str) -> dict:
        """Read a materialized selection for presentation, never recollect Live."""
        entry = self.results.get(reference)
        if entry is None or entry[1] != scope or (scope not in self.active_scopes and time.monotonic() >= entry[0]):
            raise QueryError("result_expired_or_unknown")
        return entry[2]

    def release(self, scope: str) -> None:
        """Drop all selections once the owning turn has been persisted."""
        self.active_scopes.discard(scope)
        for registry in (self.results, self.cursors):
            for key, entry in list(registry.items()):
                if entry[1] == scope:
                    del registry[key]

    async def query(
        self,
        request: dict,
        *,
        scope: str,
        static_enabled: bool = True,
        live_enabled: bool = True,
    ) -> dict:
        """Route schema, query and continuation without implicit static refresh."""
        try:
            if not isinstance(request, dict):
                raise QueryError("request must be a JSON object")
            operation = request.get("operation", "query")
            if operation == "schema":
                shape(request, {"operation", "kinds"}, {"operation"})
                document = self.schema.document()
                if "kinds" in request:
                    if not isinstance(request["kinds"], list) or any(
                        kind not in document["kinds"] for kind in request["kinds"]
                    ):
                        raise QueryError("kinds must list declared type names")
                    document = {
                        **document,
                        "kinds": {
                            kind: document["kinds"][kind] for kind in request["kinds"]
                        },
                    }
                return document
            if not static_enabled:
                return {
                    "error": "source_disabled",
                    "source": "cache",
                    "query_complete": False,
                }
            now = time.monotonic()
            for key, entry in list(self.cursors.items()):
                if now >= entry[0] and entry[1] not in self.active_scopes:
                    del self.cursors[key]
            for key, entry in list(self.results.items()):
                if now >= entry[0] and entry[1] not in self.active_scopes:
                    del self.results[key]
            if operation == "continue":
                shape(request, {"operation", "cursor"}, {"operation", "cursor"})
                token, separator, offset = str(request["cursor"]).partition(":")
                cursor = self.cursors.get(token)
                if cursor is None or cursor[1] != scope:
                    raise QueryError(
                        "cursor_expired_or_unknown: rerun the original query"
                    )
                _, _, pages, metadata = cursor
                if (
                    not separator
                    or not offset.isdecimal()
                    or not 0 < int(offset) < len(pages)
                ):
                    raise QueryError("invalid cursor page")
                index = int(offset)
                if metadata.get("live_provenance") and not live_enabled:
                    return {
                        "error": "source_disabled",
                        "source": "checkmk",
                        "query_complete": False,
                    }
                return self.page(token, pages, metadata, index)
            if operation != "query":
                raise QueryError("operation must be schema, query or continue")
            if scope in self.active_scopes and (
                sum(entry[1] == scope for entry in self.results.values())
                + self.pending_results.get(scope, 0)
            ) >= self.limits.max_retained_results:
                raise QueryError("result_retention_limit: reuse the retained results; this turn cannot materialize another selection")
            page_size = request.get("page_size", self.limits.page_size)
            if (
                type(page_size) is not int
                or not 1 <= page_size <= self.limits.page_size
            ):
                raise QueryError(f"page_size must be 1..{self.limits.page_size}")
            resident = self.repository.capture()
            # Never reuse the mutable projected QueryRow type between concurrent requests.
            evaluator = Evaluator(
                QuerySchema(self.repository.reader.catalogue),
                self.limits,
                live_enabled=live_enabled,
            )
            reader = QueryReader(self.repository.reader, self.limits)
            normalized = {**request, "operation": "query"}
            evaluator.validate(normalized)
            active_turn = scope in self.active_scopes
            self.pending_results[scope] = self.pending_results.get(scope, 0) + 1
            try:
                if evaluator.uses_live and live_enabled:
                    result = await resident.snapshot.request(
                        reader, evaluator.execute, normalized
                    )
                else:
                    # Static queries do not activate request-time Live bindings.
                    result = await asyncio.to_thread(
                        evaluator.execute, resident.snapshot, normalized
                    )
            finally:
                remaining = self.pending_results[scope] - 1
                if remaining:
                    self.pending_results[scope] = remaining
                else:
                    del self.pending_results[scope]
            if active_turn and scope not in self.active_scopes:
                raise QueryError("request_scope_closed")
            result["coverage"]["live_source_reads"] = reader.reads
            result.update(
                generation=resident.generation, collected_at=resident.collected_at
            )
            encoded = json.dumps(
                result, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            )
            if len(encoded.encode("utf-8")) > self.limits.max_result_bytes:
                raise QueryError(
                    "result_size_limit: select narrower fields/branches; no data was silently truncated"
                )
            rows = result.pop("rows")
            pages: list[dict] = []
            batch: list[dict] = []
            size = 0
            for index, row in enumerate(rows):
                text = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                if len(text) > self.limits.page_chars:
                    if batch:
                        pages.append({"rows": batch})
                        batch, size = [], 0
                    for offset in range(0, len(text), self.limits.page_chars):
                        pages.append(
                            {
                                "rows": [],
                                "row_fragment": {
                                    "row": index,
                                    "offset": offset,
                                    "total_chars": len(text),
                                    "json_text": text[
                                        offset : offset + self.limits.page_chars
                                    ],
                                },
                            }
                        )
                else:
                    if batch and (
                        len(batch) >= page_size
                        or size + len(text) > self.limits.page_chars
                    ):
                        pages.append({"rows": batch})
                        batch, size = [], 0
                    batch.append(row)
                    size += len(text)
            if batch or not pages:
                pages.append({"rows": batch})
            token = uuid4().hex
            result_ref = f"topology2:{token}"
            result["result_ref"] = result_ref
            while len(self.results) >= self.limits.max_retained_results:
                expired = next((key for key, entry in self.results.items() if entry[1] not in self.active_scopes), None)
                if expired is None:
                    # Active turns are bounded by the application's request semaphore;
                    # never evict another turn's still-needed selection.
                    break
                del self.results[expired]
                self.cursors.pop(expired.removeprefix("topology2:"), None)
            self.results[result_ref] = (
                time.monotonic() + self.limits.cursor_ttl_seconds,
                scope,
                {**result, "rows": rows},
            )
            if len(pages) > 1:
                self.cursors[token] = (
                    time.monotonic() + self.limits.cursor_ttl_seconds,
                    scope,
                    pages,
                    result,
                )
            return self.page(token, pages, result, 0)
        except (QueryError, Topology2Unavailable) as exc:
            return {
                "error": str(exc),
                "query_complete": False,
                "delivery_complete": True,
                "rows": [],
            }
        except (TypeError, KeyError, RecursionError) as exc:
            return {
                "error": f"invalid_request: {exc}",
                "query_complete": False,
                "delivery_complete": True,
                "rows": [],
            }

    def page(self, token: str, pages: list[dict], metadata: dict, index: int) -> dict:
        """Advance a cursor without any graph or source access."""
        next_index = index + 1
        more = next_index < len(pages)
        return {
            **metadata,
            **pages[index],
            "page": index + 1,
            "pages": len(pages),
            "delivery_complete": not more,
            "next_cursor": f"{token}:{next_index}" if more else None,
        }
