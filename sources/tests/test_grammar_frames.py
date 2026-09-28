from __future__ import annotations

from dataclasses import dataclass

import pytest
from nerdush.routing.grammar_frames import (
    GRAMMAR_FRAME_SCHEMA_V5,
    UD_STANDARD,
    GrammarFrameMatcher,
    GrammarFrameValidationError,
    build_grammar_frame_v5,
    grammar_frame_violations,
    validate_grammar_frame,
)
from nerdush.routing.linguistic_backend import AnalyzedToken


@dataclass
class _RuntimeToken:
    i: int
    text: str
    lemma_: str
    pos_: str
    dep_: str
    morph: str = ""
    head: _RuntimeToken | None = None


# Set up the test scenario for document.
def _document(rows: list[tuple[str, str, str, str, int]]) -> list[_RuntimeToken]:
    tokens = [
        _RuntimeToken(index, text, lemma, upos, deprel)
        for index, (text, lemma, upos, deprel, _head) in enumerate(rows)
    ]
    for token, row in zip(tokens, rows):
        token.head = tokens[row[4]]
    return tokens


# Set up the test scenario for host frame.
def _host_frame() -> dict:
    return build_grammar_frame_v5(
        "ru",
        (
            AnalyzedToken(
                "Покажи",
                "показать",
                "VERB",
                feats="Aspect=Perf|Mood=Imp|Number=Sing|VerbForm=Fin",
                head=0,
                deprel="root",
            ),
            AnalyzedToken("состояние", "состояние", "NOUN", head=1, deprel="obj"),
            AnalyzedToken("NERDUSHSLOT0TOKEN", "nerdushslot0token", "PROPN", head=2, deprel="nmod"),
        ),
        marker_to_slot={"NERDUSHSLOT0TOKEN": "host"},
        slot_definitions={
            "host": {"type": "asset_ref", "required": True, "max_tokens": 1}
        },
    )


# Set up the test scenario for v5 host frame.
def _v5_host_frame(*, match_scope: str = "full_clause") -> dict:
    return build_grammar_frame_v5(
        "en",
        (
            AnalyzedToken("Show", "show", "VERB", head=0, deprel="root"),
            AnalyzedToken("me", "I", "PRON", head=1, deprel="iobj"),
            AnalyzedToken("srv001", "srv001", "PROPN", head=1, deprel="obj"),
        ),
        marker_to_slot={"srv001": "host"},
        slot_definitions={
            "host": {"type": "asset_ref", "required": True, "max_tokens": 1}
        },
        match_scope=match_scope,
    )


# Regression case: compiled frame declares ud as the normative standard.
def test_compiled_frame_declares_ud_as_the_normative_standard() -> None:
    frame = _host_frame()

    assert frame["schema"] == GRAMMAR_FRAME_SCHEMA_V5
    assert frame["standard"] == UD_STANDARD
    assert frame["lexical_anchor_count"] == 2
    assert frame["semantic_anchor_count"] == 2
    assert frame["nodes"][0]["morphology"]["Mood"] == "Imp"
    assert frame["morphology_policy"] == "selected-constraints"


# Regression case: grammar frame ignores inserted indirect object pronoun.
def test_grammar_frame_ignores_inserted_indirect_object_pronoun() -> None:
    doc = _document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("мне", "я", "PRON", "iobj", 0),
            ("состояние", "состояние", "NOUN", "obj", 0),
            ("intkvm1", "intkvm1", "PROPN", "nmod", 2),
        ]
    )

    matches = GrammarFrameMatcher({"host_status:ru:1": _host_frame()})(doc)

    assert len(matches) == 1
    assert matches[0].slots == {"host": "intkvm1"}


# Regression case: verified asset slot tolerates placeholder relation drift.
def test_verified_asset_slot_tolerates_placeholder_relation_drift() -> None:
    frame = _host_frame()
    slot = next(node for node in frame["nodes"] if node["kind"] == "slot")
    slot["deprel"] = "nsubj"
    slot["head"] = "n0"
    doc = _document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("мне", "я", "PRON", "iobj", 0),
            ("состояние", "состояние", "NOUN", "obj", 0),
            ("intkvm1", "intkvm1", "PROPN", "appos", 0),
        ]
    )

    matches = GrammarFrameMatcher({"host_status:ru:1": frame})(doc)

    assert any(match.slots == {"host": "intkvm1"} for match in matches)


