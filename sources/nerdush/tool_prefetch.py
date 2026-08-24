from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field
from typing import Any

from nerdush.config import ToolPrefetchSettings
from nerdush.tool_runtime import canonical_arguments

_PREFETCH_BLOCK_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE | re.UNICODE)
    for pattern in (
        # Russian
        r"\bтолько\s+(?:на\s+уровне\s+)?проектирован",
        r"\bтолько\s+проектируем\b",
        r"\bне\s+(?:запускай|запускать|используй|использовать)\s+(?:никакие\s+)?инструмент",
        r"\bбез\s+(?:запуска\s+)?инструмент",
        r"\bне\s+обращайся\s+(?:к\s+)?(?:live|лайв|живой|реальной)\b",
        r"\bбез\s+(?:доступа\s+к\s+)?(?:live|лайв|живой|реальной)\b",
        r"\bничего\s+не\s+запускай\b",
        r"\bне\s+сканируй\b",
        # English
        r"\b(?:design|planning)\s+only\b",
        r"\bno\s+live\s+(?:access|infrastructure|calls?)\b",
        r"\bdo\s+not\s+(?:access|query|contact)\s+(?:the\s+)?live\b",
        r"\bdo\s+not\s+use\s+(?:any\s+)?tools?\b",
        r"\bwithout\s+(?:any\s+)?tools?\b",
        r"\b(?:run|execute)\s+nothing\b",
        r"\bdo\s+not\s+scan\b",
        # Hebrew
        r"רק\s+תכנון",
        r"אל\s+תיגש[^\n]{0,40}(?:live|לתשתית|לתשתיות)",
        r"אל\s+תפעיל[^\n]{0,30}(?:כלים|דבר)",
        r"בלי\s+כלים",
        # Spanish
        r"\bsolo\s+(?:a\s+nivel\s+de\s+)?diseñ[oa]\b",
        r"\bno\s+accedas?[^\n]{0,30}\blive\b",
        r"\bno\s+uses?\s+(?:ninguna\s+)?herramientas?\b",
        r"\bsin\s+herramientas?\b",
        r"\bno\s+ejecutes?\s+nada\b",
        # Portuguese
        r"\bapenas\s+(?:o\s+)?planejamento\b",
        r"\bn[aã]o\s+acesse?[^\n]{0,30}\blive\b",
        r"\bn[aã]o\s+use\s+(?:nenhuma\s+)?ferramentas?\b",
        r"\bsem\s+ferramentas?\b",
        r"\bn[aã]o\s+execute\s+nada\b",
    )
)

_PREFETCH_ALLOW_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE | re.UNICODE)
    for pattern in (
        # An override must be explicit; ordinary task wording does not clear a block.
        r"\b(?:разрешаю|можешь|можно)\b[^\n]{0,50}\b(?:live|лайв|инструмент)",
        r"\bиспользуй\s+(?:live|лайв|инструмент)",
        r"\b(?:live\s+access\s+is\s+allowed|you\s+may\s+(?:use|access)[^\n]{0,30}(?:live|tools?))\b",
        r"(?:מותר|אפשר)[^\n]{0,40}(?:live|כלים|תשתית)",
        r"\b(?:permito|puedes)\b[^\n]{0,40}\b(?:live|herramientas?)\b",
        r"\b(?:autorizo|pode)\b[^\n]{0,40}\b(?:live|ferramentas?)\b",
    )
)


def prefetch_block_reason(user_messages: list[str]) -> str | None:
    """Keep an explicit no-live policy until a later explicit user override.

    Only user messages participate. Assistant acknowledgements cannot invent or
    clear authorization, and ordinary requests do not silently relax it.
    """

    blocked = False
    for message in user_messages:
        if any(pattern.search(message) for pattern in _PREFETCH_ALLOW_PATTERNS):
            blocked = False
        elif any(pattern.search(message) for pattern in _PREFETCH_BLOCK_PATTERNS):
            blocked = True
    return "explicit_user_no_live_policy" if blocked else None


@dataclass(slots=True)
class ToolExperienceNeighbor:
    similarity: float
    agent_tools: list[dict[str, Any]]
    prefetched_tools: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class PrefetchSuggestion:
    name: str
    arguments: dict[str, Any]
    confidence: float
    support: int
    estimated_result_chars: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "arguments": self.arguments,
            "confidence": round(self.confidence, 4),
            "support": self.support,
            "estimated_result_chars": self.estimated_result_chars,
        }


@dataclass(slots=True)
class PrefetchRanking:
    suggestions: list[PrefetchSuggestion]
    eligible_count: int
    candidates: list[dict[str, Any]]


@dataclass(slots=True)
class PrefetchLookup:
    observation_id: str | None
    suggestions: list[PrefetchSuggestion]
    neighbor_count: int = 0
    max_similarity: float | None = None
    neighbor_similarities: list[float] = field(default_factory=list)
    eligible_count: int = 0
    candidate_tools: list[dict[str, Any]] = field(default_factory=list)


def arguments_are_prefetch_safe(arguments: dict[str, Any]) -> bool:
    """Never replay entity-bearing string arguments from a previous request."""

    for value in arguments.values():
        if isinstance(value, str) and value:
            return False
        if isinstance(value, (dict, list, tuple, set)):
            return False
    return True


def _safe_calls(
    calls: list[dict[str, Any]], safe_tools: set[str]
) -> list[tuple[str, dict[str, Any], int]]:
    result: list[tuple[str, dict[str, Any], int]] = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        name = str(call.get("name", ""))
        arguments = call.get("arguments") or {}
        if name not in safe_tools or not isinstance(arguments, dict):
            continue
        if not arguments_are_prefetch_safe(arguments):
            continue
        result.append((name, dict(arguments), int(call.get("result_chars", 0) or 0)))
    return result


