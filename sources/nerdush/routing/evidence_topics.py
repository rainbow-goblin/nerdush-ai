"""Canonical, lemma-based mandatory evidence topics.

Single source of truth for "this request implies some class of live data must
be collected, whether or not the model happened to ask for it by name." Both
the free-form inspection tool and the pre-flight context planner previously
kept their own independent literal-keyword table for this
(``_MANDATORY_INSPECTION_HINTS`` in ``agent/tools.py`` and
``explicit_dynamic_data_paths`` in ``agent/context_broker.py``). The two had
already drifted apart on at least one term, and both covered only English and
Russian even though the product supports five languages and already runs a
Stanza pipeline for all of them.

This module matches Stanza *lemmas* of content words (NOUN/PROPN/VERB/ADJ/ADV/
NUM -- the same notion already codified as ``_V5_CONTENT_UPOS`` in
``grammar_frames.py``) rather than raw casefolded substrings, following the
same per-language lemma-set idiom already used there for
``_V5_POLITE_LEMMAS``/``_NEGATION_LEMMAS``. Lemmatization means one dictionary
form covers every inflection automatically, so covering all five languages is
a bounded list of dictionary words, not an open-ended list of word forms.

Confidence note: the en/ru lemma sets below are ported directly from the
tables they replace and match the same coverage. The he/es/pt sets are a
first pass using standard technical vocabulary; they have not been checked
against this project's actual Stanza lemma output for those languages and are
intentionally narrower where a reliable single-lemma signal was not obvious
(compound phrases such as "operating system" or "file system" are omitted
rather than guessed at as lemma pairs). Treat he/es/pt coverage as needing
native or in-container verification before relying on it at parity with
en/ru.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from nerdush.routing.linguistic_backend import AnalyzedToken

if TYPE_CHECKING:
    from nerdush.routing.nlp_router import NlpRouter

# Same "content word" notion already codified for grammar-frame matching in
# grammar_frames.py: function words never carry topic meaning on their own.
_CONTENT_UPOS = frozenset({"ADJ", "ADV", "NOUN", "NUM", "PROPN", "VERB"})

_EMPTY: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class EvidenceTopicMatch:
    """Mandatory requirements inferred from a request's wording."""

    data_paths: tuple[str, ...] = ()
    sections: tuple[str, ...] = ()


def content_lemmas(tokens: Iterable[AnalyzedToken]) -> frozenset[str]:
    """Lowercased lemmas of content-bearing tokens only."""

    return frozenset(
        token.lemma.strip().casefold()
        for token in tokens
        if token.upos in _CONTENT_UPOS and token.lemma.strip()
    )


def _present(table: Mapping[str, frozenset[str]], language: str, lemmas: frozenset[str]) -> bool:
    wanted = table.get(language, _EMPTY)
    return bool(wanted) and not wanted.isdisjoint(lemmas)


# --- ZFS -------------------------------------------------------------------

_ZFS_DOMAIN_LEMMAS: dict[str, frozenset[str]] = {
    "en": frozenset(
        {"zfs", "zpool", "dataset", "snapshot", "arc", "l2arc", "compression", "recordsize", "dedup"}
    ),
    "ru": frozenset(
        {"zfs", "zpool", "датасет", "снимок", "arc", "l2arc", "сжатие", "recordsize", "дедупликация"}
    ),
    # First pass, not yet Stanza-verified -- see module docstring.
    "he": frozenset({"zfs", "zpool", "תמונה", "מצב", "arc", "l2arc", "דחיסה", "recordsize", "כפילות"}),
    "es": frozenset(
        {"zfs", "zpool", "instantánea", "conjunto", "dato", "arc", "l2arc", "compresión", "recordsize", "deduplicación"}
    ),
    "pt": frozenset(
        {"zfs", "zpool", "instantâneo", "conjunto", "dado", "arc", "l2arc", "compressão", "recordsize", "deduplicação"}
    ),
}