# Regression case: exact literal tolerates statistical pos drift.
def test_exact_literal_tolerates_statistical_pos_drift() -> None:
    doc = _document(
        [
            ("Покажи", "показать", "ADJ", "ROOT", 0),
            ("состояние", "состояние", "NOUN", "obj", 0),
            ("intkvm1", "intkvm1", "ADJ", "nsubj", 0),
        ]
    )

    matches = GrammarFrameMatcher({"host_status:ru:1": _host_frame()})(doc)

    assert len(matches) == 1
    assert matches[0].slots == {"host": "intkvm1"}


# Regression case: authored function words remain required intent anchors.
def test_authored_function_words_remain_required_intent_anchors() -> None:
    frame = build_grammar_frame_v5(
        "ru",
        (
            AnalyzedToken("Что", "что", "PRON", head=3, deprel="nsubj"),
            AnalyzedToken("по", "по", "ADP", head=3, deprel="case"),
            AnalyzedToken(
                "NERDUSHSLOT0TOKEN",
                "nerdushslot0token",
                "PROPN",
                head=0,
                deprel="root",
            ),
        ),
        marker_to_slot={"NERDUSHSLOT0TOKEN": "host"},
        slot_definitions={
            "host": {"type": "asset_ref", "required": True, "max_tokens": 1}
        },
    )
    literal_nodes = [node for node in frame["nodes"] if node["kind"] == "token"]

    assert frame["lexical_anchor_count"] == 2
    assert frame["semantic_anchor_count"] == 0
    assert all(node["required"] for node in literal_nodes)

    intended = _document(
        [
            ("Что", "что", "PRON", "nsubj", 2),
            ("по", "по", "ADP", "case", 2),
            ("intkvm1", "intkvm1", "PROPN", "ROOT", 2),
        ]
    )
    conversation = _document(
        [
            ("Кто", "кто", "PRON", "ROOT", 0),
            ("ты", "ты", "PRON", "nsubj", 0),
        ]
    )

    assert GrammarFrameMatcher({"host_status:ru:what": frame})(intended)[0].slots == {
        "host": "intkvm1"
    }
    assert GrammarFrameMatcher({"host_status:ru:what": frame})(conversation) == []


# Regression case: grammar frame uses dependencies instead of word order.
def test_grammar_frame_uses_dependencies_instead_of_word_order() -> None:
    frame = build_grammar_frame_v5(
        "en",
        (
            AnalyzedToken("Show", "show", "VERB", head=0, deprel="root"),
            AnalyzedToken("critical", "critical", "ADJ", head=3, deprel="amod"),
            AnalyzedToken("services", "service", "NOUN", head=1, deprel="obj"),
            AnalyzedToken("NERDUSHSLOT0TOKEN", "nerdushslot0token", "PROPN", head=3, deprel="nmod"),
        ),
        marker_to_slot={"NERDUSHSLOT0TOKEN": "host"},
        slot_definitions={
            "host": {"type": "asset_ref", "required": True, "max_tokens": 1}
        },
    )
    doc = _document(
        [
            ("Critical", "critical", "ADJ", "amod", 1),
            ("services", "service", "NOUN", "obj", 3),
            ("on", "on", "ADP", "case", 4),
            ("show", "show", "VERB", "ROOT", 3),
            ("node3", "node3", "PROPN", "nmod", 1),
        ]
    )

    matches = GrammarFrameMatcher({"services": frame})(doc)

    assert len(matches) == 1
    assert matches[0].slots == {"host": "node3"}


# Regression case: unmatched coordinated predicate is not silently executed.
def test_unmatched_coordinated_predicate_is_not_silently_executed() -> None:
    doc = _document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("состояние", "состояние", "NOUN", "obj", 0),
            ("intkvm1", "intkvm1", "PROPN", "nmod", 1),
            (",", ",", "PUNCT", "punct", 4),
            ("перезагрузи", "перезагрузить", "VERB", "conj", 0),
            ("его", "он", "PRON", "obj", 4),
        ]
    )

    assert GrammarFrameMatcher({"host_status:ru:1": _host_frame()})(doc) == []


# Regression case: unexpected negation blocks a positive action frame.
def test_unexpected_negation_blocks_a_positive_action_frame() -> None:
    doc = _document(
        [
            ("Не", "не", "PART", "advmod", 1),
            ("показывай", "показать", "VERB", "ROOT", 1),
            ("состояние", "состояние", "NOUN", "obj", 1),
            ("intkvm1", "intkvm1", "PROPN", "nmod", 2),
        ]
    )

    assert GrammarFrameMatcher({"host_status:ru:1": _host_frame()})(doc) == []


