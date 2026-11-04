"""Bound model-visible infrastructure metadata without changing retained evidence.

The shared YAML standard selects the envelope fields. A model delivery budget can
reduce a preview and optional metadata, but cannot turn a partial source read
into complete coverage or replace original provenance with a delivery timestamp.
"""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from collections import Counter

from nerdush.agent.paging import estimate_tokens
from nerdush.agent.budget_middleware import ModelInputBudgetExceeded

logger = logging.getLogger(__name__)


def referenced_observation_delivery(payload: str, state) -> tuple[str, bool]:
    """Deliver one retained provenance reference, never duplicate its full graph.

    This is a representation policy, independent of model-window size. No source
    rows or canonical evidence are removed; metadata remains queryable by ref.
    """
    standard = state.interface_standard
    if standard is None:
        return payload, False
    policy = standard.document['model_delivery']
    if policy.get('observation_delivery') != 'reference':
        return payload, False
    decoded = json.loads(payload)
    observations = decoded.get('observations', {})
    if not decoded.get('result_ref'):
        return payload, False
    reference = {'result_ref': decoded['result_ref'], 'options': {'metadata': True}}
    changed = bool(observations.get('groups'))
    if changed:
        selection = {key: value for key, value in observations.get('selection', {}).items()
                     if key != 'evidence_ids'}
        decoded['observations'] = {
            'schema': observations.get('schema'), 'selection': selection,
            'columns': observations.get('columns', {}),
            'origin_count': len(observations['groups']), 'reference_only': True,
            'reference': {**reference, 'path': 'observations'},
            'instruction': policy['observation_reference_instruction'],
        }
    freshness = decoded.get('freshness', {})
    assessed = freshness.get('by_evidence', {})
    if assessed:
        decoded['freshness'] = {
            **{key: value for key, value in freshness.items() if key != 'by_evidence'},
            'evidence_group_counts': dict(Counter(value.get('freshness', 'unknown')
                                                 for value in assessed.values())),
            'reference': {**reference, 'path': 'observations.assessments'},
        }
    targets = [('', decoded), *[(f'source_dependencies[{index}].', item)
        for index, item in enumerate(decoded.get('source_dependencies', [])) if isinstance(item, dict)]]
    for prefix, item in targets:
        attempts = item.get('refresh_attempts')
        if isinstance(attempts, list) and attempts:
            changed = True
            item['refresh_attempt_count'] = len(attempts)
            item['refresh_attempts_reference'] = {**reference, 'path': prefix + 'refresh_attempts',
                'instruction': policy['acquisition_reference_instruction']}
            del item['refresh_attempts']
    return (json.dumps(decoded, ensure_ascii=False, default=str), True) if changed else (payload, False)


def projection_shape(rows, graph_value_schema=None):
    """Describe all projected columns without sampling or copying large values.

    Shapes describe omitted preview values, not replacement evidence rows.
    Collection counts and member fields are derived from every preview row.
    The complete data remains queryable through the same retained result_ref.
    """
    shapes = {}
    for row in rows:
        for key, value in row.items():
            shape = shapes.setdefault(key, {"types": set(), "fields": set(), "sizes": []})
            shape["types"].add(type(value).__name__)
            if isinstance(value, (list, tuple)):
                shape["sizes"].append(len(value))
                members = value
            elif isinstance(value, dict):
                shape["sizes"].append(len(value))
                members = [value]
            else:
                members = []
            for member in members:
                if isinstance(member, dict):
                    descriptor = (graph_value_schema or {}).get("fields", {}).get(key, {})
                    if isinstance(value, (list, tuple)):
                        descriptor = descriptor.get("items", {})
                    graph_node = member.get("label") in descriptor.get("nodes", ())
                    record = member.get("properties", member) if graph_node else member
                    if isinstance(record, dict):
                        shape["fields"].update(record)
                    if "key" in member and "properties" in member:
                        shape["fields"].add("key")
    return {key: {"types": sorted(shape["types"]),
                  **({"member_fields": sorted(shape["fields"])} if shape["fields"] else {}),
                  **({"size_min": min(shape["sizes"]), "size_max": max(shape["sizes"])} if shape["sizes"] else {})}
            for key, shape in shapes.items()}


