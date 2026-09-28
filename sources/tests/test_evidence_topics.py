from __future__ import annotations

import pytest

from nerdush.routing.evidence_topics import (
    EvidenceTopicMatch,
    compile_evidence_requirement_rules,
    evidence_topics_from_matches,
)
from nerdush.routing.grammar_frames import (
    GRAMMAR_FRAME_SCHEMA_V5,
    GrammarFrameMatcher,
)
from nerdush.routing.linguistic_backend import AnalyzedToken


# Set up the test scenario for tokens.
def _tokens(*rows: tuple[str, str, str]) -> tuple[AnalyzedToken, ...]:
    return tuple(
        AnalyzedToken(text, lemma, upos, head=0, deprel="root")
        for text, lemma, upos in rows
    )


# Set up the test scenario for detect.
def _detect(language: str, *rows: tuple[str, str, str]) -> EvidenceTopicMatch:
    rules = compile_evidence_requirement_rules()
    by_id = {str(rule["rule_id"]): rule for rule in rules}
    frames = {
        rule_id: rule["grammar_frame"]
        for rule_id, rule in by_id.items()
        if str(rule["grammar_frame"]["language"]) == language
    }
    matches = GrammarFrameMatcher(
        frames, expected_schema=GRAMMAR_FRAME_SCHEMA_V5
    )(_tokens(*rows))
    return evidence_topics_from_matches(matches, by_id)


# Regression case: compiled evidence rules are grammar v5 frames.
def test_compiled_evidence_rules_are_grammar_v5_frames() -> None:
    rules = compile_evidence_requirement_rules()
    assert rules
    assert all(
        rule["rule_id"].startswith("evidence:")
        and rule["grammar_frame"]["schema"] == GRAMMAR_FRAME_SCHEMA_V5
        for rule in rules
    )


# Regression case: zfs is detected in every supported language.
@pytest.mark.parametrize("language", ["en", "ru", "he", "es", "pt"])
def test_zfs_is_detected_in_every_supported_language(language: str) -> None:
    match = _detect(language, ("ZFS", "zfs", "PROPN"))
    assert match.data_paths == ("zfs.summary",)
    assert match.sections == ("zfs",)


# Regression case: lemma matching selects zfs view without summary.
def test_lemma_matching_selects_zfs_view_without_summary() -> None:
    match = _detect(
        "en",
        ("Show", "show", "VERB"),
        ("snapshots", "snapshot", "NOUN"),
    )
    assert match.data_paths == ("zfs.snapshots",)
    assert match.sections == ("zfs",)


# Regression case: packet loss requires both anchors in the ud frame.
def test_packet_loss_requires_both_anchors_in_the_ud_frame() -> None:
    alone = _detect("en", ("loss", "loss", "NOUN"))
    assert alone == EvidenceTopicMatch()

    match = _detect(
        "en",
        ("packets", "packet", "NOUN"),
        ("lost", "loss", "NOUN"),
    )
    assert match.data_paths == ("topology.subgraph", "network.path_probe")
    assert match.sections == ("interfaces",)


# Regression case: packet loss works in supported languages.
@pytest.mark.parametrize(
    ("language", "packet", "loss"),
    [
        ("he", "חבילה", "אובדן"),
        ("es", "paquete", "pérdida"),
        ("pt", "pacote", "perda"),
    ],
)
def test_packet_loss_works_in_supported_languages(
    language: str, packet: str, loss: str
) -> None:
    match = _detect(
        language,
        (packet, packet, "NOUN"),
        (loss, loss, "NOUN"),
    )
    assert "network.path_probe" in match.data_paths


# Regression case: log lines override log anomaly summary.
def test_log_lines_override_log_anomaly_summary() -> None:
    match = _detect(
        "ru",
        ("журнал", "журнал", "NOUN"),
        ("строки", "строка", "NOUN"),
    )
    assert match.data_paths == ("logs.system.lines",)
    assert match.sections == ("logs",)


# Regression case: ambiguous legacy foreign lemmas no longer force zfs.
@pytest.mark.parametrize(
    ("language", "lemma"),
    [
        ("he", "מצב"),
        ("es", "conjunto"),
        ("es", "dato"),
        ("pt", "conjunto"),
        ("pt", "dado"),
    ],
)
def test_ambiguous_legacy_foreign_lemmas_no_longer_force_zfs(
    language: str, lemma: str
) -> None:
    assert _detect(language, (lemma, lemma, "NOUN")) == EvidenceTopicMatch()
