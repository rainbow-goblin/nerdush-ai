"""Execute compatible LQL selections over static topology or materialized result rows."""
from __future__ import annotations

import logging
import math
from dataclasses import is_dataclass
from decimal import Decimal
from time import perf_counter

from .query_common import (
    OwnerContext,
    QueryError,
    WorkBudget,
    combine,
    group_count,
    member,
    negate,
    plain,
    scalar_key,
)
from .query_expressions import Expression, condition, expressions, split_top

logger = logging.getLogger(__name__)


def parse_headers(lines):
    """Separate framing from compilation and retain the order of stack operations."""
    headers, operations = {}, []
    for line in lines:
        name, separator, value = line.partition(":")
        if not separator:
            raise QueryError("each_line_requires_header")
        if name in {"Filter", "And", "Or", "Negate", "Stats", "StatsAnd", "StatsOr", "StatsNegate"}:
            operations.append((name, value.strip()))
        elif name in {"Columns", "OrderBy", "Limit", "StatsGroupBy"}:
            if name in headers:
                raise QueryError(f"duplicate_header: {name}")
            headers[name] = value.strip()
        else:
            raise QueryError(f"unsupported_header: {name}")
    return headers, operations


def compile_plan(lines, schema, kind, budget):
    """Compile the complete plan, including errors on empty input scopes."""
    headers, operations = parse_headers(lines)
    raw_columns = expressions(headers["Columns"]) if "Columns" in headers else []
    schema = schema.scoped(schema.ancestors, {label: expr for expr, label in raw_columns if label != expr})
    # Projection paths are literal; aliases apply when referenced by other clauses.
    columns = [(Expression(expr, schema.scoped(schema.ancestors), kind, budget), label) for expr, label in raw_columns]
    filters, stats = [], []
    for name, value in operations:
        if name == "Filter":
            filters.append(condition(value, schema, kind, budget))
        elif name in {"And", "Or"}:
            count = group_count(value, len(filters))
            filters[-count:] = [combine(filters[-count:], name == "And")]
        elif name == "Negate":
            if value or not filters:
                raise QueryError("invalid_negate")
            filters[-1] = negate(filters[-1])
        elif name == "Stats":
            spec = expressions(value, whitespace_columns=False)
            if len(spec) != 1:
                raise QueryError("invalid_statistic")
            text, label = spec[0]
            parts = text.split(None, 1)
            fn = parts[0]
            if fn in {"count", "count_distinct", "sum", "min", "max", "avg", "std", "suminv", "avginv"}:
                if fn != "count" and len(parts) != 2:
                    raise QueryError("unsupported_statistic")
                expr = Expression(parts[1], schema, kind, budget) if len(parts) == 2 else None
                stats.append((fn, expr, None, label))
            else:
                try:
                    predicate = condition(text, schema, kind, budget)
                except QueryError as exc:
                    raise QueryError(f"unsupported_statistic: {exc}") from exc
                stats.append(("conditional", None, predicate, label))
        else:
            if name == "StatsNegate":
                if value or not stats or stats[-1][0] != "conditional":
                    raise QueryError("invalid_statistic_group")
                previous = stats.pop()
                predicate, label = negate(previous[2]), previous[3]
            else:
                count = group_count(value, len(stats))
                if any(stat[0] != "conditional" for stat in stats[-count:]):
                    raise QueryError("invalid_statistic_group")
                predicate = combine([stat[2] for stat in stats[-count:]], name == "StatsAnd")
                label = stats[-count][3]
                del stats[-count:]
            stats.append(("conditional", None, predicate, label))
    explicit = [(Expression(expr, schema, kind, budget), label) for expr, label in expressions(headers["StatsGroupBy"])] if "StatsGroupBy" in headers else []
    if not stats and explicit:
        raise QueryError("StatsGroupBy_requires_Stats")
    if stats and explicit and columns and [(expr.text, label) for expr, label in explicit] != [(expr.text, label) for expr, label in columns]:
        raise QueryError("conflicting_group_columns: use Columns or matching StatsGroupBy")
    groups = (explicit or columns) if stats else []
    names = [label for _, label in groups] + [label for _, _, _, label in stats]
    if len(set(names)) != len(names):
        raise QueryError("duplicate_result_columns")
    order = []
    for clause in split_top(headers["OrderBy"]) if "OrderBy" in headers else []:
        bits = clause.rsplit(None, 1)
        expr = bits[0] if len(bits) == 2 and bits[1].lower() in {"asc", "desc"} else clause
        descending = len(bits) == 2 and bits[1].lower() == "desc"
        if stats:
            if expr not in names:
                raise QueryError(f"unknown_aggregate_column: {expr}")
            order.append((expr, descending))
        else:
            order.append((Expression(expr, schema, kind, budget), descending))
    limit = None
    if "Limit" in headers:
        try:
            limit = int(headers["Limit"])
        except ValueError as exc:
            raise QueryError("Limit_requires_nonnegative_integer") from exc
        if limit < 0:
            raise QueryError("Limit_requires_nonnegative_integer")
    return columns, filters, stats, groups, order, limit


