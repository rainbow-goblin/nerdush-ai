"""Universal Dependencies grammar frames for deterministic action routing.

The statistical language models perform tokenization, morphology and dependency
parsing.  This module applies reviewed application semantics to that UD output;
it does not attempt to reimplement the grammar of any supported language.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

UD_STANDARD = "universal-dependencies-v2"
GRAMMAR_FRAME_SCHEMA = "nerdush-ud-grammar-frame/v3"

_NON_CONTENT_UPOS = frozenset({"ADP", "AUX", "CCONJ", "DET", "PART", "PRON", "SCONJ"})
_NON_CONTENT_RELATIONS = frozenset(
    {"aux", "case", "cc", "cop", "det", "discourse", "expl", "iobj", "mark", "punct", "vocative"}
)
_ASSET_SLOT_BLOCKED_UPOS = frozenset(
    {"ADP", "AUX", "CCONJ", "DET", "PART", "PRON", "PUNCT", "SCONJ", "VERB"}
)
_PREDICATE_RELATIONS = frozenset(
    {"root", "conj", "parataxis", "advcl", "ccomp", "xcomp"}
)
_NEGATION_LEMMAS: dict[str, frozenset[str]] = {
    "en": frozenset({"no", "not", "never", "without"}),
    "ru": frozenset({"не", "нет", "ни", "никогда", "без"}),
    "es": frozenset({"no", "nunca", "jamás", "sin"}),
    "pt": frozenset({"não", "nunca", "jamais", "sem"}),
    "he": frozenset({"לא", "אין", "בלי", "לעולם"}),
}


def slot_surrogate(slot_type: str, position: int) -> str:
    """Return the stable parser token shared by compile and runtime paths."""

    if slot_type == "asset_ref":
        return f"srv{position + 1:03d}"
    if slot_type == "asset_selector":
        return "selector" if position == 0 else f"selector{position + 1}"
    return f"value{position + 1:03d}"


def _dep_base(value: object) -> str:
    return str(value or "").strip().lower().split(":", 1)[0]


def _casefold(value: object) -> str:
    return str(value or "").strip().casefold()


def _has_negative_polarity(feats: object) -> bool:
    return any(item.casefold() == "polarity=neg" for item in str(feats or "").split("|"))


def _morphology(feats: object) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in str(feats or "").split("|"):
        if "=" not in item:
            continue
        name, value = item.split("=", 1)
        if name and value:
            parsed[name] = value
    return parsed


def _is_content_anchor(token: object) -> bool:
    upos = str(getattr(token, "upos", "") or "").upper()
    relation = _dep_base(getattr(token, "deprel", ""))
    return upos not in _NON_CONTENT_UPOS and relation not in _NON_CONTENT_RELATIONS


def build_grammar_frame(
    language: str,
    tokens: Sequence[object],
    *,
    marker_to_slot: Mapping[str, str],
    slot_definitions: Mapping[str, object],
) -> dict[str, Any]:
    """Compile one model-produced UD tree into a reviewable grammar frame."""

    nodes: list[dict[str, Any]] = []
    semantic_anchors = 0
    lexical_anchors = 0
    allows_negation = False
    marker_lookup = {str(marker): str(slot) for marker, slot in marker_to_slot.items()}

    for index, token in enumerate(tokens):
        text = str(getattr(token, "text", "") or "")
        lemma = str(getattr(token, "lemma", "") or "")
        upos = str(getattr(token, "upos", "") or "").upper()
        relation = _dep_base(getattr(token, "deprel", ""))
        slot_name = marker_lookup.get(text)
        # The statistical parser may occasionally attach an opaque surrogate
        # with the ``punct`` relation even though its POS is PROPN.  Identity
        # placeholders are compiler-protected tokens, so recognize them before
        # filtering actual punctuation; otherwise a valid action frame can be
        # emitted without its required slot.
        if slot_name is None and (upos == "PUNCT" or relation == "punct"):
            continue

        head = int(getattr(token, "head", 0) or 0)
        node: dict[str, Any] = {
            "id": f"n{index}",
            "head": None if head == 0 else f"n{head - 1}",
            "deprel": relation or ("root" if head == 0 else "dep"),
            "morphology": _morphology(getattr(token, "feats", "")),
        }
        if slot_name is not None:
            definition = slot_definitions.get(slot_name)
            spec = dict(definition) if isinstance(definition, Mapping) else {}
            node.update(
                {
                    "kind": "slot",
                    "slot": slot_name,
                    "slot_type": str(spec.get("type", "text")),
                    "attachment_policy": (
                        "component"
                        if str(spec.get("type", "text"))
                        in {"asset_ref", "asset_selector"}
                        else "exact"
                    ),
                    "required": bool(spec.get("required", False)),
                    "max_tokens": int(spec.get("max_tokens", 3)),
                }
            )
        else:
            # Every literal authored in a reviewed phrase remains mandatory.
            # UD function words are often intent-bearing (for example,
            # Russian "что по {host}").  Treating PRON/ADP/iobj/case as
            # automatically optional reduced such phrases to a naked slot
            # that matched arbitrary conversation.
            semantic = _is_content_anchor(token)
            node.update(
                {
                    "kind": "token",
                    "lemma": lemma.casefold(),
                    "lower": text.casefold(),
                    "upos": upos,
                    "required": True,
                    "semantic": semantic,
                }
            )
            lexical_anchors += 1
            semantic_anchors += int(semantic)

        if (
            relation == "neg"
            or _has_negative_polarity(getattr(token, "feats", ""))
            or lemma.casefold() in _NEGATION_LEMMAS.get(language, frozenset())
        ):
            allows_negation = True
        nodes.append(node)

    if not lexical_anchors:
        raise ValueError("UD grammar frame contains no lexical anchors")
    return {
        "schema": GRAMMAR_FRAME_SCHEMA,
        "standard": UD_STANDARD,
        "language": language,
        "lexical_anchor_count": lexical_anchors,
        "semantic_anchor_count": semantic_anchors,
        "allows_negation": allows_negation,
        "reject_unmatched_predicates": True,
        "punctuation_policy": "sentence-and-clause-aware",
        "morphology_audit_only": True,
        "nodes": nodes,
    }


@dataclass(frozen=True, slots=True)
class GrammarMatch:
    rule_id: str
    start: int
    end: int
    slots: dict[str, str]


@dataclass(frozen=True, slots=True)
class _Token:
    index: int
    text: str
    lemma: str
    upos: str
    feats: str
    deprel: str
    head: int


def _tokens_from_doc(doc: Iterable[object]) -> list[_Token]:
    result: list[_Token] = []
    for fallback_index, token in enumerate(doc):
        index = int(getattr(token, "i", fallback_index))
        head_token = getattr(token, "head", None)
        if isinstance(head_token, int):
            # ``AnalyzedToken`` stores Universal Dependencies heads as
            # one-based indices with 0 denoting ROOT.  Supporting that form
            # lets the compiler verify a frame against its own backend output.
            head = index if head_token == 0 else head_token - 1
        else:
            head = (
                int(getattr(head_token, "i", index))
                if head_token is not None
                else index
            )
        result.append(
            _Token(
                index=index,
                text=str(getattr(token, "text", "") or ""),
                lemma=str(
                    getattr(token, "lemma_", "")
                    or getattr(token, "lemma", "")
                    or ""
                ),
                upos=str(
                    getattr(token, "pos_", "")
                    or getattr(token, "upos", "")
                    or ""
                ).upper(),
                feats=str(
                    getattr(token, "morph", "")
                    or getattr(token, "feats", "")
                    or ""
                ),
                deprel=_dep_base(
                    getattr(token, "dep_", "")
                    or getattr(token, "deprel", "")
                ),
                head=head,
            )
        )
    return result


def _root_of(token: _Token, by_index: Mapping[int, _Token]) -> int:
    current = token
    visited: set[int] = set()
    while current.index not in visited:
        visited.add(current.index)
        if current.deprel == "root" or current.head == current.index:
            return current.index
        parent = by_index.get(current.head)
        if parent is None:
            return current.index
        current = parent
    return current.index


def _frame_root(node_id: str, by_id: Mapping[str, Mapping[str, Any]]) -> str:
    current = node_id
    visited: set[str] = set()
    while current not in visited:
        visited.add(current)
        node = by_id.get(current)
        if node is None:
            return current
        head = node.get("head")
        if head is None or str(head) not in by_id:
            return current
        current = str(head)
    return current


def _token_matches(node: Mapping[str, Any], token: _Token) -> bool:
    if node.get("kind") == "slot":
        if node.get("slot_type") == "asset_ref":
            return token.upos not in _ASSET_SLOT_BLOCKED_UPOS
        if node.get("attachment_policy") == "component":
            return token.upos != "PUNCT"
        return token.upos != "PUNCT" and token.deprel != "punct"
    lemma = _casefold(node.get("lemma"))
    lower = _casefold(node.get("lower"))
    if lemma and token.lemma.casefold() != lemma:
        return False
    if not lemma and lower and token.text.casefold() != lower:
        return False
    upos = str(node.get("upos") or "").upper()
    if upos and token.upos and token.upos != upos:
        # Short operational phrases occasionally receive a different POS tag
        # than the same reviewed surface form inside the protected template.
        # Exact spelling plus exact lemma is still deterministic; inflected
        # variants retain the stricter POS requirement.
        return bool(lower and token.text.casefold() == lower)
    return True


def _relations_hold(
    nodes: Sequence[Mapping[str, Any]],
    mapping: Mapping[str, int],
    by_id: Mapping[str, Mapping[str, Any]],
    by_index: Mapping[int, _Token],
    *,
    complete: bool = False,
) -> bool:
    for node in nodes:
        node_id = str(node["id"])
        if node_id not in mapping:
            continue
        token = by_index[mapping[node_id]]
        # A protected placeholder and a real infrastructure identifier can
        # receive different dependency labels from the same statistical
        # parser (for example nsubj versus appos).  An asset_ref therefore
        # proves only clause membership here; its identity is proved by the
        # mandatory typed validator before route selection.  Literal nodes
        # that depend on the slot still retain their authored relations.
        if (
            node.get("kind") == "slot"
            and node.get("attachment_policy") == "component"
        ):
            continue
        # A literal whose authored head is the protected asset placeholder is
        # subject to the same parser instability as the placeholder itself.
        # For example, a terminal question mark changes Russian ``что`` from
        # ``nsubj`` to ``mark`` in the same ``Что с srv001`` surface form.
        # The reviewed literal remains mandatory and every mapped node must
        # still belong to one dependency component, so this is not a wildcard.
        head_id = node.get("head")
        if (
            head_id in by_id
            and by_id[str(head_id)].get("kind") == "slot"
            and by_id[str(head_id)].get("attachment_policy") == "component"
        ):
            continue
        expected_relation = _dep_base(node.get("deprel"))
        if expected_relation == "root":
            if token.deprel != "root" and token.head != token.index:
                return False
            continue
        if head_id in mapping:
            if token.head != mapping[str(head_id)]:
                return False
            if expected_relation and token.deprel != expected_relation:
                return False
        elif (
            complete
            and head_id in by_id
            and bool(by_id[str(head_id)].get("required"))
        ):
            return False
    return True


def _slot_positions(
    root_index: int,
    *,
    max_tokens: int,
    component_root: int,
    mapped_anchor_positions: set[int],
    by_index: Mapping[int, _Token],
) -> list[int]:
    if max_tokens <= 1:
        return [root_index]
    positions: list[int] = []
    for token in by_index.values():
        if _root_of(token, by_index) != component_root or token.index in mapped_anchor_positions:
            continue
        current = token
        visited: set[int] = set()
        while current.index not in visited:
            visited.add(current.index)
            if current.index == root_index:
                positions.append(token.index)
                break
            if current.head == current.index or current.head not in by_index:
                break
            current = by_index[current.head]
    positions = sorted(set(positions))
    if not positions or len(positions) > max_tokens:
        return [root_index]
    if positions[-1] - positions[0] + 1 != len(positions):
        return [root_index]
    return positions


class GrammarFrameMatcher:
    """Match reviewed semantic frames against model-produced UD trees."""

    def __init__(self, frames: Mapping[str, Mapping[str, Any]] | None = None) -> None:
        self._frames: dict[str, dict[str, Any]] = {
            str(rule_id): dict(frame) for rule_id, frame in (frames or {}).items()
        }

    def add(self, rule_id: str, frame: Mapping[str, Any]) -> None:
        self._frames[rule_id] = dict(frame)

    def __call__(
        self,
        doc: Iterable[object],
        *,
        fixed_slots: Mapping[str, Mapping[int, str]] | None = None,
        require_fixed_asset_slots: bool = False,
        diagnostics: dict[str, Any] | None = None,
    ) -> list[GrammarMatch]:
        tokens = _tokens_from_doc(doc)
        by_index = {token.index: token for token in tokens}
        matches: list[GrammarMatch] = []
        for rule_id, frame in self._frames.items():
            frame_matches, reason = self._match_frame(
                rule_id,
                frame,
                tokens,
                by_index,
                fixed_slots=fixed_slots or {},
                require_fixed_asset_slots=require_fixed_asset_slots,
            )
            matches.extend(frame_matches)
            if diagnostics is not None:
                reason_counts = diagnostics.setdefault("reason_counts", {})
                reason_counts[reason] = int(reason_counts.get(reason, 0)) + 1
                rule_reasons = diagnostics.setdefault("rule_reasons", {})
                rule_reasons[rule_id] = reason
        return matches

    def _match_frame(
        self,
        rule_id: str,
        frame: Mapping[str, Any],
        tokens: Sequence[_Token],
        by_index: Mapping[int, _Token],
        *,
        fixed_slots: Mapping[str, Mapping[int, str]],
        require_fixed_asset_slots: bool,
    ) -> tuple[list[GrammarMatch], str]:
        raw_nodes = frame.get("nodes")
        if not isinstance(raw_nodes, list):
            return [], "invalid_frame"
        nodes = [dict(node) for node in raw_nodes if isinstance(node, Mapping)]
        required = [node for node in nodes if bool(node.get("required"))]
        by_id = {str(node["id"]): node for node in nodes if node.get("id")}
        if not required:
            return [], "invalid_frame"
        if not any(node.get("kind") != "slot" for node in required):
            return [], "invalid_frame"

        required.sort(
            key=lambda node: (
                0 if _dep_base(node.get("deprel")) == "root" else 1,
                1 if node.get("kind") == "slot" else 0,
                str(node.get("id")),
            )
        )
        candidates: dict[str, list[int]] = {}
        for node in required:
            node_id = str(node["id"])
            slot_name = str(node.get("slot") or "")
            if node.get("kind") == "slot" and slot_name in fixed_slots:
                candidates[node_id] = [
                    token_index
                    for token_index in fixed_slots[slot_name]
                    if token_index in by_index
                    and (
                        node.get("slot_type") == "asset_ref"
                        or _token_matches(node, by_index[token_index])
                    )
                ]
            elif (
                require_fixed_asset_slots
                and node.get("kind") == "slot"
                and node.get("slot_type") == "asset_ref"
            ):
                candidates[node_id] = []
            else:
                candidates[node_id] = [
                    token.index for token in tokens if _token_matches(node, token)
                ]
        if any(not values for values in candidates.values()):
            missing = [
                node
                for node in required
                if not candidates.get(str(node["id"]), [])
            ]
            if any(node.get("kind") != "slot" for node in missing):
                return [], "lemma_mismatch"
            if any(
                node.get("kind") == "slot"
                and node.get("slot_type") == "asset_ref"
                for node in missing
            ):
                # Report an unverified asset only when the reviewed intent
                # anchors themselves can form a valid partial frame.  This
                # keeps ordinary conversation from being diagnosed as a bad
                # hostname merely because every host frame also needs a slot.
                anchors = [node for node in required if node.get("kind") != "slot"]
                anchor_match = False

                def visit_anchors(
                    position: int, mapping: dict[str, int], used: set[int]
                ) -> None:
                    nonlocal anchor_match
                    if anchor_match:
                        return
                    if position == len(anchors):
                        anchor_match = _relations_hold(
                            anchors,
                            mapping,
                            by_id,
                            by_index,
                            complete=False,
                        )
                        return
                    node = anchors[position]
                    node_id = str(node["id"])
                    for token_index in candidates[node_id]:
                        if token_index in used:
                            continue
                        mapping[node_id] = token_index
                        used.add(token_index)
                        if _relations_hold(
                            anchors[: position + 1],
                            mapping,
                            by_id,
                            by_index,
                        ):
                            visit_anchors(position + 1, mapping, used)
                        used.remove(token_index)
                        mapping.pop(node_id, None)

                visit_anchors(0, {}, set())
                return (
                    ([], "asset_not_verified")
                    if anchor_match
                    else ([], "dependency_mismatch")
                )
            return [], "slot_extraction_failed"
        found: list[dict[str, int]] = []

        def visit(position: int, mapping: dict[str, int], used: set[int]) -> None:
            if position == len(required):
                if _relations_hold(
                    required,
                    mapping,
                    by_id,
                    by_index,
                    complete=True,
                ):
                    found.append(dict(mapping))
                return
            node = required[position]
            node_id = str(node["id"])
            for token_index in candidates[node_id]:
                if token_index in used:
                    continue
                mapping[node_id] = token_index
                used.add(token_index)
                if _relations_hold(required[: position + 1], mapping, by_id, by_index):
                    visit(position + 1, mapping, used)
                used.remove(token_index)
                mapping.pop(node_id, None)

        visit(0, {}, set())
        if not found:
            return [], "dependency_mismatch"
        results: list[GrammarMatch] = []
        negative_lemmas = _NEGATION_LEMMAS.get(str(frame.get("language")), frozenset())
        rejected_for_negation = False
        rejected_for_extra_predicate = False
        rejected_for_component = False
        for mapping in found:
            runtime_roots = {
                node_id: _root_of(by_index[index], by_index)
                for node_id, index in mapping.items()
            }
            frame_roots = {
                node_id: _frame_root(node_id, by_id) for node_id in mapping
            }
            node_ids = tuple(mapping)
            if any(
                frame_roots[left] == frame_roots[right]
                and runtime_roots[left] != runtime_roots[right]
                for offset, left in enumerate(node_ids)
                for right in node_ids[offset + 1 :]
            ):
                rejected_for_component = True
                continue
            component_roots = set(runtime_roots.values())
            component = [
                token
                for token in tokens
                if _root_of(token, by_index) in component_roots
            ]
            has_negation = any(
                token.deprel == "neg"
                or _has_negative_polarity(token.feats)
                or token.lemma.casefold() in negative_lemmas
                for token in component
            )
            if has_negation and not bool(frame.get("allows_negation")):
                rejected_for_negation = True
                continue
            if bool(frame.get("reject_unmatched_predicates", True)):
                mapped = set(mapping.values())
                extra_predicate = any(
                    token.upos in {"VERB", "AUX"}
                    and token.deprel in _PREDICATE_RELATIONS
                    and token.index not in mapped
                    for token in component
                )
                if extra_predicate:
                    rejected_for_extra_predicate = True
                    continue

            slots: dict[str, str] = {}
            span_positions = set(mapping.values())
            anchor_positions = {
                mapping[str(node["id"])]
                for node in required
                if node.get("kind") != "slot"
            }
            for node in required:
                if node.get("kind") != "slot":
                    continue
                slot_root = mapping[str(node["id"])]
                positions = _slot_positions(
                    slot_root,
                    max_tokens=int(node.get("max_tokens", 3)),
                    component_root=_root_of(by_index[slot_root], by_index),
                    mapped_anchor_positions=anchor_positions,
                    by_index=by_index,
                )
                span_positions.update(positions)
                slot_name = str(node["slot"])
                fixed_value = fixed_slots.get(slot_name, {}).get(slot_root)
                slots[slot_name] = (
                    fixed_value
                    if fixed_value is not None
                    else " ".join(by_index[index].text for index in positions).strip()
                )
            if not span_positions:
                continue
            results.append(
                GrammarMatch(
                    rule_id=rule_id,
                    start=min(span_positions),
                    end=max(span_positions) + 1,
                    slots=slots,
                )
            )
        if results:
            return results, "matched"
        if rejected_for_extra_predicate:
            return [], "extra_predicate"
        if rejected_for_negation:
            return [], "negation_mismatch"
        if rejected_for_component:
            return [], "dependency_mismatch"
        return [], "slot_extraction_failed"
