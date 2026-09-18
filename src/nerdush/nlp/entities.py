"""Exact identity protection against a scoped snapshot, not an intent detector."""

from __future__ import annotations

from dataclasses import dataclass
import re

from nerdush.contracts.identity import TargetRef
from nerdush.contracts.understanding import EntitySnapshot
from .grammar_frames import slot_surrogate
from .linguistic_backend import normalize_hebrew, strip_format_controls


def normalized(text: str, language: str) -> str:
    text = strip_format_controls(text)
    return normalize_hebrew(text) if language == "he" else text


@dataclass(frozen=True)
class Mention:
    start: int
    end: int
    surface: str
    candidates: tuple[TargetRef, ...]
    marker: str | None


@dataclass(frozen=True)
class PreparedText:
    text: str
    mentions: tuple[Mention, ...]


class EntityIndex:
    def __init__(self, snapshot: EntitySnapshot):
        self.snapshot = snapshot
        self._targets = {a.target.target_id: a.target for a in snapshot.aliases}

    def target(self, identifier: str) -> TargetRef:
        try:
            return self._targets[identifier]
        except KeyError:
            raise ValueError("unknown_canonical_target") from None

    def prepare(self, text: str, language: str) -> PreparedText:
        text = normalized(text, language)
        aliases = {}
        for value in self.snapshot.aliases:
            aliases.setdefault(normalized(value.alias, language).casefold(), {})[value.target.target_id] = value.target
        spans = []
        for alias, targets in aliases.items():
            if not alias:
                continue
            # A sentence-final dot is punctuation, but ".example" continues
            # an identifier. Never bind "node1" inside "node1.example".
            pattern = r"(?<![\w.-])" + re.escape(alias) + r"(?![\w-]|\.[\w-])"
            for match in re.finditer(pattern, text, re.IGNORECASE):
                spans.append((match.start(), match.end(), tuple(targets[k] for k in sorted(targets))))
        selected = []
        occupied = set()
        for start, end, targets in sorted(spans, key=lambda m: (-(m[1] - m[0]), m[0])):
            if not occupied.intersection(range(start, end)):
                selected.append((start, end, targets))
                occupied.update(range(start, end))
        mentions = []
        for position, (start, end, targets) in enumerate(sorted(selected)):
            kind = "asset_selector" if targets[0].kind == "collection" else "asset_ref"
            marker = slot_surrogate(kind, position) if len(targets) == 1 else None
            mentions.append(Mention(start, end, text[start:end], targets, marker))
        protected = text
        for mention in reversed(mentions):
            if mention.marker:
                protected = protected[:mention.start] + mention.marker + protected[mention.end:]
        return PreparedText(protected, tuple(mentions))