def analyze_prefetch_candidates(
    neighbors: list[ToolExperienceNeighbor],
    settings: ToolPrefetchSettings,
) -> PrefetchRanking:
    """Rank speculative read-only tools from semantic request experience.

    Experience is aggregated at the *tool* level rather than the exact-argument
    signature level. Exact arguments remain important for request-local cache/dedup,
    but historical variations such as ``limit=50`` vs ``limit=100`` must not split
    the semantic evidence that a tool itself is useful. The argument set to replay is
    chosen by similarity-weighted mode among prior safe agent calls.
    """

    eligible = [
        item for item in neighbors if item.similarity >= settings.similarity_threshold
    ]
    if not eligible:
        return PrefetchRanking(suggestions=[], eligible_count=0, candidates=[])

    safe_tools = set(settings.safe_tools)
    buckets: dict[str, dict[str, Any]] = {}

    # Build tool-level observations and a similarity-weighted vote for which safe
    # argument variant should be replayed. One request contributes at most one vote
    # per exact argument variant, avoiding accidental amplification by duplicates.
    for neighbor in eligible:
        weight = max(neighbor.similarity, 0.0)
        if weight <= 0:
            continue
        seen_variants: set[tuple[str, str]] = set()
        for name, arguments, size in _safe_calls(neighbor.agent_tools, safe_tools):
            bucket = buckets.setdefault(
                name,
                {
                    "sizes": [],
                    "argument_variants": {},
                },
            )
            if size > 0:
                bucket["sizes"].append(size)
            canonical = canonical_arguments(arguments)
            variant_key = (name, canonical)
            if variant_key in seen_variants:
                continue
            seen_variants.add(variant_key)
            variant = bucket["argument_variants"].setdefault(
                canonical,
                {
                    "arguments": arguments,
                    "weight": 0.0,
                    "support": 0,
                },
            )
            variant["weight"] += weight
            variant["support"] += 1

    ranked: list[tuple[PrefetchSuggestion, dict[str, Any]]] = []
    diagnostics: list[dict[str, Any]] = []

    for name, bucket in buckets.items():
        positive_weight = 0.0
        observable_weight = 0.0
        support = 0

        for neighbor in eligible:
            weight = max(neighbor.similarity, 0.0)
            if weight <= 0:
                continue
            agent_names = {
                call_name
                for call_name, _arguments, _size in _safe_calls(
                    neighbor.agent_tools, safe_tools
                )
            }
            prefetched_names = {
                call_name
                for call_name, _arguments, _size in _safe_calls(
                    neighbor.prefetched_tools, safe_tools
                )
            }

            if name in agent_names:
                positive_weight += weight
                observable_weight += weight
                support += 1
            elif name in prefetched_names:
                # Censored observation: the model already had this tool's evidence.
                # Not requesting it again cannot be treated as a negative signal.
                continue
            else:
                observable_weight += weight

        variants = bucket["argument_variants"]
        if not variants or observable_weight <= 0:
            continue
        chosen_canonical, chosen = max(
            variants.items(),
            key=lambda item: (
                item[1]["weight"],
                item[1]["support"],
                item[0],
            ),
        )
        confidence = positive_weight / observable_weight
        sizes = bucket["sizes"]
        estimated = (
            int(statistics.median(sizes)) if sizes else settings.default_result_chars
        )

        suggestion = PrefetchSuggestion(
            name=name,
            arguments=dict(chosen["arguments"]),
            confidence=confidence,
            support=support,
            estimated_result_chars=estimated,
        )
        diagnostic = {
            **suggestion.as_dict(),
            "argument_variant_support": chosen["support"],
            "argument_variant_weight": round(chosen["weight"], 4),
            "argument_variant": chosen_canonical,
            "selected": False,
            "rejected_reason": None,
        }

        if support < settings.min_support:
            diagnostic["rejected_reason"] = "min_support"
            diagnostics.append(diagnostic)
            continue
        if confidence < settings.min_confidence:
            diagnostic["rejected_reason"] = "min_confidence"
            diagnostics.append(diagnostic)
            continue
        if estimated > settings.max_candidate_result_chars:
            diagnostic["rejected_reason"] = "max_candidate_result_chars"
            diagnostics.append(diagnostic)
            continue
        ranked.append((suggestion, diagnostic))

    ranked.sort(
        key=lambda pair: (
            -pair[0].confidence,
            -pair[0].support,
            pair[0].estimated_result_chars,
            pair[0].name,
        )
    )

    selected: list[PrefetchSuggestion] = []
    estimated_total = 0
    for suggestion, diagnostic in ranked:
        if len(selected) >= settings.max_tools:
            diagnostic["rejected_reason"] = "max_tools"
            diagnostics.append(diagnostic)
            continue
        next_total = estimated_total + suggestion.estimated_result_chars
        if next_total > settings.max_estimated_result_chars:
            diagnostic["rejected_reason"] = "estimated_payload_budget"
            diagnostics.append(diagnostic)
            continue
        selected.append(suggestion)
        estimated_total = next_total
        diagnostic["selected"] = True
        diagnostics.append(diagnostic)

    diagnostics.sort(
        key=lambda item: (
            not bool(item.get("selected")),
            -float(item.get("confidence", 0.0)),
            -int(item.get("support", 0)),
            str(item.get("name", "")),
        )
    )
    return PrefetchRanking(
        suggestions=selected,
        eligible_count=len(eligible),
        candidates=diagnostics,
    )


def rank_prefetch_candidates(
    neighbors: list[ToolExperienceNeighbor],
    settings: ToolPrefetchSettings,
) -> list[PrefetchSuggestion]:
    """Compatibility wrapper used by tests and callers interested only in selection."""

    return analyze_prefetch_candidates(neighbors, settings).suggestions