_ZFS_VIEW_LEMMAS: dict[str, dict[str, frozenset[str]]] = {
    "datasets": {
        "en": frozenset({"dataset"}),
        "ru": frozenset({"датасет"}),
        "he": frozenset({"מצב"}),
        "es": frozenset({"conjunto", "dato"}),
        "pt": frozenset({"conjunto", "dado"}),
    },
    "snapshots": {
        "en": frozenset({"snapshot"}),
        "ru": frozenset({"снимок"}),
        "he": frozenset({"תמונה"}),
        "es": frozenset({"instantánea"}),
        "pt": frozenset({"instantâneo"}),
    },
    "pool_properties": {
        "en": frozenset({"pool"}),
        "ru": frozenset({"пул"}),
        "he": frozenset(),  # not yet reviewed
        "es": frozenset(),
        "pt": frozenset(),
    },
    "properties": {
        "en": frozenset({"compression", "recordsize", "dedup"}),
        "ru": frozenset({"сжатие", "recordsize", "дедупликация"}),
        "he": frozenset({"דחיסה", "recordsize", "כפילות"}),
        "es": frozenset({"compresión", "recordsize", "deduplicación"}),
        "pt": frozenset({"compressão", "recordsize", "deduplicação"}),
    },
    "performance": {
        "en": frozenset({"performance", "iostat", "arc", "l2arc"}),
        "ru": frozenset({"производительность", "arc", "l2arc"}),
        "he": frozenset({"arc", "l2arc"}),
        "es": frozenset({"rendimiento", "arc", "l2arc"}),
        "pt": frozenset({"desempenho", "arc", "l2arc"}),
    },
}
_ZFS_VIEWS_ORDER = ("datasets", "snapshots", "pool_properties", "properties", "performance")

# --- Logs --------------------------------------------------------------

_LOG_DOMAIN_LEMMAS: dict[str, frozenset[str]] = {
    "en": frozenset({"syslog", "journal", "journalctl", "dmesg", "log"}),
    "ru": frozenset({"syslog", "journal", "journalctl", "dmesg", "лог", "журнал"}),
    "he": frozenset({"syslog", "journal", "journalctl", "dmesg", "יומן"}),
    "es": frozenset({"syslog", "journal", "journalctl", "dmesg", "registro", "bitácora"}),
    "pt": frozenset({"syslog", "journal", "journalctl", "dmesg", "registro", "log"}),
}
_LOG_LINES_LEMMAS: dict[str, frozenset[str]] = {
    "en": frozenset({"all", "line", "event"}),
    "ru": frozenset({"весь", "строка", "событие"}),
    "he": frozenset({"כל", "שורה", "אירוע"}),
    "es": frozenset({"todo", "línea", "evento"}),
    "pt": frozenset({"todo", "linha", "evento"}),
}

# --- Packet loss / active network path -------------------------------------
# Requires both halves of the pair present (e.g. "packet" AND "loss"), unlike
# a single ambiguous stem; the standalone tool names are strong signals on
# their own. This is a real precision improvement over the substring "потер"
# it replaces, which matched any word sharing that stem.

_PACKET_LOSS_PAIR_LEMMAS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "en": (frozenset({"packet"}), frozenset({"loss", "drop"})),
    "ru": (frozenset({"пакет"}), frozenset({"потеря"})),
    "he": (frozenset({"חבילה"}), frozenset({"אובדן"})),
    "es": (frozenset({"paquete"}), frozenset({"pérdida"})),
    "pt": (frozenset({"pacote"}), frozenset({"perda"})),
}
_PACKET_LOSS_TOOL_LEMMAS: dict[str, frozenset[str]] = {
    language: frozenset({"mtr", "tracepath", "traceroute"})
    for language in ("en", "ru", "he", "es", "pt")
}

# --- Interfaces (non packet-loss wording) -----------------------------------

_INTERFACE_LEMMAS: dict[str, frozenset[str]] = {
    "en": frozenset({"interface", "link", "nic", "ethernet"}),
    "ru": frozenset({"интерфейс", "линк"}),
    "he": frozenset({"ממשק", "קישור"}),
    "es": frozenset({"interfaz", "enlace"}),
    "pt": frozenset({"interface", "enlace"}),
}

# --- Storage -----------------------------------------------------------
# he/es/pt are intentionally narrower: the en/ru sets include compound
# concepts ("diskspace", "filesystem", "mount") ported as single lemmas from
# the tables this replaces; the equivalent he/es/pt terms are two-word
# phrases and were left out of this first pass rather than guessed at.

_STORAGE_LEMMAS: dict[str, frozenset[str]] = {
    "en": frozenset({"disk", "diskspace", "filesystem", "mount", "raid", "lvm", "smart", "storage"}),
    "ru": frozenset({"диск", "файловый", "раздел", "место", "raid", "lvm", "smart"}),
    "he": frozenset({"דיסק", "אחסון", "raid", "lvm", "smart"}),
    "es": frozenset({"disco", "almacenamiento", "raid", "lvm", "smart"}),
    "pt": frozenset({"disco", "armazenamento", "raid", "lvm", "smart"}),
}

