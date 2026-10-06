"""Read a pinned topology object using a small, non-executable LQL extension."""

from __future__ import annotations

import ast
import json
import operator
import re
import time
from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal
from typing import Any


class QueryError(ValueError):
    """An invalid query or explicit resource bound; never a truncated success."""


def plain(value: Any, *, guard=None, depth=0, max_depth=None) -> Any:
    """Serialize declared static fields without touching virtual Live properties."""
    if guard:
        guard()
    if max_depth is not None and depth > max_depth:
        raise QueryError("result_depth_limit: select narrower fields")
    def child(v):
        """Carry traversal bounds into every serialized child."""
        return plain(v, guard=guard, depth=depth + 1, max_depth=max_depth)
    if is_dataclass(value):
        return {f.name: child(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, dict):
        return {str(k): child(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [child(v) for v in value]
    if isinstance(value, Decimal):
        return {"decimal": str(value)}
    return value


def member(value: Any, name: str) -> Any:
    """Allow declared fields and mapping keys, never methods or Python internals."""
    if name.startswith("_"):
        raise QueryError("private_fields_unavailable")
    if value is None:
        return None
    if is_dataclass(value):
        if name not in {f.name for f in fields(value)}:
            raise QueryError(f"unknown_static_field: {type(value).__name__}.{name}")
        return getattr(value, name)
    if isinstance(value, dict):
        return value.get(name)
    raise QueryError(f"field_requires_record: {name}")


@dataclass(frozen=True, slots=True)
class OwnerContext:
    """Preserve a nested record's host and original collection key."""
    host: Any
    key: Any = None


class Expression:
    """Interpret field paths and bounded arithmetic without eval or executable calls."""

    def __init__(self, text: str, schema, kind: str):
        """Parse a supported expression and verify its declared paths."""
        self.text = text.strip()
        try:
            self.tree = ast.parse(self.text, mode="eval").body
        except SyntaxError as exc:
            raise QueryError(f"invalid_expression: {self.text}") from exc
        self._validate(self.tree, schema, kind)

    def _validate(self, node, schema, kind):
        """Validate paths even when every corresponding value is missing."""
        if isinstance(node, (ast.Name, ast.Attribute)):
            parts, current = [], node
            while isinstance(current, ast.Attribute):
                parts.insert(0, current.attr)
                current = current.value
            if not isinstance(current, ast.Name):
                raise QueryError("only_declared_field_paths_are_available")
            parts.insert(0, current.id)
            schema.validate_path(kind, parts)
        elif isinstance(node, ast.Constant) and isinstance(node.value, (int, float, str, bool, type(None))):
            pass
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod)):
            self._validate(node.left, schema, kind)
            self._validate(node.right, schema, kind)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            self._validate(node.operand, schema, kind)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id == "len" and len(node.args) == 1 and not node.keywords):
            self._validate(node.args[0], schema, kind)
        else:
            raise QueryError("unsupported_expression: use fields, len(collection), or arithmetic")

    def value(self, record, host):
        """Propagate missing data through calculations rather than converting it to zero."""
        def read(node):
            """Read an AST node using only explicit field and arithmetic operations."""
            if isinstance(node, ast.Name):
                if node.id == "host":
                    return host.host
                if node.id == "key":
                    return host.key
                if node.id == "value":
                    if is_dataclass(record) and "value" in {f.name for f in fields(record)}:
                        return member(record, "value")
                    return record
                return member(record, node.id)
            if isinstance(node, ast.Attribute):
                return member(read(node.value), node.attr)
            if isinstance(node, ast.Constant):
                return node.value
            if isinstance(node, ast.Call):
                value = read(node.args[0])
                if value is None:
                    return None
                if not isinstance(value, (dict, list, tuple, set, frozenset, str)):
                    raise QueryError("len_requires_collection")
                return len(value)
            if isinstance(node, ast.UnaryOp):
                value = read(node.operand)
                return None if value is None else (-value if isinstance(node.op, ast.USub) else value)
            left, right = read(node.left), read(node.right)
            if left is None or right is None:
                return None
            if not isinstance(left, (int, float, Decimal)) or not isinstance(right, (int, float, Decimal)):
                raise QueryError("arithmetic_requires_numbers")
            if isinstance(node.op, (ast.Div, ast.Mod)) and right == 0:
                return None
            fn = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
                  ast.Div: operator.truediv, ast.Mod: operator.mod}[type(node.op)]
            return fn(left, right)
        return read(self.tree)


