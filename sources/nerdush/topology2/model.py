"""Records and containers of the second-generation topology graph."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

FragmentState = Literal["ok", "partial", "failed"]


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


@dataclass(slots=True, kw_only=True)
class Run:
    """Outcome of one owner function against one host."""

    asset: str
    function: str
    attempted_at: str
    observed_at: str = ""
    state: FragmentState = "failed"
    reason: str = ""
    rejected: int = 0


@dataclass(slots=True)
class Snapshot:
    """Published state of the graph: data, side tables and derived indexes."""

    hosts: dict[str, dict[str, Any]] = field(default_factory=dict)
    monitoring_targets: dict[str, dict[str, Any]] = field(default_factory=dict)
    subnets: dict[str, dict[str, Any]] = field(default_factory=dict)
    runs: dict[tuple[str, str], Run] = field(default_factory=dict)
    by_name: dict[str, set[str]] = field(default_factory=dict)
    by_ip: dict[str, set[str]] = field(default_factory=dict)
    by_mac: dict[str, set[str]] = field(default_factory=dict)
    by_serial: dict[str, set[str]] = field(default_factory=dict)
    by_branch: dict[str, set[str]] = field(default_factory=dict)

    def host_names(self) -> dict[str, str]:
        return {host["name"]: asset for asset, host in self.hosts.items() if host.get("name")}
