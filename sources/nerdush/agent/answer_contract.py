"""Check final selections against retained data, without reading sources."""

import json
import re
from decimal import Decimal, InvalidOperation

from nerdush.presentation.units import BYTE_FACTORS
from nerdush.config import PresentationSettings

from nerdush.presentation.answer import fact_value
from nerdush.presentation.intent import request_matches
from nerdush.presentation.selection import selected_row_references, selected_rows_visible
from nerdush.presentation.records import projected_keys, projected_semantics, record_view
from nerdush.infrastructure_query.requirements import requirement_errors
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
             "record_fields": sorted(projected_keys(result) - set(result.get("columns", []))),
             "measurement_columns": {key: value["measurement"] for key, value in projected_semantics(result).items()
                                     if value.get("measurement")},
             "projection_semantics": projected_semantics(result),
             "request_contract": result.get("request_contract", {}),
             "scalar_keys": [key for key, value in result.get("rows", [{}])[0].items()
                             if value is None or not isinstance(value, (dict, list)) or
                             isinstance(value, dict) and set(value) == {"decimal"}]
                            if len(result.get("rows", [])) == 1 else [],
             "rows": len(result.get("rows", [])),
             "summary_names": [name for name, rows in result.get("summaries", {}).items() if rows],
             "execution_status": result.get("execution_status"), "availability": result.get("availability"),
             "coverage": {key: result.get("coverage", {}).get(key) for key in ("objects", "fields", "predicates")},
             "freshness": {"status": result.get("freshness", {}).get("status")},
             "facts": {key: result.get("facts", {}).get(key) for key in ("selected_rows", "matched_rows")}}
            for ref, result in results.items()]


def unsupported_numeric_claims(draft, selections, settings=None):
    """Reject ungrounded numerical prose against complete retained projections.

    Identifiers, IPs, dates and command syntax are not interpreted as quantities.
    Calculations must be returned by a deterministic query; display conversion
    may only use the renderer's declared byte factors and rounding precision.
    """
    allowed = set()
    defaults = PresentationSettings.model_fields
    minimum_precision = settings.quantity_decimal_places if settings is not None else defaults["quantity_decimal_places"].default
    maximum_precision = settings.quantity_max_decimal_places if settings is not None else defaults["quantity_max_decimal_places"].default
    pattern = re.compile(r"(?<![\w./:@-])[+-]?\d+(?:,\d{3})*(?:\.\d+)?(?![\w/:@-]|\.\w)")

    def add(value):
        if isinstance(value, dict):
            if set(value) == {"decimal"}:
                add(Decimal(value["decimal"]))
            else:
                for item in value.values():
                    add(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                add(item)
        elif isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
            number = Decimal(str(value))
            if number.is_finite():
                allowed.add(number)
                for digits in range(minimum_precision, max(minimum_precision, maximum_precision) + 1):
                    try:
                        allowed.add(number.quantize(Decimal(10) ** -digits))
                    except InvalidOperation:
                        # A very large exact integer does not need display rounding.
                        pass
        elif isinstance(value, str):
            # Source strings such as OS versions can be cited exactly, but
            # numbers embedded in hostnames/model identifiers are not counts.
            for match in pattern.finditer(value):
                allowed.add(Decimal(match[0].replace(",", "")))

    for result in selections.values():
        add(result.get("rows", []))
        add(result.get("facts", {}))
        semantics = projected_semantics(result)
        view, _ = record_view(result.get("rows", []), result.get("column_semantics", {}))
        byte_columns = {key for key, spec in semantics.items()
                        if spec.get("unit") in {"byte", "bytes"}
                        or spec.get("measurement", {}).get("unit") in {"byte", "bytes"}}
        for row in view:
            for key, value in row.items():
                if key not in byte_columns and not key.endswith("_bytes"):
                    continue
                try:
                    number = Decimal(str(value.get("decimal") if isinstance(value, dict) else value))
                except (InvalidOperation, TypeError, ValueError):
                    continue
                if not number.is_finite():
                    continue
                for factor in BYTE_FACTORS.values():
                    converted = number / Decimal(str(factor))
                    allowed.add(converted)
                    for digits in range(minimum_precision, max(minimum_precision, maximum_precision) + 1):
                        allowed.add(converted.quantize(Decimal(10) ** -digits))
    errors = []
    for paragraph in draft.content.paragraphs:
        text = re.sub(r"`[^`]*`|https?://\S+", "", paragraph)
        for match in pattern.finditer(text):
            number = Decimal(match[0].replace(",", ""))
            if number not in allowed:
                errors.append("unsupported_numeric_claim:" + match[0])
    return list(dict.fromkeys(errors))


def validate_answer(draft, service, *, scope: str, user_text: str, formats, presentation_settings=None) -> list[str]:
    """Require referenced query evidence and validate the shared display selection."""
    errors, selections = [], {}
    row_refs = selected_row_references(draft)
    references = list(dict.fromkeys([*draft.presentation.result_refs,
                                     *(fact.result_ref for fact in draft.content.facts)]))
    for ref in references:
        try:
            selections[ref] = service.result(ref, scope=scope)
        except QueryError:
            errors.append("unknown_result_ref:" + ref)
    for ref in {*draft.presentation.result_columns, *draft.presentation.result_titles}:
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
    if selections:
        errors.extend(unsupported_numeric_claims(draft, selections, presentation_settings))
    table_policy = formats.table_rendering
    if not references and any(
        owner == scope and not result.get("catalog")
        and result.get("execution_status") != "failed"
        and result.get("availability") not in {"unavailable", "source_failed"}
        for _, owner, result in service.results.values()
    ):
        # Correct the model's declaration instead of attaching arbitrary source
        # queries, discovery results or other intermediate selections.
        errors.append("queried_data_requires_result_ref")
    rows_requested = request_matches(user_text, [*table_policy.preserve_columns_patterns,
                                                  *table_policy.require_rows_patterns])
    if rows_requested:
        ready = [item for item in selection_catalog(service, scope)
                 if item.get("execution_status") != "failed" and item.get("availability") != "unavailable"]
        if not row_refs and (ready or not draft.content.caveats):
            errors.append("requested_rows_require_result_ref")
        elif any(not selected_rows_visible(draft.presentation, selections[ref])
                 for ref in row_refs if ref in selections):
            errors.append("requested_rows_are_hidden")
    errors.extend(requirement_errors(getattr(service, "request_requirements", {}).get(scope, {}),
                                     {ref: result for ref, result in selections.items() if ref in row_refs}, draft.presentation))
    return list(dict.fromkeys(errors))
