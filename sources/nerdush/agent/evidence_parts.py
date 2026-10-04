from __future__ import annotations

import json
import re


from nerdush.agent.paging import estimate_tokens, split_evidence_payload
from nerdush.data_integrity import assert_payload_hash
from nerdush.tool_runtime import (
    current_tool_state,
    mark_evidence_parts_loaded,
    model_readable,
)


async def read_parts(
    evidence_refs: str,
    max_parts: int = 4,
    start_part: int = 1,
    *,
    allowed_tools: set[str] | None = None,
) -> dict:
    """Read bounded immutable evidence parts from the active request only."""
    bounded_parts = max(1, min(int(max_parts), 16))
    first_part = max(1, int(start_part))
    state = current_tool_state()
    if state is None:
        return {"error": "evidence_registry_unavailable"}
    requested = [
        item.strip() for item in re.split(r"[,\n]+", str(evidence_refs)) if item.strip()
    ]
    if not requested:
        return {"error": "evidence_refs_required"}
    entries = [
        entry
        for entry in state.entries.values()
        if (allowed_tools is None or entry.name in allowed_tools)
        and model_readable(entry)
        and entry.status == "ok"
        and entry.name not in {"consult_model", "read_evidence_parts"}
    ]
    by_id = {entry.evidence_id.upper(): entry for entry in entries}
    by_ref = {entry.evidence_ref: entry for entry in entries}
    loaded: list[dict[str, object]] = []
    pending: list[str] = []
    pending_count = 0
    blocked = False
    unknown: list[str] = []
    available = getattr(state, "model_input_available_tokens", None)
    ratio = getattr(state, "chars_per_token", 3.0)
    part_tokens = getattr(state, "evidence_part_tokens", 4_096)
    for requested_ref in requested:
        match = re.fullmatch(r"(.+?):part:(\d+)", requested_ref)
        base_ref = match.group(1) if match else requested_ref
        requested_part = int(match.group(2)) if match else None
        entry = by_ref.get(base_ref) or by_id.get(base_ref.upper())
        if entry is None:
            unknown.append(requested_ref)
            continue
        assert_payload_hash(entry.payload, entry.payload_hash)
        parts = split_evidence_payload(entry.payload, part_tokens, ratio)
        if requested_part is None and first_part > len(parts):
            unknown.append(f"{entry.evidence_ref}:part:{first_part}")
            continue
        indexes = (
            [requested_part]
            if requested_part is not None
            else range(first_part, len(parts) + 1)
        )
        for index in indexes:
            ref = f"{entry.evidence_ref}:part:{index}"
            if not 1 <= index <= len(parts):
                unknown.append(ref)
            elif len(loaded) < bounded_parts and not blocked:
                candidate = {
                    "evidence_id": entry.evidence_id,
                    "evidence_ref": ref,
                    "part": index,
                    "part_count": len(parts),
                    "source": entry.source,
                    "tool": entry.name,
                    "target": entry.target,
                    "observed_at": entry.fetched_at,
                    "payload_hash": entry.payload_hash,
                    "result": parts[index - 1],
                }
                # Measure the actual serialized response, including its
                # manifest, before acknowledging a part as model-visible.
                preview = {
                    "loaded": [*loaded, candidate],
                    "pending": pending,
                    "unknown": unknown,
                    "coverage": {"complete": False},
                }
                if available is not None and (
                    estimate_tokens(
                        json.dumps(preview, ensure_ascii=False, default=str),
                        chars_per_token=ratio,
                    )
                    + 64
                    > available
                ):
                    blocked = True
                    pending_count += 1
                    if not pending:
                        pending.append(ref)
                else:
                    loaded.append(candidate)
            else:
                pending_count += 1
                if not pending:
                    pending.append(ref)
    mark_evidence_parts_loaded(str(item["evidence_ref"]) for item in loaded)
    return {
        "loaded": loaded,
        "pending": pending,
        "next_ref": pending[0] if pending else None,
        "next_part": (int(pending[0].rsplit(":", 1)[1]) if pending else None),
        "unknown": unknown,
        "coverage": {
            "requested": len(requested),
            "loaded_parts": len(loaded),
            "pending_parts": pending_count,
            "complete": pending_count == 0 and not unknown,
        },
    }