# Regression case: terminal punctuation does not change the command.
def test_terminal_punctuation_does_not_change_the_command() -> None:
    doc = _document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("состояние", "состояние", "NOUN", "obj", 0),
            ("intkvm1", "intkvm1", "PROPN", "nmod", 1),
            (".", ".", "PUNCT", "punct", 0),
        ]
    )

    matches = GrammarFrameMatcher({"host_status:ru:1": _host_frame()})(doc)

    assert len(matches) == 1


# Regression case: v5 asset slot accepts only fixed pre resolved positions.
def test_v5_asset_slot_accepts_only_fixed_pre_resolved_positions() -> None:
    doc = _document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("состояние", "состояние", "NOUN", "obj", 0),
            ("srv001", "srv001", "PROPN", "nmod", 1),
        ]
    )
    matcher = GrammarFrameMatcher({"host_status:ru:1": _host_frame()})

    matches = matcher(
        doc,
        fixed_slots={"host": {2: "pf01.evogrid.internal"}},
        require_fixed_asset_slots=True,
    )

    assert len(matches) == 1
    assert matches[0].slots == {"host": "pf01.evogrid.internal"}


# Regression case: v3 asset frame cannot enumerate arbitrary nouns.
def test_v3_asset_frame_cannot_enumerate_arbitrary_nouns() -> None:
    doc = _document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("состояние", "состояние", "NOUN", "obj", 0),
            ("дел", "дело", "NOUN", "nmod", 1),
        ]
    )

    matches = GrammarFrameMatcher({"host_status:ru:1": _host_frame()})(
        doc,
        require_fixed_asset_slots=True,
    )

    assert matches == []


# Regression case: literal edge to protected asset tolerates parser relation drift.
def test_literal_edge_to_protected_asset_tolerates_parser_relation_drift() -> None:
    frame = {
        "language": "ru",
        "allows_negation": False,
        "reject_unmatched_predicates": True,
        "nodes": [
            {
                "id": "n0",
                "head": "n2",
                "deprel": "nsubj",
                "kind": "token",
                "lemma": "что",
                "lower": "что",
                "upos": "PRON",
                "required": True,
            },
            {
                "id": "n1",
                "head": "n2",
                "deprel": "case",
                "kind": "token",
                "lemma": "с",
                "lower": "с",
                "upos": "ADP",
                "required": True,
            },
            {
                "id": "n2",
                "head": None,
                "deprel": "root",
                "kind": "slot",
                "slot": "host",
                "slot_type": "asset_ref",
                "attachment_policy": "component",
                "required": True,
                "max_tokens": 1,
            },
        ],
    }
    matcher = GrammarFrameMatcher({"host_status:ru:short": frame})
    doc = _document(
        [
            ("Что", "что", "PRON", "mark", 2),
            ("с", "с", "ADP", "case", 2),
            ("srv001", "srv001", "PROPN", "ROOT", 2),
            ("?", "?", "PUNCT", "punct", 2),
        ]
    )

    matches = matcher(
        doc,
        fixed_slots={"host": {2: "intkvm1"}},
        require_fixed_asset_slots=True,
    )

    assert [(match.rule_id, match.slots) for match in matches] == [
        ("host_status:ru:short", {"host": "intkvm1"})
    ]


# Regression case: compiler never drops protected slot with punct relation.
def test_compiler_never_drops_protected_slot_with_punct_relation() -> None:
    tokens = [
        AnalyzedToken("что", "что", "PRON", head=3, deprel="nsubj"),
        AnalyzedToken(
            "не", "не", "PART", feats="Polarity=Neg", head=3, deprel="advmod"
        ),
        AnalyzedToken("так", "так", "ADV", head=0, deprel="ROOT"),
        AnalyzedToken("с", "с", "ADP", head=3, deprel="case"),
        AnalyzedToken("srv001", "srv001", "PROPN", head=3, deprel="punct"),
    ]

    frame = build_grammar_frame_v5(
        "ru",
        tokens,
        marker_to_slot={"srv001": "host"},
        slot_definitions={
            "host": {"type": "asset_ref", "required": True, "max_tokens": 1}
        },
    )

    slots = [node for node in frame["nodes"] if node.get("kind") == "slot"]
    assert slots == [
            {
                "id": "n4",
                "source_token_index": 4,
            "head": "n2",
            "deprel": "punct",
            "morphology": {},
            "kind": "slot",
            "slot": "host",
            "slot_type": "asset_ref",
            "attachment_policy": "component",
            "required": True,
            "max_tokens": 1,
        }
    ]


