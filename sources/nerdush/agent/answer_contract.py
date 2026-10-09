"""Check final selections against retained data, without reading sources."""

import json

from nerdush.presentation.answer import fact_value
from nerdush.presentation.intent import request_matches
from nerdush.tool_runtime import current_tool_state
from nerdush.topology2.query_language import QueryError


def failed_execution_notices(formats, language: str) -> list[str]:
    """Use actual failed tool envelopes when no retained selection can be shown."""
    state = current_tool_state()
    notices = []
    for entry in state.entries.values() if state else []:
        if entry.name != "query_infrastructure":
            continue
        try:
            result = json.loads(entry.payload)
        except (TypeError, ValueError):
            continue
        if not isinstance(result, dict) or result.get("execution_status") != "failed":
            continue
        for problem in result.get("issues", []):
            message = problem.get("message") or problem.get("reason") or problem.get("error") or problem.get("code")
            if message:
                notices.append(formats.label("answers.source_issue", language).format(
                    source=problem.get("source", result.get("source", "query")), message=message))
    return list(dict.fromkeys(notices))


def selection_catalog(service, scope: str) -> list[dict]:
    """Describe ready projections for repair; preview sizes are deliberately absent."""
    results = {ref: item[2] for ref, item in service.results.items() if item[1] == scope}
    results.update(service.inherited_results.get(scope, {}))
    return [{"result_ref": ref, "columns": result.get("columns", []),
             "scalar_keys": [key for key, value in result.get("rows", [{}])[0].items()
                             if value is None or not isinstance(value, (dict, list)) or
                             isinstance(value, dict) and set(value) == {"decimal"}]
                            if len(result.get("rows", [])) == 1 else [],
             "rows": len(result.get("rows", [])),
             "execution_status": result.get("execution_status"), "availability": result.get("availability"),
             "coverage": {key: result.get("coverage", {}).get(key) for key in ("objects", "fields", "predicates")},
             "freshness": {"status": result.get("freshness", {}).get("status")},
             "facts": {key: result.get("facts", {}).get(key) for key in ("selected_rows", "matched_rows")}}
            for ref, result in results.items()]


def validate_answer(draft, service, *, scope: str, user_text: str, formats) -> list[str]:
    """Validate referential integrity and explicitly requested row delivery."""
    errors, selections = [], {}
    references = list(dict.fromkeys([*draft.presentation.result_refs,
                                     *(fact.result_ref for fact in draft.content.facts)]))
    for ref in references:
        try:
            selections[ref] = service.result(ref, scope=scope)
        except QueryError:
            errors.append("unknown_result_ref:" + ref)
    for ref in {*draft.presentation.result_columns, *draft.presentation.result_titles}:
        if ref not in draft.presentation.result_refs:
            errors.append("unselected_result_view:" + ref)
    selected_keys = {key for ref in draft.presentation.result_refs if ref in selections
                     for key in [*selections[ref].get("columns", []),
                                 *(key for row in selections[ref].get("rows", []) for key in row)]}
    errors.extend("unknown_column:" + column.key for column in draft.presentation.columns if column.key not in selected_keys)
    for ref in draft.presentation.result_refs:
        result = selections.get(ref)
        if result is None:
            continue
        keys = set(result.get("columns", [])) | {key for row in result.get("rows", []) for key in row}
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
    table_policy = formats.table_rendering
    rows_requested = request_matches(user_text, [*table_policy.preserve_columns_patterns,
                                                  *table_policy.require_rows_patterns])
    if rows_requested:
        ready = [item for item in selection_catalog(service, scope)
                 if item.get("execution_status") != "failed" and item.get("availability") != "unavailable"]
        if not draft.presentation.result_refs and (ready or not draft.content.caveats):
            errors.append("requested_rows_require_result_ref")
        elif draft.presentation.result_refs and not draft.presentation.include_rows:
            errors.append("requested_rows_are_hidden")
    return list(dict.fromkeys(errors))