def sorted_items(items, order, value, budget):
    """Decorate once per sort key and keep unknown values last in both directions."""
    for expr, descending in reversed(order):
        known, missing = [], []
        for item in items:
            budget.check()
            v = value(item, expr)
            if v is None:
                missing.append(item)
            else:
                scalar_key(v, "order_requires_scalar")
                known.append(((0, v) if isinstance(v, (int, float, Decimal)) else (1, str(v)), item))
        items = [item for _, item in sorted(known, key=lambda pair: pair[0], reverse=descending)] + missing
    return items


def aggregate(fn, values):
    """Aggregate known values, retaining null for absent numeric evidence."""
    if fn == "count":
        return len(values)
    if fn == "count_distinct":
        return len({scalar_key(value, "count_distinct_requires_scalar") for value in values})
    if not values:
        return None
    if fn in {"min", "max"}:
        return (min if fn == "min" else max)(values)
    if any(not isinstance(v, (int, float, Decimal)) or isinstance(v, bool) for v in values):
        raise QueryError("statistic_requires_numbers")
    if any(isinstance(v, Decimal) for v in values):
        values = [Decimal(str(v)) if isinstance(v, float) else v for v in values]
    total = sum(values)
    if fn == "sum":
        return total
    if fn == "avg":
        return total / len(values)
    if fn == "std":
        mean = total / len(values)
        variance = sum((v - mean) ** 2 for v in values) / len(values)
        return variance.sqrt() if isinstance(variance, Decimal) else math.sqrt(variance)
    if any(value == 0 for value in values):
        return None
    reciprocal_sum = sum(1 / value for value in values)
    return reciprocal_sum if fn == "suminv" else reciprocal_sum / len(values)


def select_rows(candidates, lines, schema, kind, budget, *, plan=None, include_lineage=False, lineage_key=None, indexed=None):
    """Evaluate a full scope, sort resulting aggregates and apply only an explicit output limit."""
    columns, filters, stats, groups, order, limit = plan or compile_plan(lines, schema, kind, budget)
    matching, unknown_filters = [], 0
    for record, owner in (() if indexed is not None else candidates):
        budget.check()
        values = [predicate(record, owner) for predicate in filters]
        if False in values:
            continue
        if None in values:
            unknown_filters += 1
            continue
        matching.append((record, owner))
    if indexed is not None:
        matching, unknown_filters = indexed.rows, len(indexed.unknown)
    field_coverage, matched_coverage = {}, {}
    for expr, label in columns:
        counts = indexed.coverage(expr) if indexed is not None else None
        if counts is None:
            known_inputs = sum(expr.value(*item) is not None for item in candidates)
            known_matched = sum(expr.value(*item) is not None for item in matching)
        else:
            known_inputs, known_matched = counts
        field_coverage[label] = {"known": known_inputs, "unknown": len(candidates) - known_inputs}
        matched_coverage[label] = {"known": known_matched, "unknown": len(matching) - known_matched}
    coverage = {"inputs": len(candidates), "matched": len(matching), "unknown_filters": unknown_filters,
                "fields": field_coverage, "matched_fields": matched_coverage, "statistics": {}}
    lineage = {}
    if stats:
        buckets = {}
        for record, owner in matching:
            budget.check()
            values = tuple(scalar_key(expr.value(record, owner)) for expr, _ in groups)
            buckets.setdefault(values, []).append((record, owner))
        if not groups and not matching:
            buckets[()] = []
        rows = []
        for group, items in buckets.items():
            budget.check()
            row = dict(zip((label for _, label in groups), group, strict=True))
            for fn, expr, predicate, label in stats:
                if fn == "conditional":
                    values = [predicate(*item) for item in items]
                    row[label] = values.count(True)
                else:
                    values = [expr.value(*item) for item in items] if expr else [1] * len(items)
                    row[label] = aggregate(fn, [value for value in values if value is not None])
                unknown = values.count(None)
                detail = coverage["statistics"].setdefault(label, {"known": 0, "unknown": 0})
                detail["known"] += len(items) - unknown
                detail["unknown"] += unknown
            rows.append(row)
            if include_lineage:
                lineage[id(row)] = [lineage_key(owner) if lineage_key else owner.key for _, owner in items]
            if len(rows) > budget.limits.max_rows:
                raise QueryError("result_row_limit")
        rows = sorted_items(rows, order, lambda row, key: row[key], budget)
        names = [label for _, label in groups] + [label for _, _, _, label in stats]
    else:
        matching = sorted_items(matching, order, lambda item, expr: expr.value(*item), budget)
        rows = []
        for item in matching:
            budget.check()
            rows.append({label: expr.value(*item) for expr, label in columns} if columns else
                        item[0] if is_dataclass(item[0]) or isinstance(item[0], dict) else
                        {"key": item[1].key, "value": item[0]})
        names = [label for _, label in columns]
    matched_rows = len(rows)
    limited = limit is not None and len(rows) > limit
    if limit is not None:
        rows = rows[:limit]
    if len(rows) > budget.limits.max_rows:
        raise QueryError("result_row_limit")
    selected_lineage = ([lineage[id(row)] for row in rows] if stats else
                        [[lineage_key(item[1]) if lineage_key else item[1].key]
                         for item in matching[:len(rows)]]) if include_lineage else None
    result = {"rows": [plain(row, guard=budget.check, max_depth=budget.limits.max_depth) for row in rows],
            "query_language": "topology-lql", "selection_limited": limited, "coverage": coverage,
            "columns": names, "summaries": {}, "matched_row_count": matched_rows,
            "column_paths": ({label: expr.text for expr, label in groups} |
                             {label: fn + (" " + expr.text if expr else "") for fn, expr, _, label in stats}) if stats else
                            {label: expr.text for expr, label in columns},
            "column_units": ({label: "bytes" if expr.text.endswith("_bytes") else None for expr, label in groups} |
                             {label: "bytes" if fn in {"sum", "min", "max", "avg", "std"} and expr and expr.text.endswith("_bytes") else None
                              for fn, expr, _, label in stats}) if stats else
                            {label: "bytes" if expr.text.endswith("_bytes") else None for expr, label in columns}}
    if include_lineage:
        result["_row_lineage"] = selected_lineage
        if stats:
            selection_paths = {path for predicate in filters
                               for path in getattr(predicate, "observation_paths", ())}
            result["_column_dependencies"] = (
                {label: list(expr.observation_paths) for expr, label in groups} |
                {label: sorted(selection_paths | set(expr.observation_paths if expr else ()) |
                               set(getattr(predicate, "observation_paths", ())))
                 for _, expr, predicate, label in stats})
        else:
            result["_column_dependencies"] = {label: list(expr.observation_paths) for expr, label in columns}
    return result


