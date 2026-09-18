"""Universal Dependencies grammar frames for deterministic action routing.

The statistical language models perform tokenization, morphology and dependency
parsing.  This module applies reviewed application semantics to that UD output;
it does not attempt to reimplement the grammar of any supported language.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

UD_STANDARD = "universal-dependencies-v2"
GRAMMAR_FRAME_SCHEMA_V5 = "nerdush-ud-grammar-frame/v5"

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
_V5_PREDICATE_RELATIONS = _PREDICATE_RELATIONS | frozenset(
    {"acomp", "pcomp", "relcl"}
)
_V5_FUNCTION_RELATIONS = frozenset(
    {"aux", "case", "cc", "cop", "det", "discourse", "expl", "mark", "punct", "vocative"}
)
_V5_CONTENT_UPOS = frozenset({"ADJ", "ADV", "NOUN", "NUM", "PROPN", "VERB"})
_V5_POLITE_LEMMAS: dict[str, frozenset[str]] = {
    "en": frozenset({"i", "me", "please"}),
    "ru": frozenset({"мне", "я", "пожалуйста"}),
    "es": frozenset({"favor", "me", "yo"}),
    "pt": frozenset({"favor", "me", "mim", "eu"}),
    "he": frozenset({"בבקשה", "לי"}),
}
_NEGATION_LEMMAS: dict[str, frozenset[str]] = {
    "en": frozenset({"no", "not", "never", "without"}),
    "ru": frozenset({"не", "нет", "ни", "никогда", "без"}),
    "es": frozenset({"no", "nunca", "jamás", "sin"}),
    "pt": frozenset({"não", "nunca", "jamais", "sem"}),
    "he": frozenset({"לא", "אין", "בלי", "לעולם"}),
}

_UD_V2_BASE_RELATIONS = frozenset(
    {
        "acl", "advcl", "advmod", "amod", "appos", "aux", "case", "cc",
        "ccomp", "clf", "compound", "conj", "cop", "csubj", "dep", "det",
        "discourse", "dislocated", "expl", "fixed", "flat", "goeswith", "iobj",
        "list", "mark", "nmod", "nsubj", "nummod", "obj", "obl", "orphan",
        "parataxis", "punct", "reparandum", "root", "vocative", "xcomp",
        # Accepted parser compatibility relations normalized by grammar_v5.
        "acomp", "pcomp", "relcl",
    }
)


def slot_surrogate(slot_type: str, position: int) -> str:
    """Return the stable parser token shared by compile and runtime paths."""

    if slot_type == "asset_ref":
        return f"srv{position + 1:03d}"
    if slot_type == "asset_selector":
        return "selector" if position == 0 else f"selector{position + 1}"
    return f"value{position + 1:03d}"


def _dep_base(value: object) -> str:
    relation = str(value or "").strip().lower()
    if len(relation) >= 2 and relation[0] == relation[-1] and relation[0] in "'\"":
        relation = relation[1:-1].strip()
    return relation.split(":", 1)[0]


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


class GrammarFrameValidationError(ValueError):
    """A compiled grammar frame violates the selected schema contract."""


def grammar_frame_violations(
    frame: Mapping[str, Any],
    *,
    expected_schema: str = GRAMMAR_FRAME_SCHEMA_V5,
) -> tuple[str, ...]:
    """Return deterministic structural violations for a v5 grammar frame."""

    violations: list[str] = []
    if str(frame.get("schema") or "") != expected_schema:
        violations.append("schema_mismatch")
    raw_nodes = frame.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        return (*violations, "nodes_missing")
    nodes = [dict(node) for node in raw_nodes if isinstance(node, Mapping)]
    if len(nodes) != len(raw_nodes):
        violations.append("node_not_mapping")
    ids = [str(node.get("id") or "") for node in nodes]
    if any(not node_id for node_id in ids):
        violations.append("node_id_missing")
    if len(ids) != len(set(ids)):
        violations.append("node_id_duplicate")
    by_id = {str(node["id"]): node for node in nodes if node.get("id")}
    root_ids = [
        node_id for node_id, node in by_id.items() if node.get("head") is None
    ]
    relation_roots = [
        node_id
        for node_id, node in by_id.items()
        if _dep_base(node.get("deprel")) == "root"
    ]
    if len(root_ids) != 1:
        violations.append("root_count")
    if set(root_ids) != set(relation_roots):
        violations.append("root_relation_mismatch")
    dangling = [
        node_id
        for node_id, node in by_id.items()
        if node.get("head") is not None and str(node.get("head")) not in by_id
    ]
    if dangling:
        violations.append("dangling_head")

    for node_id in by_id:
        current = node_id
        visited: set[str] = set()
        cycle = False
        while current in by_id:
            if current in visited:
                cycle = True
                break
            visited.add(current)
            head = by_id[current].get("head")
            if head is None:
                break
            current = str(head)
        if cycle:
            violations.append("dependency_cycle")
            break

    if len(root_ids) == 1 and not dangling:
        root_id = root_ids[0]
        disconnected = False
        for node_id in by_id:
            current = node_id
            visited: set[str] = set()
            while current in by_id and current not in visited and current != root_id:
                visited.add(current)
                head = by_id[current].get("head")
                if head is None:
                    break
                current = str(head)
            if current != root_id:
                disconnected = True
                break
        if disconnected:
            violations.append("disconnected_graph")

    semantic_ids = {
        node_id
        for node_id, node in by_id.items()
        if node.get("kind") != "slot" and bool(node.get("semantic"))
    }
    slot_ids = {
        node_id for node_id, node in by_id.items() if node.get("kind") == "slot"
    }
    selector_slot_ids = {
        node_id
        for node_id in slot_ids
        if str(by_id[node_id].get("slot_type") or "") == "asset_selector"
    }
    if selector_slot_ids and not semantic_ids:
        violations.append("slot_without_semantic_anchor")
    if (
        slot_ids
        and semantic_ids
        and len(root_ids) == 1
        and not dangling
        and "disconnected_graph" in violations
    ):
        # The one-component invariant above proves undirected reachability.
        # Keep a dedicated diagnostic so future optional-node schemas cannot
        # silently weaken the typed-slot contract.
        violations.append("slot_not_reachable")

    seen_slots: set[str] = set()
    for node_id in slot_ids:
        slot = str(by_id[node_id].get("slot") or "")
        if not slot:
            violations.append("slot_name_missing")
        elif slot in seen_slots:
            violations.append("slot_duplicate")
        seen_slots.add(slot)
    if any(
        relation not in _UD_V2_BASE_RELATIONS
        for node in nodes
        if (relation := _dep_base(node.get("deprel")))
    ):
        violations.append("unknown_dependency_relation")
    return tuple(dict.fromkeys(violations))


def validate_grammar_frame(
    frame: Mapping[str, Any],
    *,
    expected_schema: str = GRAMMAR_FRAME_SCHEMA_V5,
) -> None:
    """Raise one stable error when a compiled frame is not safe to load."""

    violations = grammar_frame_violations(frame, expected_schema=expected_schema)
    if violations:
        raise GrammarFrameValidationError(
            "invalid grammar frame: " + ", ".join(violations)
        )


def build_grammar_frame_v5(
    language: str,
    tokens: Sequence[object],
    *,
    marker_to_slot: Mapping[str, str],
    slot_definitions: Mapping[str, object],
    match_scope: str = "full_clause",
) -> dict[str, Any]:
    """Compile a validated v5 Universal Dependencies frame."""

    if match_scope not in {"full_clause", "full_utterance", "evidence"}:
        raise ValueError(f"Unsupported grammar v5 match scope: {match_scope}")
    marker_lookup = {
        str(marker): str(slot) for marker, slot in marker_to_slot.items()
    }
    raw_heads: dict[int, int | None] = {}
    retained: set[int] = set()
    for index, token in enumerate(tokens):
        text = str(getattr(token, "text", "") or "")
        upos = str(getattr(token, "upos", "") or "").upper()
        relation = _dep_base(getattr(token, "deprel", ""))
        slot_name = marker_lookup.get(text)
        raw_head = int(getattr(token, "head", 0) or 0)
        raw_heads[index] = None if raw_head == 0 else raw_head - 1
        if slot_name is not None or (upos != "PUNCT" and relation != "punct"):
            retained.add(index)

    def retained_head(index: int) -> int | None:
        head = raw_heads.get(index)
        visited = {index}
        while head is not None and head not in retained:
            if head in visited:
                return None
            visited.add(head)
            head = raw_heads.get(head)
        return head

    roots = [index for index in sorted(retained) if retained_head(index) is None]
    if not roots:
        raise ValueError("Grammar v5 dependency graph has no root")
    # Some small production language models emit a dependency forest for
    # imperative or elliptical phrases (for example Portuguese "Mostre o
    # status").  Preserve every parser edge and connect only the additional
    # roots to the first surface root.  The runtime applies the same
    # deterministic normalization, so the frame remains strict and has one
    # reviewable component instead of silently dropping useful phrases.
    primary_root = roots[0]

    compact_ids = {
        original: f"n{number}" for number, original in enumerate(sorted(retained))
    }
    nodes: list[dict[str, Any]] = []
    semantic_anchors = 0
    lexical_anchors = 0
    negative = False
    for index, token in enumerate(tokens):
        if index not in retained:
            continue
        text = str(getattr(token, "text", "") or "")
        lemma = str(getattr(token, "lemma", "") or "")
        upos = str(getattr(token, "upos", "") or "").upper()
        relation = _dep_base(getattr(token, "deprel", ""))
        slot_name = marker_lookup.get(text)
        parent = retained_head(index)
        if parent is None and index != primary_root:
            parent = primary_root
            relation = "parataxis"
        if parent is None:
            relation = "root"
        elif relation == "root":
            # A retained ancestor proves this token is not the frame root.
            relation = "dep"
        morphology = _morphology(getattr(token, "feats", ""))
        node: dict[str, Any] = {
            "id": compact_ids[index],
            "source_token_index": index,
            "head": compact_ids.get(parent) if parent is not None else None,
            "deprel": relation or ("root" if parent is None else "dep"),
            "morphology": morphology,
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
            if not lemma:
                raise ValueError("Grammar v5 token has no lemma")
            semantic = _is_content_anchor(token)
            node.update(
                {
                    "kind": "token",
                    "lemma": lemma.casefold(),
                    "lower": text.casefold(),
                    "upos": upos,
                    "required": True,
                    "semantic": semantic,
                    # Release A uses morphology for polarity. Other selected
                    # features remain review metadata until independently
                    # qualified against the multilingual recall corpus.
                    "morph_constraints": (
                        {"Polarity": morphology["Polarity"]}
                        if "Polarity" in morphology
                        else {}
                    ),
                }
            )
            lexical_anchors += 1
            semantic_anchors += int(semantic)
        if (
            relation == "neg"
            or _has_negative_polarity(getattr(token, "feats", ""))
            or lemma.casefold() in _NEGATION_LEMMAS.get(language, frozenset())
        ):
            negative = True
        nodes.append(node)

    if not lexical_anchors:
        raise ValueError("Grammar v5 frame contains no lexical anchors")
    frame = {
        "schema": GRAMMAR_FRAME_SCHEMA_V5,
        "standard": UD_STANDARD,
        "language": language,
        "lexical_anchor_count": lexical_anchors,
        "semantic_anchor_count": semantic_anchors,
        "expected_polarity": "negative" if negative else "positive",
        "reject_unmatched_predicates": True,
        "reject_unmatched_content": True,
        "match_scope": match_scope,
        "punctuation_policy": "sentence-and-clause-aware",
        "morphology_policy": "selected-constraints",
        "nodes": nodes,
    }
    validate_grammar_frame(frame)
    return frame


@dataclass(frozen=True, slots=True)
class GrammarMatch:
    rule_id: str
    start: int
    end: int
    slots: dict[str, str]
    scope_positions: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class _Token:
    index: int
    text: str
    lemma: str
    upos: str
    feats: str
    deprel: str
    head: int
    sentence: int = 1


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
                sentence=int(getattr(token, "sentence", 1)),
            )
        )
    return result


def _normalize_runtime_tokens(
    tokens: Sequence[_Token],
    *,
    protected_positions: frozenset[int] = frozenset(),
) -> list[_Token]:
    """Mirror v5 punctuation removal, child reattachment and forest joining."""

    by_index = {token.index: token for token in tokens}
    retained = {
        token.index
        for token in tokens
        if token.index in protected_positions
        or (token.upos != "PUNCT" and token.deprel != "punct")
    }

    def retained_head(token: _Token) -> int | None:
        if token.deprel == "root" or token.head == token.index:
            return None
        head = token.head
        visited = {token.index}
        while head not in retained:
            if head in visited or head not in by_index:
                return None
            visited.add(head)
            parent = by_index[head]
            if parent.deprel == "root" or parent.head == parent.index:
                return None
            head = parent.head
        return head

    normalized = [token for token in tokens if token.index in retained]
    roots = [token for token in normalized if retained_head(token) is None]
    if not roots:
        return normalized
    primary = min(roots, key=lambda token: token.index)
    result: list[_Token] = []
    for token in normalized:
        parent = retained_head(token)
        relation = token.deprel
        if parent is None and token.index != primary.index:
            parent = primary.index
            relation = "parataxis"
        elif parent is None:
            parent = token.index
            relation = "root"
        elif relation == "root":
            relation = "dep"
        result.append(replace(token, head=parent, deprel=relation))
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
    constraints = node.get("morph_constraints")
    if isinstance(constraints, Mapping):
        morphology = _morphology(token.feats)
        if any(
            morphology.get(str(name)) != str(value)
            for name, value in constraints.items()
        ):
            return False
    return True


def _v5_token_is_neutral_extra(token: _Token, language: str) -> bool:
    """Return true only for reviewed non-semantic clause additions."""

    if token.upos == "PUNCT" or token.deprel == "punct":
        return True
    if token.lemma.casefold() in _V5_POLITE_LEMMAS.get(language, frozenset()):
        return True
    return token.deprel in _V5_FUNCTION_RELATIONS and token.upos not in {
        "ADJ",
        "NOUN",
        "NUM",
        "PROPN",
        "VERB",
    }


def _relations_hold(
    nodes: Sequence[Mapping[str, Any]],
    mapping: Mapping[str, int],
    by_id: Mapping[str, Mapping[str, Any]],
    by_index: Mapping[int, _Token],
    *,
    complete: bool = False,
    embedded: bool = False,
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
            if embedded:
                continue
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


def _clause_root(token: _Token, by_index: Mapping[int, _Token]) -> int:
    """Nearest UD predicate, before runtime forest joining; no text classifier."""
    seen: set[int] = set()
    while token.index not in seen:
        seen.add(token.index)
        if token.head == token.index or (token.upos in {"VERB", "AUX"}
                and token.deprel in _V5_PREDICATE_RELATIONS):
            return token.index
        parent = by_index.get(token.head)
        if parent is None or parent.sentence != token.sentence:
            return token.index
        token = parent
    return token.index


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

    def __init__(
        self,
        frames: Mapping[str, Mapping[str, Any]] | None = None,
        *,
        expected_schema: str | None = None,
    ) -> None:
        self._expected_schema = expected_schema
        self._frames: dict[str, dict[str, Any]] = {}
        self._anchor_index: dict[tuple[str, str], set[str]] = {}
        # Frames with zero required, non-slot anchors are already treated as
        # "invalid_frame" by _match_frame and never produce a match. They
        # cannot be keyed into the index at all (no anchor to key them
        # under), so they are tracked here and always evaluated -- keeping
        # both the outcome (no match) and the diagnostics (an explicit
        # invalid_frame entry, not silence) identical to before this index
        # existed.
        self._unanchored_rule_ids: set[str] = set()
        # Precomputed per-frame data (node copies, the filtered+sorted
        # required list, the id lookup, and whether the frame is
        # structurally valid) -- built once here instead of being rebuilt
        # by _match_frame on every request this frame is evaluated for.
        # The frame itself never changes after being added, so redoing
        # this work per request was pure overhead, not a correctness
        # requirement.
        self._compiled_nodes: dict[
            str, tuple[list[dict[str, Any]], dict[str, dict[str, Any]], bool] | None
        ] = {}
        for rule_id, frame in (frames or {}).items():
            self.add(str(rule_id), frame)

    def add(self, rule_id: str, frame: Mapping[str, Any]) -> None:
        if self._expected_schema is not None:
            validate_grammar_frame(frame, expected_schema=self._expected_schema)
        self._frames[rule_id] = dict(frame)
        self._compiled_nodes[rule_id] = self._compile_frame_nodes(frame)
        keys = self._anchor_keys(frame)
        if not keys:
            self._unanchored_rule_ids.add(rule_id)
            return
        for key in keys:
            self._anchor_index.setdefault(key, set()).add(rule_id)

    @staticmethod
    def _compile_frame_nodes(
        frame: Mapping[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], bool] | None:
        """Precompute the static part of _match_frame's setup.

        Returns None for a structurally invalid frame -- the same three
        conditions _match_frame checked before this cache existed (missing
        node list, no required nodes, no non-slot required node) -- so
        __call__ can report "invalid_frame" without re-deriving anything.
        Node dicts are copied here, once, rather than on every request.
        """
        raw_nodes = frame.get("nodes")
        if not isinstance(raw_nodes, list):
            return None
        nodes = [dict(node) for node in raw_nodes if isinstance(node, Mapping)]
        required = [node for node in nodes if bool(node.get("required"))]
        by_id = {str(node["id"]): node for node in nodes if node.get("id")}
        if not required:
            return None
        if not any(node.get("kind") != "slot" for node in required):
            return None
        required.sort(
            key=lambda node: (
                0 if _dep_base(node.get("deprel")) == "root" else 1,
                1 if node.get("kind") == "slot" else 0,
                str(node.get("id")),
            )
        )
        evidence_scope = str(frame.get("match_scope") or "") == "evidence"
        return required, by_id, evidence_scope

    @staticmethod
    def _anchor_keys(frame: Mapping[str, Any]) -> set[tuple[str, str]]:
        """Index keys for a frame's required, non-slot anchor nodes.

        These are the same lemma/lower fields _token_matches checks first
        (see above). A frame cannot match unless every one of its required
        anchors is present in the request, so the candidate set built from
        these keys is a safe over-approximation: __call__ still runs the
        exact _match_frame check on every candidate, unchanged from before.
        It can include a frame that still fails on a second anchor or a
        morphology constraint, but it never excludes one that would have
        matched -- those two rejection paths are untouched by this index.
        """
        keys: set[tuple[str, str]] = set()
        raw_nodes = frame.get("nodes")
        if not isinstance(raw_nodes, list):
            return keys
        for node in raw_nodes:
            if not isinstance(node, Mapping):
                continue
            if not node.get("required") or node.get("kind") == "slot":
                continue
            lemma = _casefold(node.get("lemma"))
            if lemma:
                keys.add(("lemma", lemma))
                continue
            lower = _casefold(node.get("lower"))
            if lower:
                keys.add(("text", lower))
        return keys

    def __call__(
        self,
        doc: Iterable[object],
        *,
        fixed_slots: Mapping[str, Mapping[int, str]] | None = None,
        require_fixed_asset_slots: bool = False,
        diagnostics: dict[str, Any] | None = None,
    ) -> list[GrammarMatch]:
        tokens = _tokens_from_doc(doc)
        original = {token.index: token for token in tokens}
        clauses = {token.index: (token.sentence, _clause_root(token, original)) for token in tokens}
        if self._expected_schema == GRAMMAR_FRAME_SCHEMA_V5:
            protected_positions = frozenset(
                position
                for positions in (fixed_slots or {}).values()
                for position in positions
            )
            tokens = _normalize_runtime_tokens(
                tokens,
                protected_positions=protected_positions,
            )
        by_index = {token.index: token for token in tokens}

        request_keys: set[tuple[str, str]] = set()
        for token in tokens:
            request_keys.add(("lemma", token.lemma.casefold()))
            request_keys.add(("text", token.text.casefold()))
        candidate_ids: set[str] = set(self._unanchored_rule_ids)
        for key in request_keys:
            candidate_ids.update(self._anchor_index.get(key, ()))

        matches: list[GrammarMatch] = []
        for rule_id in candidate_ids:
            frame = self._frames[rule_id]
            frame_matches, reason = self._match_frame(
                rule_id,
                frame,
                tokens,
                by_index,
                fixed_slots=fixed_slots or {},
                require_fixed_asset_slots=require_fixed_asset_slots,
                clauses=clauses,
            )
            matches.extend(frame_matches)
            if diagnostics is not None:
                reason_counts = diagnostics.setdefault("reason_counts", {})
                reason_counts[reason] = int(reason_counts.get(reason, 0)) + 1
                rule_reasons = diagnostics.setdefault("rule_reasons", {})
                rule_reasons[rule_id] = reason
        if diagnostics is not None:
            # Frames the index ruled out before the exact check ran -- kept
            # visible so catalog size stays inspectable during debugging,
            # rather than silently vanishing from diagnostics.
            diagnostics["pruned_by_index"] = len(self._frames) - len(candidate_ids)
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
        clauses: Mapping[int, tuple[int, int]],
    ) -> tuple[list[GrammarMatch], str]:
        compiled = self._compiled_nodes.get(rule_id)
        if compiled is None:
            return [], "invalid_frame"
        required, by_id, evidence_scope = compiled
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
                            embedded=evidence_scope,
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
                            embedded=evidence_scope,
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
                    embedded=evidence_scope,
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
                if _relations_hold(
                    required[: position + 1], mapping, by_id, by_index, embedded=evidence_scope
                ):
                    visit(position + 1, mapping, used)
                used.remove(token_index)
                mapping.pop(node_id, None)

        visit(0, {}, set())
        if not found:
            return [], "dependency_mismatch"
        results: list[GrammarMatch] = []
        language = str(frame.get("language") or "")
        negative_lemmas = _NEGATION_LEMMAS.get(language, frozenset())
        is_v5 = str(frame.get("schema") or "") == GRAMMAR_FRAME_SCHEMA_V5
        rejected_for_negation = False
        rejected_for_extra_predicate = False
        rejected_for_extra_content = False
        rejected_for_component = False
        for mapping in found:
            clause_ids = {clauses[position] for position in mapping.values()}
            if evidence_scope and len(clause_ids) != 1:
                rejected_for_component = True
                continue
            ordered_slots = frame.get("slot_order", ())
            positions = [mapping[str(node["id"])] for name in ordered_slots
                         for node in required if node.get("slot") == name]
            if positions != sorted(positions):
                continue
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
            if evidence_scope:
                component = [token for token in tokens if clauses[token.index] in clause_ids]
            has_negation = any(
                token.deprel == "neg"
                or _has_negative_polarity(token.feats)
                or token.lemma.casefold() in negative_lemmas
                for token in component
            )
            if is_v5:
                expected_polarity = str(
                    frame.get("expected_polarity") or "positive"
                )
                polarity_mismatch = (
                    expected_polarity == "positive" and has_negation
                ) or (expected_polarity == "negative" and not has_negation)
                if expected_polarity not in {"positive", "negative", "neutral"}:
                    polarity_mismatch = True
                if polarity_mismatch:
                    rejected_for_negation = True
                    continue
            elif (
                not evidence_scope
                and has_negation
                and not bool(frame.get("allows_negation"))
            ):
                rejected_for_negation = True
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
            if is_v5 and not evidence_scope:
                scope = str(frame.get("match_scope") or "full_clause")
                scoped_tokens = tokens if scope == "full_utterance" else component
                covered = set(span_positions)
                unmatched = [
                    token
                    for token in scoped_tokens
                    if token.index not in covered
                    and not _v5_token_is_neutral_extra(token, language)
                ]
                if bool(frame.get("reject_unmatched_predicates", True)) and any(
                    token.upos in {"VERB", "AUX"}
                    and token.deprel in _V5_PREDICATE_RELATIONS
                    for token in unmatched
                ):
                    rejected_for_extra_predicate = True
                    continue
                if bool(frame.get("reject_unmatched_content", True)) and any(
                    token.upos in _V5_CONTENT_UPOS
                    or (
                        token.upos == "PRON"
                        and token.deprel not in _V5_FUNCTION_RELATIONS
                    )
                    for token in unmatched
                ):
                    rejected_for_extra_content = True
                    continue
            elif bool(frame.get("reject_unmatched_predicates", True)):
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
            if not span_positions:
                continue
            results.append(
                GrammarMatch(
                    rule_id=rule_id,
                    start=min(span_positions),
                    end=max(span_positions) + 1,
                    slots=slots,
                    scope_positions=tuple(token.index for token in component),
                )
            )
        if results:
            return results, "matched"
        if rejected_for_extra_predicate:
            return [], "extra_predicate"
        if rejected_for_extra_content:
            return [], "unmatched_content"
        if rejected_for_negation:
            return [], "negation_mismatch"
        if rejected_for_component:
            return [], "dependency_mismatch"
        return [], "slot_extraction_failed"