# Regression case: negation lexicons cover all supported languages.
def test_negation_lexicons_cover_all_supported_languages() -> None:
    negative_words = {
        "en": "not",
        "ru": "не",
        "es": "no",
        "pt": "não",
        "he": "לא",
    }
    for language, negative in negative_words.items():
        frame = _host_frame() | {"language": language}
        doc = _document(
            [
                (negative, negative, "PART", "advmod", 1),
                ("show", "показать", "VERB", "ROOT", 1),
                ("status", "состояние", "NOUN", "obj", 1),
                ("node1", "node1", "PROPN", "nmod", 2),
            ]
        )

        assert GrammarFrameMatcher({f"host_status:{language}:1": frame})(doc) == []


# Regression case: v5 frame uses a versioned strict contract.
def test_v5_frame_uses_a_versioned_strict_contract() -> None:
    frame = _v5_host_frame()

    assert frame["schema"] == GRAMMAR_FRAME_SCHEMA_V5
    assert frame["standard"] == UD_STANDARD
    assert frame["match_scope"] == "full_clause"
    assert frame["expected_polarity"] == "positive"
    assert frame["reject_unmatched_content"] is True
    assert grammar_frame_violations(frame) == ()


# Regression case: v5 validator rejects multiple roots and dangling heads.
def test_v5_validator_rejects_multiple_roots_and_dangling_heads() -> None:
    frame = _v5_host_frame()
    frame["nodes"][1]["head"] = None
    frame["nodes"][1]["deprel"] = "root"
    frame["nodes"][2]["head"] = "missing"

    violations = grammar_frame_violations(frame)

    assert "root_count" in violations
    assert "dangling_head" in violations
    with pytest.raises(GrammarFrameValidationError):
        validate_grammar_frame(frame)


# Regression case: v5 normalizes quoted relations and rejects unknown relations.
def test_v5_normalizes_quoted_relations_and_rejects_unknown_relations() -> None:
    frame = build_grammar_frame_v5(
        "en",
        (
            AnalyzedToken("Show", "show", "VERB", head=0, deprel='"root"'),
            AnalyzedToken("status", "status", "NOUN", head=1, deprel="'obj'"),
        ),
        marker_to_slot={},
        slot_definitions={},
    )

    assert [node["deprel"] for node in frame["nodes"]] == ["root", "obj"]
    frame["nodes"][1]["deprel"] = "made-up-relation"
    assert "unknown_dependency_relation" in grammar_frame_violations(frame)


# Regression case: v4 compiler reattaches children of removed punctuation.
def test_v4_compiler_reattaches_children_of_removed_punctuation() -> None:
    frame = build_grammar_frame_v5(
        "ru",
        (
            AnalyzedToken("Покажи", "показать", "VERB", head=0, deprel="root"),
            AnalyzedToken(",", ",", "PUNCT", head=1, deprel="punct"),
            AnalyzedToken("статус", "статус", "NOUN", head=2, deprel="obj"),
        ),
        marker_to_slot={},
        slot_definitions={},
    )

    assert [node["id"] for node in frame["nodes"]] == ["n0", "n1"]
    assert frame["nodes"][1]["head"] == "n0"
    assert grammar_frame_violations(frame) == ()


# Regression case: v4 normalizes parser forests without weakening literal edges.
def test_v4_normalizes_parser_forests_without_weakening_literal_edges() -> None:
    frame = build_grammar_frame_v5(
        "pt",
        (
            AnalyzedToken("Mostre", "Mostre", "PROPN", head=0, deprel="root"),
            AnalyzedToken("o", "o", "DET", head=3, deprel="det"),
            AnalyzedToken("status", "status", "NOUN", head=0, deprel="root"),
        ),
        marker_to_slot={},
        slot_definitions={},
    )
    matcher = GrammarFrameMatcher(
        {"monitoring_summary:pt:show": frame},
        expected_schema=GRAMMAR_FRAME_SCHEMA_V5,
    )
    runtime = _document(
        [
            ("Mostre", "Mostre", "PROPN", "ROOT", 0),
            ("o", "o", "DET", "det", 2),
            ("status", "status", "NOUN", "ROOT", 2),
        ]
    )

    roots = [node for node in frame["nodes"] if node["head"] is None]

    assert len(roots) == 1
    assert frame["nodes"][2]["deprel"] == "parataxis"
    assert len(matcher(runtime)) == 1


