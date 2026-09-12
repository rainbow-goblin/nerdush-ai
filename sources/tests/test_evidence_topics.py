from __future__ import annotations

import pytest

from nerdush.routing.evidence_topics import (
    EvidenceTopicMatch,
    content_lemmas,
    detect_evidence_topics,
    detect_evidence_topics_in_text,
)
from nerdush.routing.linguistic_backend import AnalyzedToken


def _tokens(*rows: tuple[str, str, str]) -> tuple[AnalyzedToken, ...]:
    """Build synthetic Stanza-shaped tokens: (text, lemma, upos)."""

    return tuple(
        AnalyzedToken(text, lemma, upos, head=0, deprel="root")
        for text, lemma, upos in rows
    )


def test_content_lemmas_drops_function_words_and_casefolds() -> None:
    tokens = _tokens(
        ("Show", "show", "VERB"),
        ("the", "the", "DET"),
        ("ZFS", "ZFS", "PROPN"),
        ("on", "on", "ADP"),
    )
    assert content_lemmas(tokens) == frozenset({"show", "zfs"})


@pytest.mark.parametrize(
    ("language", "lemma"),
    [
        ("en", "zfs"),
        ("ru", "zfs"),
        ("he", "zfs"),
        ("es", "zfs"),
        ("pt", "zfs"),
    ],
)
def test_zfs_is_detected_in_every_supported_language(language: str, lemma: str) -> None:
    match = detect_evidence_topics(frozenset({lemma}), language)
    assert "zfs" in match.sections
    assert match.data_paths == ("zfs.summary",)


def test_zfs_view_selection_replaces_the_summary_default() -> None:
    match = detect_evidence_topics(frozenset({"zfs", "snapshot"}), "en")
    assert match.data_paths == ("zfs.snapshots",)
    assert "zfs.summary" not in match.data_paths


def test_russian_inflections_collapse_to_one_lemma() -> None:
    # "интерфейсов" / "интерфейсам" / "интерфейсом" all lemmatize to "интерфейс",
    # which the replaced substring table had to enumerate by hand.
    match = detect_evidence_topics(frozenset({"интерфейс"}), "ru")
    assert "interfaces" in match.sections
    assert "network.interfaces" in match.data_paths


def test_packet_loss_requires_both_halves_of_the_pair() -> None:
    both = detect_evidence_topics(frozenset({"packet", "loss"}), "en")
    assert "topology.subgraph" in both.data_paths
    assert "network.path_probe" in both.data_paths
    assert "interfaces" in both.sections

    # A bare "loss" must not force an active path probe. The substring table
    # this replaces matched the stem "потер" on its own.
    alone = detect_evidence_topics(frozenset({"loss"}), "en")
    assert "network.path_probe" not in alone.data_paths


def test_packet_loss_pair_works_in_hebrew_spanish_portuguese() -> None:
    for language, packet, loss in (
        ("he", "חבילה", "אובדן"),
        ("es", "paquete", "pérdida"),
        ("pt", "pacote", "perda"),
    ):
        match = detect_evidence_topics(frozenset({packet, loss}), language)
        assert "network.path_probe" in match.data_paths, language


def test_traceroute_alone_is_a_sufficient_signal() -> None:
    match = detect_evidence_topics(frozenset({"mtr"}), "ru")
    assert "network.path_probe" in match.data_paths


def test_logs_split_between_lines_and_anomalies() -> None:
    anomalies = detect_evidence_topics(frozenset({"журнал"}), "ru")
    assert anomalies.data_paths == ("logs.system.anomalies",)

    lines = detect_evidence_topics(frozenset({"журнал", "строка"}), "ru")
    assert lines.data_paths == ("logs.system.lines",)


def test_unknown_language_forces_nothing() -> None:
    assert detect_evidence_topics(frozenset({"zfs", "packet", "loss"}), "xx") == (
        EvidenceTopicMatch()
    )


def test_results_are_deduplicated_and_ordered() -> None:
    # "interface" and the packet-loss pair both contribute the interfaces
    # section; it must appear exactly once.
    match = detect_evidence_topics(
        frozenset({"packet", "loss", "interface"}), "en"
    )
    assert match.sections.count("interfaces") == 1
    assert len(set(match.data_paths)) == len(match.data_paths)


@pytest.mark.asyncio
async def test_missing_router_degrades_to_an_empty_match() -> None:
    assert await detect_evidence_topics_in_text(None, "en", "zfs snapshots") == (
        EvidenceTopicMatch()
    )


@pytest.mark.asyncio
async def test_backend_failure_degrades_to_an_empty_match() -> None:
    class _FailingRouter:
        async def analyze(self, language: str, text: str):
            raise RuntimeError("stanza_backend_unavailable")

    result = await detect_evidence_topics_in_text(
        _FailingRouter(), "en", "zfs snapshots"
    )
    assert result == EvidenceTopicMatch()


@pytest.mark.asyncio
async def test_router_output_drives_detection() -> None:
    class _StubRouter:
        async def analyze(self, language: str, text: str):
            class _Doc:
                tokens = _tokens(
                    ("покажи", "показать", "VERB"),
                    ("снимки", "снимок", "NOUN"),
                )

            return _Doc()

    result = await detect_evidence_topics_in_text(_StubRouter(), "ru", "покажи снимки")
    assert result.data_paths == ("zfs.snapshots",)
    assert result.sections == ("zfs",)
