"""Deterministic document validation/rendering; no model or acquisition calls."""

import re

from nerdush.contracts.base import JsonObject, canonical_json
from nerdush.contracts.composition import AnswerDocument
from nerdush.contracts.engines import ActionReceipt
from nerdush.evidence.material import evidence_roots


def locale_for(policy, language):
    value = next((l for l in policy.locales if l.language == language), None)
    if value is None:
        raise ValueError("answer_locale_not_configured")
    return value


def pointer(value, path):
    if not path:
        return value
    if not path.startswith("/") or re.search(r"~(?![01])", path):
        raise ValueError("answer_json_pointer_invalid")
    for part in path[1:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, list):
            if not re.fullmatch(r"0|[1-9][0-9]*", part):
                raise ValueError("answer_array_index_invalid")
            try:
                value = value[int(part)]
            except IndexError:
                raise ValueError("answer_array_index_missing") from None
        elif isinstance(value, dict) and part in value:
            value = value[part]
        else:
            raise ValueError("answer_field_missing")
    return value


def coverage(execution):
    live = execution.context.live
    return (tuple(r.requirement_id for r in live.requirements if live.satisfied(r)),
            tuple(r.requirement_id for r in live.requirements if not live.satisfied(r)))


def deterministic_document(request, material, policy, catalog):
    plan, execution = request.plan, request.execution
    locale = locale_for(policy, plan.output.language)
    covered, gaps = coverage(execution)
    citations = tuple(dict.fromkeys(r.artifact_id for r, k in evidence_roots(execution) if k != "style"))
    common = dict(language=plan.output.language, covered_ids=covered, gap_ids=gaps, citations=citations)
    if plan.decision == "denied":
        return "failure", AnswerDocument(outcome="failure", prose=locale.denied, **common)
    if execution.status == "clarification":
        # Operator/compiler messages may not be localized. Retain them in receipt;
        # the user receives configured locale text and exact affected identifiers.
        identifiers = tuple(dict.fromkeys(i for p in plan.problems for i in p.related_ids))
        return "clarification", AnswerDocument(outcome="clarification", prose=locale.clarification +
            ("\n" + ", ".join(identifiers) if identifiers else ""), **common)
    if execution.status in {"failed", "cancelled"} or (
            plan.model_evidence_gate == "complete" and not execution.context.live.complete):
        return "failure", AnswerDocument(outcome="failure", prose=locale.failure, **common)
    if plan.engine == "provenance":
        refs = [(i.reference.artifact_id, i.kind, i.reference.schema_ref, i.reference.content_digest)
                for i in material.items]
        text = locale.provenance + "\n" + canonical_json({"sources": refs})
        return "provenance", AnswerDocument(outcome="complete", prose=text, **common)
    if plan.engine != "action":
        return None
    receipts = {ActionReceipt.model_validate_json(i.payload.encoded).step_id:
                ActionReceipt.model_validate_json(i.payload.encoded)
                for i in material.items if i.payload.schema_ref == "nerdush.action-receipt/v1" and i.kind == "live_evidence"}
    by_id = {i.reference.artifact_id: i for i in material.items}
    outputs = []
    for step in plan.steps:
        if step.operation != "action":
            continue
        receipt = receipts.get(step.step_id)
        if receipt is None or receipt.output_ref is None or receipt.status != "completed":
            return "failure", AnswerDocument(outcome="failure", prose=locale.failure, **common)
        output = by_id[receipt.output_ref.artifact_id].payload
        if output.schema_ref == "nerdush.answer-document/v1":
            document = AnswerDocument.model_validate_json(output.encoded)
            if document.language != plan.output.language:
                raise ValueError("action_answer_language_mismatch")
            if len(plan.steps) != 1:
                raise ValueError("multiple_action_documents_need_registered_reducer")
            return "action", document.model_copy(update=common)
        catalog.validate_payload(output)
        binding = next((b for b in policy.text_outputs if
                        (b.schema_ref, b.language) == (output.schema_ref, plan.output.language)), None)
        if binding is None or plan.output.shape not in {"text", "report"}:
            raise ValueError("action_answer_renderer_not_configured")
        text = pointer(output.unpack(), binding.text_pointer)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("action_renderer_text_invalid")
        outputs.append(text)
    if not outputs:
        raise ValueError("action_answer_output_missing")
    return "action", AnswerDocument(outcome="complete" if execution.status == "completed" else "partial",
                                    prose="\n\n".join(outputs), **common)


