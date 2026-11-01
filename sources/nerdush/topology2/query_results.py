"""Local selections and bounded set/join operations over complete retained evidence."""
from __future__ import annotations

import json
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

from .query_common import OwnerContext, QueryError, WorkBudget, plain, scalar_key
from .query_expressions import Expression
from .query_language import select_rows
from .query_schema import QuerySchema


def restore(value, budget, depth=0):
    """Restore exact decimals and copy retained rows without changing the original selection."""
    budget.check()
    if depth > budget.limits.max_depth:
        raise QueryError("result_depth_limit")
    if isinstance(value, dict):
        if set(value) == {"decimal"}:
            return Decimal(value["decimal"])
        return {key: restore(item, budget, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        return [restore(item, budget, depth + 1) for item in value]
    return value


def row_schema(rows, columns, budget, *, prefix="ResultRow", column_semantics=None):
    """Build typed paths from full retained rows, preserving numeric-looking string values."""
    kinds = {}

    def declare(records, name, declared_columns=(), metadata=None, depth=0):
        """Merge observed field types, including fields absent from some rows."""
        budget.check()
        if depth > budget.limits.max_depth:
            raise QueryError("result_depth_limit")
        metadata = metadata or {}
        fields = {column: {"type": "unknown"} for column in [*declared_columns, *metadata]}
        names = set(fields)
        for record in records:
            budget.check()
            if not isinstance(record, dict):
                raise QueryError("retained_rows_require_records")
            names.update(record)
        for index, field in enumerate(sorted(names)):
            semantics = metadata.get(field, {})
            record_fields = semantics.get("record_fields", {})
            values = []
            for record in records:
                budget.check()
                if record.get(field) is not None:
                    values.append(record[field])
            budget.check()
            if not values and record_fields:
                declared = f"{name}_Field{index}"
                declare([], declared, metadata=record_fields, depth=depth + 1)
            elif not values:
                declared = "unknown"
            elif all(isinstance(v, Node) for v in values):
                declared = values[0].kind if len({v.kind for v in values}) == 1 else "unknown"
            elif all(isinstance(v, dict) for v in values):
                declared = f"{name}_Field{index}"
                declare(values, declared, metadata=record_fields, depth=depth + 1)
            elif all(isinstance(v, (list, tuple)) for v in values):
                children = [child for value in values for child in value if child is not None]
                if children and all(isinstance(v, Node) for v in children):
                    child_kind = children[0].kind if len({v.kind for v in children}) == 1 else "unknown"
                elif children and all(isinstance(v, dict) for v in children):
                    child_kind = f"{name}_Field{index}"
                    declare(children, child_kind, metadata=record_fields, depth=depth + 1)
                elif not children and record_fields:
                    child_kind = f"{name}_Field{index}"
                    declare([], child_kind, metadata=record_fields, depth=depth + 1)
                else:
                    child_kind = scalar_type(children)
                declared = f"list[{child_kind}]"
            else:
                declared = scalar_type(values)
            fields[field] = {"type": declared,
                             **({"column_semantics": deepcopy(semantics),
                                 "unknown_values": semantics.get("unknown_values", [])} if semantics else {})}
        kinds[name] = {"fields": fields, "projection_record": True}
        return name

    from .cypher_graph import Node
    declare(rows, prefix, columns, column_semantics)
    kinds["Snapshot"] = {"fields": {"result": {"type": f"list[{prefix}]"}}}
    return QuerySchema(SimpleNamespace(declaration=SimpleNamespace(kinds=kinds)))


def scalar_type(values):
    """Infer only homogeneous scalar types; never coerce string identifiers to numbers."""
    if not values:
        return "unknown"
    if all(type(value) is bool for value in values):
        return "bool"
    if all(type(value) is int for value in values):
        return "int"
    if all(isinstance(value, (int, float, Decimal)) and not isinstance(value, bool) for value in values):
        return "decimal" if any(isinstance(value, Decimal) for value in values) else "float"
    if all(isinstance(value, str) for value in values):
        return "str"
    return "unknown"


def join_rows(left, right, left_schema, right_schema, spec, budget, lineage=None):
    """Hash join scalar composite keys, retaining one-to-many matches and unknown-key coverage."""
    how = spec.get("how")
    if how not in {"inner", "left", "anti", "intersection", "union"}:
        raise QueryError("invalid_result_combination")
    if set(spec) - {"result_ref", "how", "on"} or not isinstance(spec.get("result_ref"), str):
        raise QueryError("invalid_result_combination")
    if how == "union":
        if spec.get("on"):
            raise QueryError("union_has_no_join_keys")
        seen, rows = {}, []
        for row in [*left, *right]:
            budget.check()
            key = json.dumps(plain(row, guard=budget.check, max_depth=budget.limits.max_depth), sort_keys=True, separators=(",", ":"), allow_nan=False)
            if key not in seen:
                seen[key] = row
                rows.append(row)
            elif lineage is not None:
                previous = seen[key]
                lineage[id(previous)] = list(dict.fromkeys([*lineage[id(previous)], *lineage[id(row)]]))
        if len(rows) > budget.limits.max_rows:
            raise QueryError("result_row_limit")
        return rows, row_schema(rows, list({*left_schema.kinds["ResultRow"]["fields"], *right_schema.kinds["ResultRow"]["fields"]}), budget), {"unknown_left_keys": 0, "unknown_right_keys": 0}
    keys = spec.get("on")
    if not isinstance(keys, list) or not keys:
        raise QueryError("join_requires_scalar_keys")
    plans = []
    for key in keys:
        if not isinstance(key, dict) or set(key) != {"left", "right"} or not all(isinstance(v, str) for v in key.values()):
            raise QueryError("invalid_join_key")
        plans.append((Expression(key["left"], left_schema, "ResultRow", budget),
                      Expression(key["right"], right_schema, "ResultRow", budget)))

    def identity(row, side, context):
        """Missing keys never match other missing keys or prove an anti-join absence."""
        values = tuple(scalar_key(plan[side].value(row, context), "join_requires_scalar_keys") for plan in plans)
        return None if None in values else values

    index, unknown_right = {}, 0
    for row in right:
        budget.check()
        key = identity(row, 1, OwnerContext(None, record=row))
        if key is None:
            unknown_right += 1
        else:
            index.setdefault(key, []).append(row)
    rows, unknown_left, intersection_keys = [], 0, set()
    for row in left:
        budget.check()
        key = identity(row, 0, OwnerContext(None, record=row))
        if key is None:
            unknown_left += 1
        matches = index.get(key, []) if key is not None else []
        if how == "anti":
            if key is not None and not matches:
                rows.append(row)
        elif how == "intersection":
            if matches and key not in intersection_keys:
                intersection_keys.add(key)
                rows.append(row)
                if lineage is not None:
                    lineage[id(row)] = list(dict.fromkeys([*lineage[id(row)], *(ref for match in matches for ref in lineage[id(match)])]))
        elif matches:
            for match in matches:
                budget.check()
                joined = {"left": row, "right": match}
                rows.append(joined)
                if lineage is not None:
                    lineage[id(joined)] = [*lineage[id(row)], *lineage[id(match)]]
                if len(rows) > budget.limits.max_rows:
                    raise QueryError("result_row_limit")
        elif how == "left":
            joined = {"left": row, "right": None}
            rows.append(joined)
            if lineage is not None:
                lineage[id(joined)] = lineage[id(row)]
        if len(rows) > budget.limits.max_rows:
            raise QueryError("result_row_limit")
    if how in {"inner", "left"}:
        kinds = {"ResultRow": {"fields": {"left": {"type": "LeftRow"}, "right": {"type": "RightRow"}}}}
        for schema, side in [(left_schema, "Left"), (right_schema, "Right")]:
            for name, kind in schema.kinds.items():
                if name == "Snapshot":
                    continue
                renamed = side + name.removeprefix("Result")
                fields = deepcopy(kind["fields"])
                for field in fields.values():
                    field["type"] = field["type"].replace("ResultRow", side + "Row")
                kinds[renamed] = {"fields": fields}
        kinds["Snapshot"] = {"fields": {"result": {"type": "list[ResultRow]"}}}
        schema = QuerySchema(SimpleNamespace(declaration=SimpleNamespace(kinds=kinds)))
    else:
        schema = left_schema
    return rows, schema, {"unknown_left_keys": unknown_left, "unknown_right_keys": unknown_right}


def execute_result(request, inputs, limits):
    """Compose captured evidence locally, carrying completeness and original observation metadata."""
    budget = WorkBudget(limits)
    text = request["query"].strip().splitlines()
    if not text or text[0] != "GET result":
        raise QueryError("retained_query_requires_GET_result")
    left = inputs[0]
    rows = restore(left["rows"], budget)
    lineage = {id(row): [(0, index)] for index, row in enumerate(rows)}
    schema = row_schema(rows, left.get("columns") or [], budget,
                        column_semantics=left.get("column_semantics"))
    combine = request.get("combine")
    join_coverage = None
    if combine:
        right = inputs[1]
        right_rows = restore(right["rows"], budget)
        lineage.update({id(row): [(1, index)] for index, row in enumerate(right_rows)})
        right_schema = row_schema(right_rows, right.get("columns") or [], budget,
                                  column_semantics=right.get("column_semantics"))
        rows, schema, join_coverage = join_rows(rows, right_rows, schema, right_schema, combine, budget, lineage)
    candidates = [(row, OwnerContext(None, index, record=row)) for index, row in enumerate(rows)]
    result = select_rows(candidates, text[1:], schema, "ResultRow", budget, include_lineage=True)
    selected_lineage = result.pop("_row_lineage")
    origins = [list(dict.fromkeys(ref for index in indices for ref in lineage[id(rows[index])]))
               for indices in selected_lineage]
    provenance = []
    for original in inputs:
        entry = {key: original[key] for key in ("result_ref", "source", "query_language", "query_complete",
                  "selection_limited", "observed_at", "collected_at", "generation", "static_cache", "input_provenance") if key in original}
        provenance.append(entry)
    result.update(source="retained", query_language="result-lql",
                  query_complete=all(original.get("query_complete") is True for original in inputs),
                  input_selection_limited=any(original.get("selection_limited", False) or original.get("input_selection_limited", False) for original in inputs),
                  input_provenance=provenance,
                  issues=[issue for original in inputs for issue in original.get("issues", [])])
    if result["input_selection_limited"]:
        result["query_complete"] = False
    if any(original.get("selection_reuse") for original in inputs):
        result["selection_reuse"] = {"kind": "session"}
    if join_coverage is not None:
        result["coverage"]["join"] = join_coverage
        if any(join_coverage.values()):
            result["query_complete"] = False
    result["row_count"] = len(result["rows"])
    result["entity_references"] = {token: generation for original in inputs
                                    for token, generation in original.get("entity_references", {}).items()}
    result["entity_locators"] = {token: evidence for original in inputs
                                for token, evidence in original.get("entity_locators", {}).items()}
    from nerdush.observations.adapters import compose_observations
    return compose_observations(result, inputs, origins)
