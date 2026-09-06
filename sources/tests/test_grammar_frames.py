from __future__ import annotations

from dataclasses import dataclass

from nerdush.routing.grammar_frames import (
    GRAMMAR_FRAME_SCHEMA,
    UD_STANDARD,
    GrammarFrameMatcher,
    build_grammar_frame,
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
    head: "_RuntimeToken | None" = None


def _document(rows: list[tuple[str, str, str, str, int]]) -> list[_RuntimeToken]:
    tokens = [
        _RuntimeToken(index, text, lemma, upos, deprel)
        for index, (text, lemma, upos, deprel, _head) in enumerate(rows)
    ]
    for token, row in zip(tokens, rows):
        token.head = tokens[row[4]]
    return tokens


def _host_frame() -> dict:
    return build_grammar_frame(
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


def test_compiled_frame_declares_ud_as_the_normative_standard() -> None:
    frame = _host_frame()

    assert frame["schema"] == GRAMMAR_FRAME_SCHEMA
    assert frame["standard"] == UD_STANDARD
    assert frame["lexical_anchor_count"] == 2
    assert frame["semantic_anchor_count"] == 2
    assert frame["nodes"][0]["morphology"]["Mood"] == "Imp"
    assert frame["morphology_audit_only"] is True
    assert "morphology_policy" not in frame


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


def test_authored_function_words_remain_required_intent_anchors() -> None:
    frame = build_grammar_frame(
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


def test_grammar_frame_uses_dependencies_instead_of_word_order() -> None:
    frame = build_grammar_frame(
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


def test_v3_asset_slot_accepts_only_fixed_pre_resolved_positions() -> None:
    doc = _document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("состояние", "состояние", "NOUN", "obj", 0),
            ("srv001", "srv001", "PROPN", "nmod", 1),
            ("дел", "дело", "NOUN", "nmod", 1),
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

    frame = build_grammar_frame(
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