def render_document(document, request, material, policy, catalog):
    plan, execution = request.plan, request.execution
    locale = locale_for(policy, plan.output.language)
    if document.language != plan.output.language:
        raise ValueError("answer_language_mismatch")
    if document.outcome == "complete" and execution.status != "completed":
        raise ValueError("answer_false_complete")
    if document.outcome == "partial" and (not plan.allow_partial or execution.status not in {"completed", "partial"}):
        raise ValueError("answer_partial_not_permitted")
    if document.outcome == "clarification" and execution.status != "clarification":
        raise ValueError("answer_unplanned_clarification")
    covered, gaps = coverage(execution)
    if set(document.covered_ids) != set(covered) or set(document.gap_ids) != set(gaps):
        raise ValueError("answer_coverage_mismatch")
    roots = {r.artifact_id: (r, k) for r, k in evidence_roots(execution)}
    if not set(document.citations) <= roots.keys() or any(roots[i][1] == "style" for i in document.citations):
        raise ValueError("answer_source_invalid")
    if document.outcome not in {"failure", "clarification"}:
        for observed in execution.context.live.observations:
            if observed.requirement_id in covered and (observed.raw is None or observed.raw.artifact_id not in document.citations):
                raise ValueError("answer_evidence_citation_missing")
    items = {i.reference.artifact_id: i for i in material.items}

    def select(source):
        item = items.get(source.artifact_id)
        if item is None or item.kind == "style" or not any(r.artifact_id in document.citations for r in item.roots):
            raise ValueError("answer_selected_source_uncited")
        return pointer(item.payload.unpack(), source.pointer)

    text = document.prose.strip()
    ordinary = document.outcome not in {"failure", "clarification"}
    if ordinary and plan.output.shape == "table":
        table = document.table
        if table is None or document.structured is not None or tuple(c.name for c in table.columns) != plan.output.columns:
            raise ValueError("answer_table_columns_mismatch")
        bindings = {}
        for binding in policy.table_outputs:
            allowed = {c.name:c for c in binding.columns}
            if not set(plan.output.columns) <= allowed.keys():
                continue
            selected = binding.model_copy(update={'columns':tuple(allowed[name] for name in plan.output.columns)})
            if binding.schema_ref in bindings and bindings[binding.schema_ref] != selected:
                raise ValueError('answer_table_binding_ambiguous')
            bindings[binding.schema_ref] = selected
        action_outputs = {ActionReceipt.model_validate_json(i.payload.encoded).output_ref
                          for i in material.items if i.payload.schema_ref == "nerdush.action-receipt/v1"
                          and i.kind == "live_evidence"}
        eligible = {i.reference.artifact_id: i for i in material.items if i.kind != "style"
                    and i.reference.schema_ref in bindings
                    and (i.reference in action_outputs if plan.engine == "action" else
                         i.reference.data_type == "tool_raw" or i.kind == "knowledge")}
        if (not {s.artifact_id for s in table.sources} <= eligible.keys() or
                plan.output.include_all_rows and {s.artifact_id for s in table.sources} != eligible.keys()):
            raise ValueError("answer_table_source_set_incomplete")
        rows = []
        for source in table.sources:
            item = eligible[source.artifact_id]
            binding = bindings[item.reference.schema_ref]
            if binding.columns != table.columns or binding.rows_pointer != source.pointer:
                raise ValueError("answer_table_binding_mismatch")
            catalog.validate_payload(item.payload)
            values = select(source)
            if not isinstance(values, list):
                raise ValueError("answer_table_requires_retained_array")
            rows.extend(values)
        def cell(value):
            raw = value if isinstance(value, str) else canonical_json(value)
            return raw.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "<br>").replace("\r", "")
        lines = ["| " + " | ".join(cell(c.name) for c in table.columns) + " |",
                 "| " + " | ".join("---" for _ in table.columns) + " |"]
        lines += ["| " + " | ".join(cell(pointer(row, c.pointer)) for c in table.columns) + " |" for row in rows]
        text = (text + "\n\n" if text else "") + "\n".join(lines)
    elif ordinary and plan.output.shape == "structured":
        if document.structured is None or document.table is not None or text or gaps or document.outcome == "partial":
            raise ValueError("answer_structured_shape_mismatch")
        value = select(document.structured)
        if not isinstance(value, dict):
            raise ValueError("answer_structured_object_required")
        payload = JsonObject.from_value(plan.output.schema_ref, value)
        catalog.validate_payload(payload)
        return payload.encoded  # No prose/citation footer corrupts the JSON wire shape.
    elif document.table is not None or document.structured is not None:
        raise ValueError("answer_unplanned_shape")
    if not text:
        raise ValueError("answer_text_missing")
    if document.outcome == "partial":
        text = locale.partial + "\n" + text
    if gaps:
        text += "\n\n" + locale.gaps + ": " + ", ".join(gaps)
    if document.citations:
        text += "\n\n" + locale.sources + ": " + str(len(document.citations))
    if any(marker.casefold() in text.casefold() for marker in policy.forbidden_markers):
        raise ValueError("answer_internal_envelope_leak")
    return text