def retained_result_delivery(payload: str, entry, state, *, available_tokens: int) -> str:
    """Return a standard-shaped preview; no legacy evidence-parts tool is needed."""
    standard = state.interface_standard
    if standard is None:
        # Standalone compatibility consumers lack an injected standard. Keeping
        # their evidence intact is preferable to inventing another schema.
        return payload
    decoded = json.loads(payload)
    policy = standard.document["model_delivery"]
    envelope = {key: deepcopy(decoded[key]) for key in policy["fields"] if key in decoded}
    envelope["rows"] = []
    preview = deepcopy(decoded["preview"])
    empty_complete = bool(preview["complete"] and not decoded.get("rows", []) and preview["total_rows"] == 0)
    preview.update(returned_rows=0, complete=empty_complete, status="complete" if empty_complete else "partial")
    envelope["preview"] = preview
    envelope.setdefault("diagnostics", []).append({
        "code": "model_preview_reduced", "path": "rows",
        "value": {"original_preview_rows": len(decoded.get("rows", [])), "delivered_rows": 0},
    })

    def encode(value):
        """Use the same JSON representation as the normal tool serializer."""
        return json.dumps(value, ensure_ascii=False, default=str)

    def fits(value):
        """Respect the request's actual remaining model input budget."""
        return estimate_tokens(encode(value), chars_per_token=state.chars_per_token) <= available_tokens

    metadata_reduced = False
    if not fits(envelope):
        metadata_reduced = True
        for key in reversed(policy["fields"]):
            if key not in policy["required_fields"]:
                envelope.pop(key, None)
        for key, selection in (("coverage", "coverage_fields"),
                               ("freshness", "freshness_fields"),
                               ("observations", "observation_fields")):
            envelope[key] = {name: value for name, value in envelope.get(key, {}).items()
                             if name in policy[selection]}
        envelope["diagnostics"] = [{"code": "model_metadata_reduced", "path": "",
                                     "value": {"original_chars": len(payload),
                                               "result_ref": decoded.get('result_ref'),
                                               "metadata_options": {"metadata": True}}}]
        observations = envelope["observations"]
        observations["groups"] = {
            key: {name: value for name, value in origin.items() if name in policy["origin_fields"]}
            for key, origin in observations.get("groups", {}).items()
        }
        # Overall freshness remains authoritative in its own status axis.
        observations.pop("assessments", None)
        while not fits(envelope) and observations.get("groups"):
            groups = observations["groups"]
            kept = list(groups)[:len(groups) // 2]
            # A retained origin must not refer to an omitted parent origin.
            while True:
                linked = [key for key in kept if not groups[key].get("parent_evidence_id")
                          or groups[key]["parent_evidence_id"] in kept]
                if linked == kept:
                    break
                kept = linked
            observations["groups"] = {key: groups[key] for key in kept}
            observations["default_evidence_ids"] = [
                key for key in observations.get("default_evidence_ids", []) if key in observations["groups"]
            ]
        for key in ("scope", "field_counts", "matched_field_counts"):
            if not fits(envelope):
                envelope["coverage"].pop(key, None)
        # Selection cardinality/completeness is mandatory even when no row fits.
    if not fits(envelope):
        raise ModelInputBudgetExceeded("remaining input budget cannot fit the infrastructure result contract")
    # Retry rows AFTER metadata compaction too. Preview reduction never changes
    # the retained selection, coverage or original freshness assessment.
    original_overrides = decoded.get("observations", {}).get("row_overrides", {})
    for index, row in enumerate(decoded.get("rows", [])):
        candidate = deepcopy(envelope)
        candidate["rows"].append(row)
        if not metadata_reduced and str(index) in original_overrides:
            candidate.setdefault("observations", {}).setdefault("row_overrides", {})[str(index)] = original_overrides[str(index)]
        candidate["preview"]["returned_rows"] = len(candidate["rows"])
        candidate["preview"]["complete"] = bool(decoded["preview"]["complete"] and len(candidate["rows"]) == len(decoded["rows"]))
        candidate["preview"]["status"] = "complete" if candidate["preview"]["complete"] else "partial"
        candidate["diagnostics"][-1]["value"]["delivered_rows"] = len(candidate["rows"])
        if not fits(candidate):
            break
        envelope = candidate
    if decoded.get("rows") and not envelope["rows"]:
        recovery = {"code": "model_preview_projection_required", "path": "rows", "value": {
            "instruction": "A retained row exceeds this preview budget. Use CALL topology.result($ref) YIELD row, "
                "project scalar fields or UNWIND a named collection from row. RETURN row repeats the oversized value. "
                "The shape below is metadata, not an empty/absent source result.",
            "result_ref": decoded.get("result_ref"), "columns": {}}}
        candidate = deepcopy(envelope)
        candidate["diagnostics"].append(recovery)
        if fits(candidate):
            envelope = candidate
            for key, shape in projection_shape(decoded["rows"], decoded.get("graph_value_schema")).items():
                candidate = deepcopy(envelope)
                candidate["diagnostics"][-1]["value"]["columns"][key] = shape
                if fits(candidate):
                    envelope = candidate
    entry.model_result_complete = bool(envelope["preview"]["complete"] and not metadata_reduced
                                       and not envelope.get('observations', {}).get('reference_only'))
    logger.info("INFRASTRUCTURE_PREVIEW request_id=%s result_ref=%s retained_rows=%s original_preview_rows=%s delivered_rows=%s metadata_reduced=%s available_tokens=%s",
                getattr(state, "request_id", None), decoded.get("result_ref"), preview.get("total_rows"),
                len(decoded.get("rows", [])), len(envelope["rows"]), metadata_reduced, available_tokens)
    return encode(envelope)
