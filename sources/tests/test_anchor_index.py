from __future__ import annotations

from nerdush.routing.grammar_frames import GrammarFrameMatcher
from tests.test_grammar_frames import _document, _host_frame


def _noise_frame(anchor_lemma: str) -> dict:
    """A minimal, schema-shaped frame requiring one lemma nowhere present
    in the real test documents, standing in for 'catalog noise' -- other
    actions that must never be evaluated for an unrelated request."""
    return {
        "schema": "does-not-matter-for-this-test",
        "nodes": [
            {
                "id": "n0",
                "head": None,
                "deprel": "root",
                "kind": "token",
                "lemma": anchor_lemma,
                "lower": anchor_lemma,
                "upos": "VERB",
                "required": True,
                "semantic": True,
            },
        ],
    }


# Regression case: index prunes unrelated catalog noise.
def test_index_prunes_unrelated_catalog_noise() -> None:
    doc = _document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("состояние", "состояние", "NOUN", "obj", 0),
            ("intkvm1", "intkvm1", "PROPN", "nmod", 1),
        ]
    )
    frames = {"host_status:ru:1": _host_frame()}
    for i in range(300):
        frames[f"noise:{i}"] = _noise_frame(f"nonexistent_lemma_{i}")
    matcher = GrammarFrameMatcher(frames)

    evaluated: list[str] = []
    original = matcher._match_frame

    # Set up the test scenario for counting.
    def counting(rule_id, frame, *args, **kwargs):
        evaluated.append(rule_id)
        return original(rule_id, frame, *args, **kwargs)

    matcher._match_frame = counting
    matches = matcher(doc)

    assert len(matches) == 1
    assert evaluated == ["host_status:ru:1"], (
        f"expected only the real frame to be evaluated, got {evaluated}"
    )


# Regression case: index does not reject multi anchor frame on partial overlap.
def test_index_does_not_reject_multi_anchor_frame_on_partial_overlap() -> None:
    two_anchor_frame = {
        "schema": "does-not-matter-for-this-test",
        "nodes": [
            {
                "id": "n0",
                "head": None,
                "deprel": "root",
                "kind": "token",
                "lemma": "packet",
                "lower": "packet",
                "upos": "NOUN",
                "required": True,
                "semantic": True,
            },
            {
                "id": "n1",
                "head": "n0",
                "deprel": "compound",
                "kind": "token",
                "lemma": "loss",
                "lower": "loss",
                "upos": "NOUN",
                "required": True,
                "semantic": True,
            },
        ],
    }
    matcher = GrammarFrameMatcher({"packet_loss": two_anchor_frame})

    # Only "packet" is present -- a real match needs both anchors. The
    # index must still offer this frame as a candidate (over-approximation)
    # so _match_frame's exact check is the one that rejects it.
    doc_partial = _document([("packet", "packet", "NOUN", "ROOT", 0)])
    diagnostics: dict = {}
    matches = matcher(doc_partial, diagnostics=diagnostics)
    assert matches == []
    assert diagnostics["rule_reasons"]["packet_loss"] != "index_pruned"

    doc_full = _document(
        [
            ("packet", "packet", "NOUN", "ROOT", 0),
            ("loss", "loss", "NOUN", "compound", 0),
        ]
    )
    matches_full = matcher(doc_full)
    assert len(matches_full) == 1


# Regression case: index still evaluates and reports unanchored frame.
def test_index_still_evaluates_and_reports_unanchored_frame() -> None:
    unanchored_frame = {
        "schema": "does-not-matter-for-this-test",
        "nodes": [
            {
                "id": "n0",
                "head": None,
                "deprel": "root",
                "kind": "slot",
                "slot": "host",
                "slot_type": "asset_ref",
                "required": True,
            },
        ],
    }
    matcher = GrammarFrameMatcher({"broken": unanchored_frame})
    doc = _document([("anything", "anything", "NOUN", "ROOT", 0)])

    diagnostics: dict = {}
    matches = matcher(doc, diagnostics=diagnostics)

    assert matches == []
    assert diagnostics["rule_reasons"]["broken"] == "invalid_frame"

    # A second, unrelated request must still evaluate and report it --
    # this frame can never match anything, but it must never go silent.
    diagnostics2: dict = {}
    matcher(_document([("totally", "totally", "ADV", "ROOT", 0)]), diagnostics=diagnostics2)
    assert diagnostics2["rule_reasons"]["broken"] == "invalid_frame"