# --- OS ------------------------------------------------------------------
# he/es/pt: "uptime" and "operating system" are compound phrases in these
# languages and were left out of this first pass; "kernel" alone is kept as
# a reliable single-lemma signal.

_OS_LEMMAS: dict[str, frozenset[str]] = {
    "en": frozenset({"uptime", "kernel"}),
    "ru": frozenset({"ядро", "аптайм"}),
    "he": frozenset({"ליבה"}),
    "es": frozenset({"núcleo"}),
    "pt": frozenset({"núcleo"}),
}

# --- Virtualization ----------------------------------------------------

_VIRTUALIZATION_LEMMAS: dict[str, frozenset[str]] = {
    "en": frozenset({"virtualization", "hypervisor", "kvm", "vmware"}),
    "ru": frozenset({"виртуализация", "kvm", "vmware"}),
    "he": frozenset({"וירטואליזציה", "hypervisor", "kvm", "vmware"}),
    "es": frozenset({"virtualización", "hipervisor", "kvm", "vmware"}),
    "pt": frozenset({"virtualização", "hipervisor", "kvm", "vmware"}),
}


def detect_evidence_topics(lemmas: frozenset[str], language: str) -> EvidenceTopicMatch:
    """Derive mandatory data paths and inspect_infrastructure sections.

    ``lemmas`` should already be lowercased content-word lemmas -- see
    ``content_lemmas``. Pure function: no I/O, easily unit-tested with
    synthetic tokens the way ``test_grammar_frames.py`` already does.
    """

    data_paths: list[str] = []
    sections: list[str] = []

    if _present(_ZFS_DOMAIN_LEMMAS, language, lemmas):
        sections.append("zfs")
        view_paths = [
            f"zfs.{view}"
            for view in _ZFS_VIEWS_ORDER
            if _present(_ZFS_VIEW_LEMMAS[view], language, lemmas)
        ]
        data_paths.extend(view_paths or ["zfs.summary"])

    if _present(_LOG_DOMAIN_LEMMAS, language, lemmas):
        sections.append("logs")
        data_paths.append(
            "logs.system.lines"
            if _present(_LOG_LINES_LEMMAS, language, lemmas)
            else "logs.system.anomalies"
        )

    packet_lemma, loss_lemma = _PACKET_LOSS_PAIR_LEMMAS.get(language, (_EMPTY, _EMPTY))
    packet_loss_wording = (
        bool(packet_lemma) and not packet_lemma.isdisjoint(lemmas)
        and bool(loss_lemma) and not loss_lemma.isdisjoint(lemmas)
    ) or _present(_PACKET_LOSS_TOOL_LEMMAS, language, lemmas)
    if packet_loss_wording:
        # Packet loss implies both an interface-counter check and an active
        # path probe -- the two tables this replaces each enforced only one
        # half of that.
        sections.append("interfaces")
        data_paths.extend(("topology.subgraph", "network.path_probe"))

    if _present(_INTERFACE_LEMMAS, language, lemmas):
        sections.append("interfaces")
        data_paths.append("network.interfaces")

    if _present(_STORAGE_LEMMAS, language, lemmas):
        sections.append("storage")
        data_paths.append("storage.summary")

    if _present(_OS_LEMMAS, language, lemmas):
        sections.append("os")
        data_paths.append("system.summary")

    if _present(_VIRTUALIZATION_LEMMAS, language, lemmas):
        sections.append("virtualization")
        data_paths.append("diagnostics.virtualization")

    return EvidenceTopicMatch(
        data_paths=tuple(dict.fromkeys(data_paths)),
        sections=tuple(dict.fromkeys(sections)),
    )


async def detect_evidence_topics_in_text(
    router: NlpRouter | None, language: str, text: str
) -> EvidenceTopicMatch:
    """Analyze ``text`` and return its mandatory evidence topics.

    Degrades to an empty match -- forcing nothing extra, never raising -- when
    the linguistic backend is unavailable or disabled, mirroring how
    ``_detect_language_node``/``_route_request_node`` already degrade to
    ``xx``/legacy routing without one.
    """

    if router is None or not text.strip():
        return EvidenceTopicMatch()
    try:
        document = await router.analyze(language, text)
    except Exception:  # noqa: BLE001 - evidence topic detection is advisory
        return EvidenceTopicMatch()
    return detect_evidence_topics(content_lemmas(document.tokens), language)