def execute(snapshot, query, schema, limits, *, metrics=None):
    """Query a pinned static generation without socket reads or refresh side effects."""
    budget = WorkBudget(limits)
    started = perf_counter()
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
    segments = schema.canonical_traversal(segments)
    path = ".".join(segments)
    kind, scoped = schema.traversal(segments)
    plan = compile_plan(lines[1:], scoped, kind, budget)
    candidates = [(snapshot, OwnerContext(None, record=snapshot))]
    context_paths = {id(candidates[0][1]): ""}
    bundle = getattr(snapshot, "indexes", None)
    scope = bundle.scopes.get(path) if bundle is not None else None
    indexed = None
    if scope is not None:
        candidates, context_paths = scope.rows, bundle.context_paths
        indexed = scope.select(plan[1], budget)
    for segment in (() if scope is not None else segments):
        children = []
        for record, owner in candidates:
            budget.check()
            value = member(record, segment)
            items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, (list, tuple, set, frozenset)) else [(None, value)]
            for key, child in items:
                budget.check()
                if child is not None:
                    child_owner = owner.child(child, key)
                    parent_path = context_paths[id(owner)]
                    child_path = (f"{parent_path}.{segment}".strip(".") if owner.host is not None else "")
                    if owner.host is not None and key is not None:
                        child_path += "." + str(key)
                    context_paths[id(child_owner)] = child_path
                    children.append((child, child_owner))
        candidates = children
    def lineage_key(owner):
        """Keep host and typed owner locations through sorting and aggregation."""
        ancestors = {}
        parents = []
        current = owner
        while current is not None:
            if current is not owner:
                ancestors.setdefault(type(current.record).__name__.lower(), context_paths.get(id(current), ""))
                parents.append(context_paths.get(id(current), ""))
            current = current.parent
        return {"host": owner.host.name if owner.host is not None else "",
                "path": context_paths.get(id(owner), ""), "ancestors": ancestors, "parents": parents}

    include_origins = bool(getattr(snapshot, "inventory_origins", {}))
    result = select_rows(candidates, lines[1:], scoped, kind, budget, plan=plan,
                         include_lineage=include_origins, lineage_key=lineage_key, indexed=indexed)
    if include_origins:
        from .enrichment_provenance import source_cells
        result["_inventory_cells"] = source_cells(snapshot, result, result.pop("_row_lineage"), budget=budget)
    result.update(query_complete=not snapshot.source_failures, source="topology",
                  issues=[{"source": key, "error": value} for key, value in snapshot.source_failures.items()])
    detail = {"access": ("indexed_filter_residual" if indexed is not None and indexed.evaluations else
                         "indexed_filter" if indexed is not None else "scope_index" if scope is not None else "full_scan"),
              "scope_rows": len(candidates), "matched": result["coverage"]["matched"],
              "candidate_rows": indexed.evaluated_rows if indexed is not None else len(candidates),
              "predicate_evaluations": indexed.evaluations if indexed is not None else len(candidates) * len(plan[1]),
              "indexed_fields": indexed.used if indexed is not None else [],
              "index_build_id": bundle.build_id if bundle is not None else None,
              "elapsed_s": perf_counter() - started}
    if metrics is not None:
        metrics.update(detail)
    logger.debug("TOPOLOGY2 query path=%s metrics=%s", path, detail)
    return result


