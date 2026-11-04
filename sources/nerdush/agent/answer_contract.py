"""Check final selections against retained data, without reading sources."""

from nerdush.presentation.answer import fact_value, scalar_fact_paths
from nerdush.presentation.records import projected_keys, projected_semantics, record_view
from nerdush.presentation.selection import selected_row_references
from nerdush.topology2.query_language import QueryError


def record_surface(result: dict) -> dict | None:
    """Describe actual inner fields together with their nullable declaration."""
    rows, path = record_view(result.get("rows", []), result.get("column_semantics", {}))
    if not path:
        return None
    return {"path": path, "columns": sorted({key for row in rows for key in row} | set(projected_semantics(result)))}


def selection_catalog(service, scope: str) -> list[dict]:
    """Describe ready projections for repair; preview sizes are deliberately absent."""
    results = {ref: item[2] for ref, item in service.results.items() if item[1] == scope}
    results.update(service.inherited_results.get(scope, {}))
    return [{"result_ref": ref, 'result_handle': result.get('result_handle'), "columns": result.get("columns", []),
             "record_fields": sorted(projected_keys(result) - set(result.get("columns", []))),
             "measurement_columns": {key: value["measurement"] for key, value in projected_semantics(result).items()
                                     if value.get("measurement")},
             "projection_semantics": projected_semantics(result),
             "record_surface": record_surface(result),
             "scalar_keys": [key for key, value in result.get("rows", [{}])[0].items()
                             if value is None or not isinstance(value, (dict, list)) or
                             isinstance(value, dict) and set(value) == {"decimal"}]
                            if len(result.get("rows", [])) == 1 else [],
             "scalar_paths": scalar_fact_paths(result),
             "rows": len(result.get("rows", [])),
             "summary_names": [name for name, rows in result.get("summaries", {}).items() if rows],
             "execution_status": result.get("execution_status"), "availability": result.get("availability"),
             "coverage": {key: result.get("coverage", {}).get(key) for key in ("objects", "fields", "predicates")},
             "freshness": {"status": result.get("freshness", {}).get("status")},
             "facts": {key: result.get("facts", {}).get(key) for key in ("selected_rows", "matched_rows")}}
            for ref, result in results.items()]


def fact_errors_only(draft, errors: list[str]) -> bool:
    """A bad scalar fact cannot choose or invalidate an independently valid table."""
    rows = set(selected_row_references(draft))
    facts = {fact.result_ref for fact in draft.content.facts}
    return bool(rows and draft.presentation.include_rows and errors) and all(
        error.startswith("invalid_fact_path:") or
        error.startswith("unknown_result_ref:") and error.removeprefix("unknown_result_ref:") in facts - rows
        for error in errors)


def validate_answer(draft, service, *, scope: str) -> list[str]:
    """Check explicit references and paths without interpreting question or prose.

    The model owns the answer's meaning, scope and presentation. Runtime repair
    is limited to references accessible in this request and fields that exist
    in the selected data; unused query results impose no answer requirements.
    """
    errors, selections = [], {}
    row_refs = selected_row_references(draft)
    references = list(dict.fromkeys([*draft.presentation.result_refs,
                                     *(fact.result_ref for fact in draft.content.facts)]))
    for ref in references:
        try:
            selections[ref] = service.result(ref, scope=scope)
        except QueryError:
            errors.append("unknown_result_ref:" + ref)
    offset = getattr(draft.presentation, 'start_row', None)
    if offset is not None and offset > sum(len(selections[ref].get('rows', [])) for ref in row_refs if ref in selections):
        errors.append('presentation_start_row_exceeds_selection')
    for ref in {*draft.presentation.result_columns, *draft.presentation.result_titles,
                *getattr(draft.presentation, "result_profiles", {})}:
        if ref not in row_refs:
            errors.append("unselected_result_view:" + ref)
    selected_keys = {key for ref in row_refs if ref in selections for key in projected_keys(selections[ref])}
    errors.extend("unknown_column:" + column.key for column in draft.presentation.columns if column.key not in selected_keys)
    for ref in row_refs:
        result = selections.get(ref)
        if result is None:
            continue
        keys = projected_keys(result)
        columns = draft.presentation.result_columns.get(ref, [])
        errors.extend("unknown_column:" + column.key for column in columns if column.key not in keys)
        for name, columns in draft.presentation.summary_columns.items():
            summary = result.get("summaries", {}).get(name)
            if summary is None:
                errors.append("unknown_summary:" + name)
            else:
                summary_keys = {key for row in summary for key in row}
                errors.extend("unknown_summary_column:" + column.key for column in columns if column.key not in summary_keys)
    for fact in draft.content.facts:
        if fact.result_ref not in selections:
            continue
        try:
            fact_value(selections[fact.result_ref], fact.key)
        except (QueryError, KeyError, IndexError, TypeError, ValueError):
            errors.append("invalid_fact_path:" + fact.key)
    return list(dict.fromkeys(errors))