def expressions(text: str) -> list[tuple[str, str]]:
    """Parse comma-separated expressions with optional AS aliases."""
    parts = text.split(",") if "," in text or re.search(r"\sAS\s", text, re.IGNORECASE) else text.split()
    result = []
    for part in parts:
        bits = re.split(r"\s+AS\s+", part.strip(), flags=re.IGNORECASE)
        expression = bits[0]
        label = bits[1] if len(bits) == 2 else expression
        if not expression or len(bits) > 2 or not label:
            raise QueryError("invalid_column")
        result.append((expression, label))
    if len({label for _, label in result}) != len(result):
        raise QueryError("duplicate_result_columns")
    return result


def condition(text: str, schema, kind: str):
    """Compile a comparison; None means unknown, never a match."""
    match = re.fullmatch(r"(.+?)\s+(exists|!exists|>=|<=|!=|=|>|<|~~|~)\s*(.*)", text)
    if not match:
        raise QueryError("invalid_filter")
    path, op, literal = match.groups()
    expression = Expression(path, schema, kind)
    if op in {"exists", "!exists"}:
        if literal:
            raise QueryError("exists_has_no_value")
        return lambda r, h: (expression.value(r, h) is not None) == (op == "exists")
    try:
        expected = json.loads(literal)
    except ValueError:
        expected = literal
    def compare(record, host):
        """Evaluate a typed comparison with unknown-value propagation."""
        value = expression.value(record, host)
        if value is None:
            return None
        if op in {"~", "~~"}:
            if op == "~~":
                return str(expected).casefold() in str(value).casefold()
            return str(expected) in str(value)
        try:
            return {"=": operator.eq, "!=": operator.ne, ">": operator.gt,
                    ">=": operator.ge, "<": operator.lt, "<=": operator.le}[op](value, expected)
        except TypeError as exc:
            raise QueryError("filter_value_type_mismatch") from exc
    return compare


