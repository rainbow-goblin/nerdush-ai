from __future__ import annotations

from nerdush.routing.grammar_frames import GrammarFrameMatcher
from tests.test_grammar_frames import _document, _host_frame


def test_repeated_calls_on_the_same_matcher_do_not_leak_state() -> None:
    """The precomputed required/by_id structures are now shared across
    every call for a given rule_id instead of being rebuilt per call.
    Nothing in _match_frame may mutate them -- if a future change breaks
    that invariant, a matching call would start silently affecting the
    next one. Interleave matching and non-matching documents on the same
    matcher instance and confirm every outcome is exactly what a fresh
    matcher would produce, regardless of call order or repetition.
    """
    matcher = GrammarFrameMatcher({"host_status:ru:1": _host_frame()})

    matching_doc = _document(
        [
            ("Покажи", "показать", "VERB", "ROOT", 0),
            ("состояние", "состояние", "NOUN", "obj", 0),
            ("intkvm1", "intkvm1", "PROPN", "nmod", 1),
        ]
    )
    non_matching_doc = _document(
        [("Привет", "привет", "INTJ", "ROOT", 0)]
    )

    for _ in range(3):
        assert len(matcher(matching_doc)) == 1
        assert matcher(non_matching_doc) == []
        assert len(matcher(matching_doc)) == 1

    # A fresh matcher on the same frame must agree with the reused one --
    # proves the shared cache never drifted from a from-scratch build.
    fresh = GrammarFrameMatcher({"host_status:ru:1": _host_frame()})
    assert matcher(matching_doc)[0].slots == fresh(matching_doc)[0].slots
