"""Materialize declared overview groups through the existing saved-result Cypher path.

The model selects the requested row entity and aggregate operands. This module
validates that declaration against complete retained input, builds quoted Cypher
from an operation allowlist, and keeps the original records for explicit Details.
There is no domain routing, source acquisition, preview aggregation or formatter
guessing based on captions.
"""
from __future__ import annotations

from collections import defaultdict

from nerdush.presentation.records import record_view
from nerdush.topology2.cypher_runtime import frozen
from nerdush.topology2.query_common import QueryError

_OPERATIONS = {"count_rows": "count(*)", "count_distinct": "count(DISTINCT {field})",
               "collect_distinct": "collect(DISTINCT {field})", "sum": "sum({field})",
               "min": "min({field})", "max": "max({field})", "avg": "avg({field})"}


def quoted(name):
    """Treat every source key/output alias as one Cypher identifier, never code."""
    if not isinstance(name, str) or not name:
        raise QueryError("grouping_requires_nonempty_column_keys")
    return "`" + name.replace("`", "``") + "`"


def grouping_query(source, specification):
    """Validate the declared row unit and compile only supported aggregate expressions."""
    rows, _ = record_view(source.get("rows", []), source.get("column_semantics", {}))
    keys = {key for row in rows for key in row} or set(source.get("columns", []))
    groups = [column.key for column in specification.keys]
    outputs = [*groups, *(column.key for column in specification.aggregates)]
    if not groups or len(outputs) != len(set(outputs)):
        raise QueryError("grouping_requires_distinct_keys_and_output_aliases")
    unknown = set(groups) - keys
    unknown.update(column.field for column in specification.aggregates
                   if column.operation != "count_rows" and column.field not in keys)
    if unknown:
        raise QueryError("unknown_grouping_column:" + ",".join(sorted(unknown)))
    if any(isinstance(row.get(key), (list, tuple, dict)) for row in rows for key in groups):
        raise QueryError("grouping_keys_must_be_scalar; project an identity or category first")
    expressions = ["row." + quoted(key) + " AS " + quoted(key) for key in groups]
    for column in specification.aggregates:
        if column.operation not in _OPERATIONS:
            raise QueryError("unsupported_grouping_operation:" + column.operation)
        if column.operation == "count_rows" and column.field:
            raise QueryError("count_rows_has_no_field; use count_distinct for an identity")
        if column.operation in {"count_rows", "count_distinct", "collect_distinct"} and column.unit:
            raise QueryError("count_and_collection_aggregates_have_no_byte_unit")
        expression = _OPERATIONS[column.operation]
        if column.operation != "count_rows":
            expression = expression.format(field="row." + quoted(column.field))
        expressions.append(expression + " AS " + quoted(column.key))
    order = []
    for key in groups:
        name = quoted(key)
        if rows and all(row.get(key) is None or isinstance(row.get(key), str) for row in rows):
            order.extend(["toLower(" + name + ")", name])
        else:
            order.append(name)
    explicit_order = getattr(specification, "order_by", [])
    if explicit_order:
        if any(item.key not in outputs for item in explicit_order):
            raise QueryError("unknown_grouping_order_column")
        order = [quoted(item.key) + (" DESC" if item.descending else " ASC") for item in explicit_order]
        order.extend(quoted(key) for key in groups if key not in {item.key for item in explicit_order})
    return ("CALL topology.result($reference,{record_view:true}) YIELD row RETURN "
            + ("" if specification.aggregates else "DISTINCT ") + ",".join(expressions)
            + " ORDER BY " + ",".join(order)), rows, groups


async def materialize_groupings(service, draft, *, scope):
    """Apply explicit final-view declarations once, before answer contract validation."""
    presentation = draft.presentation
    groupings = getattr(presentation, "result_groupings", {})
    if not groupings:
        return draft
    if set(groupings) - set(presentation.result_refs):
        raise QueryError("unselected_result_grouping")
    all_grouped = set(groupings) == set(presentation.result_refs)
    for reference, specification in list(groupings.items()):
        source = service.result(reference, scope=scope)
        if source.get("execution_status") == "failed" or source.get("availability") in {"unavailable", "source_failed"}:
            raise QueryError("cannot_group_failed_selection")
        query, inputs, keys = grouping_query(source, specification)
        transformed = await service.query(query, parameters={"reference": reference}, scope=scope)
        if not transformed.get("result_ref") or transformed.get("execution_status") == "failed":
            raise QueryError("grouping_execution_failed:" + ";".join(str(item.get("message", item.get("code", item)))
                for item in transformed.get("issues", [])))
        result = dict(service.result(transformed["result_ref"], scope=scope))
        membership = defaultdict(list)
        for index, row in enumerate(inputs):
            membership[tuple(frozen(row.get(key)) for key in keys)].append(index)
        members = [membership[tuple(frozen(row.get(key)) for key in keys)] for row in result["rows"]]
        if sum(map(len, members)) != len(inputs):
            raise QueryError("grouping_membership_mismatch")
        result["group_details"] = {"source": source, "members": members}
        result["grouping"] = {"keys": keys, "input_rows": len(inputs), "group_rows": len(members),
                              "aggregates": [item.model_dump() for item in specification.aggregates]}
        # Reapply the existing configurable result bounds to the complete view
        # including Details, replacing the temporary aggregate result atomically.
        saved = service._retain(result, scope, replace_refs=[transformed["result_ref"]])
        selected = saved["result_ref"]
        presentation.result_refs = [selected if ref == reference else ref for ref in presentation.result_refs]
        columns = [*specification.keys, *specification.aggregates]
        column_type = service.standard.models["Column"]
        presentation.result_columns.pop(reference, None)
        presentation.result_columns[selected] = [column_type(key=column.key, label=column.label or column.key.replace("_", " "),
            unit=column.unit, display_unit=column.display_unit, compact=column.compact, tooltip=column.tooltip) for column in columns]
        if reference in presentation.result_titles:
            presentation.result_titles[selected] = presentation.result_titles.pop(reference)
        if reference in presentation.result_profiles:
            presentation.result_profiles[selected] = presentation.result_profiles.pop(reference)
            # Aggregate operands do not choose presentation once a YAML profile
            # explicitly owns that result's output and member layouts.
            presentation.result_columns.pop(selected, None)
        for fact in draft.content.facts:
            if fact.result_ref == reference and fact.key.startswith("facts."):
                fact.result_ref = selected
                fact.key = "facts.input." + fact.key.removeprefix("facts.input.").removeprefix("facts.")
    presentation.result_groupings = {}
    if all_grouped:
        presentation.columns = []
    presentation.kind = "table"
    return draft