def execute(snapshot, query: str, schema, limits) -> dict:
    """Filter and aggregate the complete declared scope in a bounded worker."""
    started, visits = time.monotonic(), 0
    def check():
        """Stop traversal when the configured work or time budget is exhausted."""
        nonlocal visits
        visits += 1
        if visits > limits.max_graph_objects:
            raise QueryError("graph_object_limit")
        if time.monotonic() - started > limits.timeout_seconds:
            raise QueryError("query_timeout")
    serialize = lambda value: plain(value, guard=check, max_depth=limits.max_depth)
    lines = query.strip().splitlines()
    if not lines or not lines[0].startswith("GET "):
        raise QueryError("provide_GET_root_path")
    path = lines[0][4:].strip()
    if path == "schema":
        if len(lines) != 1:
            raise QueryError("schema_has_no_headers")
        return schema.document()
    if path.startswith("schema "):
        return schema.document(path[7:].split())
    segments = path.split(".")
    if len(segments) > limits.max_depth:
        raise QueryError("path_depth_limit")
    kind = schema.root_kind(segments)
    candidates = [(snapshot, OwnerContext(None))]
    for segment in segments:
        next_candidates = []
        for record, host in candidates:
            check()
            value = member(record, segment)
            children = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, (list, tuple, set)) else [(None, value)]
            for child_key, child in children:
                check()
                if child is not None:
                    next_candidates.append((child, OwnerContext(child if type(child).__name__ in {"Host", "MonitoringTarget"} else host.host, child_key)))
        candidates = next_candidates
    filters, stats, headers = [], [], {}
    for line in lines[1:]:
        name, separator, value = line.partition(":")
        if not separator:
            raise QueryError("each_line_requires_header")
        value = value.strip()
        if name == "Filter":
            filters.append(condition(value, schema, kind))
        elif name in {"And", "Or"}:
            try:
                count = int(value)
            except ValueError as exc:
                raise QueryError("invalid_filter_group") from exc
            if not 1 <= count <= len(filters):
                raise QueryError("invalid_filter_group")
            group, filters = filters[-count:], filters[:-count]
            def combine(record, host, group=group, conjunction=name == "And"):
                """Apply three-valued boolean logic to the preceding filter group."""
                values = [f(record, host) for f in group]
                decisive = not conjunction
                return decisive if decisive in values else None if None in values else not decisive
            filters.append(combine)
        elif name == "Negate":
            if value or not filters:
                raise QueryError("invalid_negate")
            previous = filters.pop()
            def negate(r, h, previous=previous):
                """Invert only known outcomes; unknown remains unknown."""
                v = previous(r, h)
                return None if v is None else not v
            filters.append(negate)
        elif name == "Stats":
            stats.append(value)
        elif name in {"Columns", "OrderBy", "Limit", "StatsGroupBy"}:
            if name in headers:
                raise QueryError(f"duplicate_header: {name}")
            headers[name] = value
        else:
            raise QueryError(f"unsupported_header: {name}")
    columns = [(Expression(e, schema, kind), label) for e, label in expressions(headers["Columns"])] if "Columns" in headers else []
    matching, unknown_filters = [], 0
    for record, host in candidates:
        check()
        values = [f(record, host) for f in filters]
        if False in values:
            continue
        if None in values:
            unknown_filters += 1
            continue
        matching.append((record, host))
    field_coverage = {}
    for expression, label in columns:
        known = 0
        for record, host in candidates:
            check()
            known += expression.value(record, host) is not None
        field_coverage[label] = {"known": known, "unknown": len(candidates) - known}
    coverage = {"inputs": len(candidates), "matched": len(matching), "unknown_filters": unknown_filters,
                "fields": field_coverage}
    if "OrderBy" in headers:
        for clause in reversed(headers["OrderBy"].split(",")):
            bits = clause.strip().rsplit(" ", 1)
            descending = len(bits) == 2 and bits[1].lower() == "desc"
            expression = bits[0] if len(bits) == 2 and bits[1].lower() in {"asc", "desc"} else clause.strip()
            expression = next((e.text for e, label in columns if label == expression), expression)
            expr = Expression(expression, schema, kind)
            def key(item, expr=expr):
                """Order scalars while keeping unknown values out of the known bucket."""
                v = expr.value(*item)
                return (v is None, 0 if isinstance(v, (int, float, Decimal)) else 1,
                        v if isinstance(v, (int, float, Decimal)) else str(v))
            # Keep unknowns last for both ascending and descending order.
            known = [item for item in matching if expr.value(*item) is not None]
            missing = [item for item in matching if expr.value(*item) is None]
            matching = sorted(known, key=key, reverse=descending) + missing
    if stats:
        groups = [(Expression(e, schema, kind), label) for e, label in expressions(headers.get("StatsGroupBy", ""))] if headers.get("StatsGroupBy") else []
        buckets = {}
        for record, host in matching:
            values = tuple(e.value(record, host) for e, _ in groups)
            try:
                buckets.setdefault(values, []).append((record, host))
            except TypeError as exc:
                raise QueryError("group_by_requires_scalar") from exc
        if not groups and not matching:
            buckets[()] = []
        plans = []
        for text in stats:
            bits = re.split(r"\s+AS\s+", text, flags=re.IGNORECASE)
            parts = bits[0].split(" ", 1)
            function = parts[0]
            if function not in {"count", "sum", "min", "max", "avg"} or (function != "count" and len(parts) != 2):
                raise QueryError("unsupported_statistic")
            expression = Expression(parts[1], schema, kind) if len(parts) == 2 else None
            if len(bits) > 2:
                raise QueryError("invalid_statistic_alias")
            plans.append((function, expression, bits[1] if len(bits) == 2 else bits[0]))
        names = [label for _, label in groups] + [label for _, _, label in plans]
        if len(set(names)) != len(names):
            raise QueryError("duplicate_result_columns")
        rows = []
        for group, items in buckets.items():
            check()
            row = dict(zip((label for _, label in groups), group, strict=True))
            for function, expression, label in plans:
                values = [expression.value(*item) for item in items] if expression else [1] * len(items)
                values = [v for v in values if v is not None]
                if function == "count":
                    row[label] = len(values)
                elif not values:
                    row[label] = None
                elif function == "sum":
                    row[label] = sum(values)
                elif function == "avg":
                    row[label] = sum(values) / len(values)
                else:
                    row[label] = (min if function == "min" else max)(values)
            rows.append(serialize(row))
    else:
        rows = []
        for record, host in matching:
            check()
            rows.append({label: serialize(e.value(record, host)) for e, label in columns} if columns else serialize(record) if is_dataclass(record) or isinstance(record, dict) else {"key": serialize(host.key), "value": serialize(record)})
            if len(rows) > limits.max_rows:
                raise QueryError("result_row_limit: narrow fields or use Stats")
    limited = False
    if "Limit" in headers:
        try:
            limit = int(headers["Limit"])
        except ValueError as exc:
            raise QueryError("Limit_requires_nonnegative_integer") from exc
        if limit < 0:
            raise QueryError("Limit_requires_nonnegative_integer")
        limited, rows = len(rows) > limit, rows[:limit]
    if len(rows) > limits.max_rows:
        raise QueryError("result_row_limit")
    return {"rows": rows, "query_language": "topology-lql", "query_complete": not snapshot.source_failures,
            "selection_limited": limited, "coverage": coverage, "source": "topology",
            "issues": [{"source": k, "error": v} for k, v in snapshot.source_failures.items()], "summaries": {}}
