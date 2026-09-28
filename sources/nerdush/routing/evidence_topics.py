"""Compiled Universal Dependencies evidence requirements.

These rules are part of the deterministic NLP catalogue. The router parses a
request once with Stanza and passes that one UD document to the same
GrammarFrameMatcher that selects actions. Higher layers consume the resulting
data paths and sections; they never re-tokenize or re-analyse user text.

Evidence frames use match_scope=evidence. Technical topic anchors such as ZFS
and journalctl can be attached to different verbs in otherwise valid requests,
so the frame validates lemma, morphology and UD component membership without
requiring one incidental dependency relation. Ambiguous first-pass HE/ES/PT
words from the previous compatibility table were removed; only reviewed
technical anchors remain.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from nerdush.routing.grammar_frames import (
    GRAMMAR_FRAME_SCHEMA_V5,
    UD_STANDARD,
)


@dataclass(frozen=True, slots=True)
class EvidenceTopicMatch:
    """Mandatory collection requirements emitted by the compiled catalog."""

    data_paths: tuple[str, ...] = ()
    sections: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _RuleSpec:
    name: str
    data_paths: tuple[str, ...]
    sections: tuple[str, ...]
    terms: Mapping[str, tuple[tuple[str, ...], ...]]


_SINGLE_RULES = (
    _RuleSpec(
        "zfs-summary",
        ("zfs.summary",),
        ("zfs",),
        {
            language: (("zfs",), ("zpool",), ("arc",), ("l2arc",))
            for language in ("en", "ru", "he", "es", "pt")
        },
    ),
    _RuleSpec(
        "zfs-datasets",
        ("zfs.datasets",),
        ("zfs",),
        {"en": (("dataset",),), "ru": (("датасет",),)},
    ),
    _RuleSpec(
        "zfs-snapshots",
        ("zfs.snapshots",),
        ("zfs",),
        {
            "en": (("snapshot",),),
            "ru": (("снимок",),),
            "he": (("snapshot",),),
            "es": (("instantánea",),),
            "pt": (("instantâneo",),),
        },
    ),
    _RuleSpec(
        "zfs-pool-properties",
        ("zfs.pool_properties",),
        ("zfs",),
        {"en": (("zpool",), ("pool",)), "ru": (("zpool",), ("пул",))},
    ),
    _RuleSpec(
        "zfs-properties",
        ("zfs.properties",),
        ("zfs",),
        {
            "en": (("compression",), ("recordsize",), ("dedup",)),
            "ru": (("сжатие",), ("recordsize",), ("дедупликация",)),
            "he": (("recordsize",),),
            "es": (("recordsize",), ("deduplicación",)),
            "pt": (("recordsize",), ("deduplicação",)),
        },
    ),
    _RuleSpec(
        "zfs-performance",
        ("zfs.performance",),
        ("zfs",),
        {
            language: (("iostat",), ("arc",), ("l2arc",))
            for language in ("en", "ru", "he", "es", "pt")
        },
    ),
    _RuleSpec(
        "logs-anomalies",
        ("logs.system.anomalies",),
        ("logs",),
        {
            language: tuple((term,) for term in ("syslog", "journal", "journalctl", "dmesg", "log"))
            for language in ("en", "ru", "he", "es", "pt")
        },
    ),
    _RuleSpec(
        "packet-loss",
        ("topology.subgraph", "network.path_probe"),
        ("interfaces",),
        {
            "en": (("packet", "loss"), ("packet", "drop")),
            "ru": (("пакет", "потеря"),),
            "he": (("חבילה", "אובדן"),),
            "es": (("paquete", "pérdida"),),
            "pt": (("pacote", "perda"),),
        },
    ),
    _RuleSpec(
        "path-probe",
        ("topology.subgraph", "network.path_probe"),
        ("interfaces",),
        {
            language: tuple((term,) for term in ("mtr", "tracepath", "traceroute"))
            for language in ("en", "ru", "he", "es", "pt")
        },
    ),
    _RuleSpec(
        "interfaces",
        ("network.interfaces",),
        ("interfaces",),
        {
            "en": (("interface",), ("nic",), ("ethernet",)),
            "ru": (("интерфейс",),),
            "es": (("interfaz",),),
            "pt": (("interface",),),
        },
    ),
    _RuleSpec(
        "storage",
        ("storage.summary",),
        ("storage",),
        {
            "en": (("disk",), ("filesystem",), ("raid",), ("lvm",), ("smart",), ("storage",)),
            "ru": (("диск",), ("raid",), ("lvm",), ("smart",)),
            "he": (("raid",), ("lvm",), ("smart",)),
            "es": (("raid",), ("lvm",), ("smart",), ("almacenamiento",)),
            "pt": (("raid",), ("lvm",), ("smart",), ("armazenamento",)),
        },
    ),
    _RuleSpec(
        "os",
        ("system.summary",),
        ("os",),
        {
            "en": (("uptime",), ("kernel",)),
            "ru": (("аптайм",),),
            "he": (("kernel",),),
            "es": (("kernel",),),
            "pt": (("kernel",),),
        },
    ),
    _RuleSpec(
        "virtualization",
        ("diagnostics.virtualization",),
        ("virtualization",),
        {
            "en": (("virtualization",), ("hypervisor",), ("kvm",), ("vmware",)),
            "ru": (("виртуализация",), ("kvm",), ("vmware",)),
            "he": (("hypervisor",), ("kvm",), ("vmware",)),
            "es": (("hipervisor",), ("kvm",), ("vmware",)),
            "pt": (("hipervisor",), ("kvm",), ("vmware",)),
        },
    ),
)

_LOG_LINE_TERMS = {
    "en": (("syslog", "line"), ("journal", "line"), ("journalctl", "line"), ("dmesg", "line"), ("log", "line")),
    "ru": (("syslog", "строка"), ("журнал", "строка"), ("лог", "строка")),
    "he": (("syslog", "שורה"), ("journal", "שורה")),
    "es": (("syslog", "línea"), ("journal", "línea"), ("log", "línea")),
    "pt": (("syslog", "linha"), ("journal", "linha"), ("log", "linha")),
}
_RULES = (*_SINGLE_RULES, _RuleSpec("logs-lines", ("logs.system.lines",), ("logs",), _LOG_LINE_TERMS))


def log_domain_anchor_terms() -> frozenset[str]:
    """Multilingual terms that classify a request as being about the logs
    domain (see the logs-anomalies/logs-lines rules above).

    These terms identify a request's topic, not a literal filter value.
    A domain word like "syslog" restates that the request is about logs
    -- it is not, by itself, a promise that the word appears verbatim in
    the evidence the request is looking for. Reused as a literal filter
    (nerdush/agent/infrastructure_inspection_tool.py), it can exclude the
    exact evidence it was meant to find: a Check_MK service named
    "Log /var/log/kern.log" does not contain the word "syslog", even
    though a request that says "syslog" is unambiguously about it.
    """
    terms: set[str] = set()
    for spec in _RULES:
        if "logs" not in spec.sections:
            continue
        for variants in spec.terms.values():
            for lemmas in variants:
                terms.add(" ".join(lemmas).casefold())
    return frozenset(terms)


# Produce frame for deterministic request routing.
def _frame(language: str, lemmas: tuple[str, ...]) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    for index, lemma in enumerate(lemmas):
        nodes.append(
            {
                "id": f"n{index}",
                "head": None if index == 0 else "n0",
                "deprel": "root" if index == 0 else "dep",
                "morphology": {},
                "kind": "token",
                "lemma": lemma.casefold(),
                "lower": lemma.casefold(),
                "upos": "",
                "required": True,
                "semantic": True,
                "morph_constraints": {},
            }
        )
    return {
        "schema": GRAMMAR_FRAME_SCHEMA_V5,
        "standard": UD_STANDARD,
        "language": language,
        "lexical_anchor_count": len(nodes),
        "semantic_anchor_count": len(nodes),
        "expected_polarity": "neutral",
        "reject_unmatched_predicates": False,
        "reject_unmatched_content": False,
        "match_scope": "evidence",
        "punctuation_policy": "sentence-and-clause-aware",
        "morphology_policy": "selected-constraints",
        "nodes": nodes,
    }


def compile_evidence_requirement_rules() -> list[dict[str, Any]]:
    """Return deterministic evidence frames embedded in the NLP artifact."""

    rules: list[dict[str, Any]] = []
    for spec in _RULES:
        for language, variants in sorted(spec.terms.items()):
            for number, lemmas in enumerate(variants, start=1):
                rules.append(
                    {
                        "rule_id": f"evidence:{spec.name}:{language}:{number}",
                        "data_paths": list(spec.data_paths),
                        "sections": list(spec.sections),
                        "grammar_frame": _frame(language, lemmas),
                    }
                )
    return rules


def evidence_topics_from_matches(
    matches: Iterable[object],
    rules_by_id: Mapping[str, Mapping[str, Any]],
) -> EvidenceTopicMatch:
    """Reduce matches from the shared grammar pass to collection contracts."""

    paths: list[str] = []
    sections: list[str] = []
    for match in matches:
        rule = rules_by_id.get(str(getattr(match, "rule_id", "")))
        if rule is None:
            continue
        paths.extend(str(path) for path in rule.get("data_paths", ()) if str(path))
        sections.extend(str(section) for section in rule.get("sections", ()) if str(section))
    paths = list(dict.fromkeys(paths))
    if any(path.startswith("zfs.") and path != "zfs.summary" for path in paths):
        paths = [path for path in paths if path != "zfs.summary"]
    if "logs.system.lines" in paths:
        paths = [path for path in paths if path != "logs.system.anomalies"]
    return EvidenceTopicMatch(
        data_paths=tuple(paths),
        sections=tuple(dict.fromkeys(sections)),
    )
