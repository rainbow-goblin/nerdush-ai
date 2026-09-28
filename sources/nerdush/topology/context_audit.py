"""Reproducible size and prompt-cache audit for fleet LLM context variants."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from .projection import compact_graph

AUDIT_SCHEMA = "fleet-context-audit/v1"
DEDUP_SCHEMA = "lossless-passport-bundle/v1"


# Produce json for versioned topology queries.
def _json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


# Produce digest for versioned topology queries.
def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


# Collect subtrees.
def _collect_subtrees(value: Any, counts: Counter[str], sizes: dict[str, int]) -> None:
    if not isinstance(value, (Mapping, list)):
        return
    rendered = _json(value)
    digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    counts[digest] += 1
    sizes[digest] = len(rendered)
    children = value.values() if isinstance(value, Mapping) else value
    for child in children:
        _collect_subtrees(child, counts, sizes)


def deduplicate_passports(
    passports: Sequence[Mapping[str, Any]], *, minimum_subtree_chars: int = 160
) -> dict[str, Any]:
    """Intern repeated JSON subtrees without dropping or summarizing any field."""

    roots = [dict(item) for item in passports]
    counts: Counter[str] = Counter()
    sizes: dict[str, int] = {}
    for passport in roots:
        _collect_subtrees(passport, counts, sizes)
    reusable = {
        digest
        for digest, count in counts.items()
        if count > 1 and sizes.get(digest, 0) >= minimum_subtree_chars
    }
    pool: dict[str, Any] = {}

    # Encode the requested value.
    def encode(value: Any) -> Any:
        if not isinstance(value, (Mapping, list)):
            return value
        digest = _digest(value)
        if digest in reusable:
            pool.setdefault(digest, copy.deepcopy(value))
            return {"__topology_ref__": digest}
        if isinstance(value, Mapping):
            return {str(key): encode(item) for key, item in value.items()}
        return [encode(item) for item in value]

    bundle = {
        "schema": DEDUP_SCHEMA,
        "encoding": "sha256-subtree-references",
        "pool": pool,
        "passports": [encode(item) for item in roots],
    }
    if restore_deduplicated_passports(bundle) != roots:
        raise RuntimeError("lossless passport deduplication round-trip failed")
    return bundle


def restore_deduplicated_passports(bundle: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Restore exact host-card/v1 documents from a deduplicated bundle."""

    pool = bundle.get("pool")
    pool = pool if isinstance(pool, Mapping) else {}

    # Decode the requested value.
    def decode(value: Any) -> Any:
        if isinstance(value, Mapping):
            if set(value) == {"__topology_ref__"}:
                digest = str(value["__topology_ref__"])
                if digest not in pool:
                    raise ValueError(f"unknown passport subtree reference: {digest}")
                return copy.deepcopy(pool[digest])
            return {str(key): decode(item) for key, item in value.items()}
        if isinstance(value, list):
            return [decode(item) for item in value]
        return value

    roots = bundle.get("passports")
    if not isinstance(roots, list):
        return []
    return [decode(item) for item in roots]


# Produce variant metrics for versioned topology queries.
def _variant_metrics(
    value: Mapping[str, Any], chars_per_token: float
) -> dict[str, Any]:
    rendered = _json(value)
    tokens = math.ceil(len(rendered) / chars_per_token) if rendered else 0
    return {
        "characters": len(rendered),
        "estimated_tokens": tokens,
        "sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
        "prompt_cache": {
            "placement": "stable_prefix",
            "cacheable_if_byte_identical": True,
            "candidate_prefix_tokens": tokens,
        },
    }


def audit_fleet_context(
    graph: Mapping[str, Any],
    passports: Sequence[Mapping[str, Any]],
    *,
    model_context_windows: Mapping[str, int],
    chars_per_token: float = 3.0,
) -> dict[str, Any]:
    """Compare compact, raw-full and lossless-deduplicated fleet contexts."""

    compact = {
        "schema": "fleet-llm-context/v1",
        "representation": "compact-host-summary",
        "topology": compact_graph(graph),
    }
    full = {
        "schema": "fleet-llm-context/v1",
        "representation": "full-host-passports",
        "topology": dict(graph),
        "host_passports": [dict(item) for item in passports],
    }
    deduplicated = {
        "schema": "fleet-llm-context/v1",
        "representation": "lossless-deduplicated-host-passports",
        "topology": dict(graph),
        "host_passports": deduplicate_passports(passports),
    }
    payloads = {
        "compact": compact,
        "full": full,
        "full_lossless_deduplicated": deduplicated,
    }
    variants = {
        name: _variant_metrics(payload, chars_per_token)
        for name, payload in payloads.items()
    }
    full_chars = variants["full"]["characters"]
    for metrics in variants.values():
        metrics["characters_vs_full_percent"] = round(
            (metrics["characters"] / full_chars * 100) if full_chars else 0.0,
            2,
        )
        metrics["model_windows"] = {
            name: {
                "context_tokens": int(window),
                "fits": metrics["estimated_tokens"] <= int(window),
                "context_used_percent": round(
                    metrics["estimated_tokens"] / int(window) * 100, 2
                ),
                "headroom_tokens": int(window) - metrics["estimated_tokens"],
            }
            for name, window in sorted(model_context_windows.items())
            if int(window) > 0
        }
    configured_windows = [int(value) for value in model_context_windows.values()]
    smallest_window = min(configured_windows) if configured_windows else 0
    lossless_tokens = variants["full_lossless_deduplicated"]["estimated_tokens"]
    return {
        "schema": AUDIT_SCHEMA,
        "generation": graph.get("generation"),
        "host_passports": len(passports),
        "chars_per_token": chars_per_token,
        "variants": variants,
        "deduplication": {
            "lossless_round_trip_verified": True,
            "characters_saved_vs_full": (
                variants["full"]["characters"]
                - variants["full_lossless_deduplicated"]["characters"]
            ),
        },
        "decision": {
            "smallest_configured_context_tokens": smallest_window,
            "full_lossless_fits_smallest_configured_window": bool(
                smallest_window and lossless_tokens <= smallest_window
            ),
            "recommended_representation": (
                "full_lossless_deduplicated"
                if smallest_window and lossless_tokens <= smallest_window
                else "compact"
            ),
            "note": (
                "Fit measures this fleet payload only; system prompt, conversation, "
                "tool schemas, output reserve and dynamic evidence still need headroom."
            ),
        },
    }
