"""Carry source-aware table policies alongside a backward-compatible text answer."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TablePolicy:
    """Raw comparisons have already run; transport must not repeat them on rounded text."""

    headers: tuple[str, ...]
    rows: int
    constants: tuple[int, ...] = ()


class RenderedAnswer(str):
    """A normal string for history/CLI, with request-local delivery metadata for Telegram."""

    def __new__(
        cls,
        text: str,
        *,
        tables=(),
        delivery="page",
        observation_contexts=(),
        observation_notes=(),
    ):
        instance = super().__new__(cls, text)
        instance.tables = tuple(tables)
        instance.delivery = delivery
        instance.observation_contexts = tuple(observation_contexts)
        instance.observation_notes = tuple(observation_notes)
        return instance