# Regression case: v4 rejects unmatched content in the selected clause.
def test_v4_rejects_unmatched_content_in_the_selected_clause() -> None:
    doc = _document(
        [
            ("Show", "show", "VERB", "ROOT", 0),
            ("me", "I", "PRON", "iobj", 0),
            ("everything", "everything", "PRON", "obj", 0),
            ("about", "about", "ADP", "prep", 2),
            ("srv001", "srv001", "PROPN", "pobj", 3),
        ]
    )
    matcher = GrammarFrameMatcher(
        {"host_status:en:short": _v5_host_frame()},
        expected_schema=GRAMMAR_FRAME_SCHEMA_V5,
    )
    diagnostics: dict = {}

    matches = matcher(
        doc,
        fixed_slots={"host": {4: "pf01"}},
        require_fixed_asset_slots=True,
        diagnostics=diagnostics,
    )

    assert matches == []
    assert diagnostics["rule_reasons"]["host_status:en:short"] in {
        "dependency_mismatch",
        "unmatched_content",
    }


# Regression case: v4 allows only reviewed neutral politeness as extra content.
def test_v4_allows_only_reviewed_neutral_politeness_as_extra_content() -> None:
    doc = _document(
        [
            ("Please", "please", "INTJ", "discourse", 1),
            ("show", "show", "VERB", "ROOT", 1),
            ("me", "I", "PRON", "iobj", 1),
            ("srv001", "srv001", "PROPN", "obj", 1),
        ]
    )
    matcher = GrammarFrameMatcher(
        {"host_status:en:short": _v5_host_frame()},
        expected_schema=GRAMMAR_FRAME_SCHEMA_V5,
    )

    matches = matcher(
        doc,
        fixed_slots={"host": {3: "pf01"}},
        require_fixed_asset_slots=True,
    )

    assert [(match.rule_id, match.slots) for match in matches] == [
        ("host_status:en:short", {"host": "pf01"})
    ]


# Regression case: v4 full utterance short rule does not match inside a sentence.
def test_v4_full_utterance_short_rule_does_not_match_inside_a_sentence() -> None:
    frame = build_grammar_frame_v5(
        "en",
        (AnalyzedToken("Status", "status", "NOUN", head=0, deprel="root"),),
        marker_to_slot={},
        slot_definitions={},
        match_scope="full_utterance",
    )
    matcher = GrammarFrameMatcher(
        {"monitoring_summary:en:short": frame},
        expected_schema=GRAMMAR_FRAME_SCHEMA_V5,
    )

    assert len(
        matcher(_document([("Status", "status", "NOUN", "ROOT", 0)]))
    ) == 1
    assert matcher(
        _document(
            [
                ("Status", "status", "NOUN", "ROOT", 0),
                ("project", "project", "NOUN", "nmod", 0),
            ]
        )
    ) == []


# Regression case: v5 enforces the polarity declared by the source phrase.
def test_v5_enforces_the_polarity_declared_by_the_source_phrase() -> None:
    positive = _v5_host_frame()
    negative = build_grammar_frame_v5(
        "en",
        (
            AnalyzedToken("Do", "do", "AUX", head=3, deprel="aux"),
            AnalyzedToken("not", "not", "PART", head=3, deprel="advmod"),
            AnalyzedToken("show", "show", "VERB", head=0, deprel="root"),
            AnalyzedToken("srv001", "srv001", "PROPN", head=3, deprel="obj"),
        ),
        marker_to_slot={"srv001": "host"},
        slot_definitions={
            "host": {"type": "asset_ref", "required": True, "max_tokens": 1}
        },
    )
    positive_doc = _document(
        [
            ("Show", "show", "VERB", "ROOT", 0),
            ("me", "I", "PRON", "iobj", 0),
            ("srv001", "srv001", "PROPN", "obj", 0),
        ]
    )
    negative_doc = _document(
        [
            ("Do", "do", "AUX", "aux", 2),
            ("not", "not", "PART", "advmod", 2),
            ("show", "show", "VERB", "ROOT", 2),
            ("srv001", "srv001", "PROPN", "obj", 2),
        ]
    )

    assert GrammarFrameMatcher({"positive": positive})(
        negative_doc,
        fixed_slots={"host": {3: "pf01"}},
        require_fixed_asset_slots=True,
    ) == []
    assert GrammarFrameMatcher({"negative": negative})(
        positive_doc,
        fixed_slots={"host": {2: "pf01"}},
        require_fixed_asset_slots=True,
    ) == []
