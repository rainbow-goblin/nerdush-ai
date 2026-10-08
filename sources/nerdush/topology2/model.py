"""Containers of the second-generation topology graph."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from .records import Run, Snapshot  # noqa: F401 - public generated root/diagnostic types

FragmentState = Literal["ok", "partial", "absent", "not_applicable", "failed"]


@dataclass(frozen=True, slots=True, kw_only=True)
class Fragment:
    """One branch produced by its owner function.

    ``incomplete`` lists the paths the function tried to fill and could not, so
    the merge keeps their previous values instead of dropping them. An empty
    list with ``state='ok'`` means the branch is complete and replaces whatever
    was there.
    """

    asset: str
    path: str
    state: FragmentState
    function: str
    observed_at: str
    value: Any = None
    incomplete: tuple[str, ...] = ()
    reason: str = ""
    rejected: int = 0
    missing_fields: tuple[str, ...] = ()

