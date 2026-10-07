"""Bound model-visible infrastructure metadata without changing retained evidence.

The shared YAML standard selects the envelope fields. A model delivery budget can
reduce a preview and optional metadata, but cannot turn a partial source read
into complete coverage or replace original provenance with a delivery timestamp.
"""

from __future__ import annotations

import json
from copy import deepcopy

from nerdush.agent.paging import estimate_tokens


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
    preview.update(returned_rows=0, complete=False, status="partial")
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
                                     "value": {"original_chars": len(payload)}}]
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
            observations["groups"] = {key: groups[key] for key in kept}
            observations["default_evidence_ids"] = [
                key for key in observations.get("default_evidence_ids", []) if key in observations["groups"]
            ]
        for key in ("scope", "missing_fields"):
            if not fits(envelope):
                envelope["coverage"].pop(key, None)
        if not fits(envelope):
            observations.pop("selection", None)
    else:
        # Prefix rows can accompany full metadata when they fit. No filtering,
        # aggregation or transformation of the retained selection occurs here.
        original_overrides = decoded.get("observations", {}).get("row_overrides", {})
        for index, row in enumerate(decoded.get("rows", [])):
            candidate = deepcopy(envelope)
            candidate["rows"].append(row)
            if str(index) in original_overrides:
                candidate.setdefault("observations", {}).setdefault("row_overrides", {})[str(index)] = original_overrides[str(index)]
            candidate["preview"]["returned_rows"] = len(candidate["rows"])
            candidate["preview"]["complete"] = bool(decoded["preview"]["complete"] and len(candidate["rows"]) == len(decoded["rows"]))
            candidate["preview"]["status"] = "complete" if candidate["preview"]["complete"] else "partial"
            if not fits(candidate):
                break
            envelope = candidate
        envelope["diagnostics"][-1]["value"]["delivered_rows"] = len(envelope["rows"])
    entry.model_result_complete = bool(envelope["preview"]["complete"] and not metadata_reduced)
    return encode(envelope)
