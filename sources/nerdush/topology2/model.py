"""Containers of the second-generation topology graph."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from .components import ComponentReport
from .records import Host, MonitoringTarget, Subnet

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


@dataclass(slots=True, kw_only=True)
class Run:
    """Outcome of one owner function against one host."""

    asset: str
    function: str
    attempted_at: str
    path: str = ""
    observed_at: str = ""
    state: FragmentState = "failed"
    reason: str = ""
    rejected: int = 0
    missing_fields: tuple[str, ...] = ()


@dataclass(slots=True)
class Snapshot:
    """Published state of the graph: typed objects, side tables and indexes."""

    hosts: dict[str, Host] = field(default_factory=dict)
    monitoring_targets: dict[str, MonitoringTarget] = field(default_factory=dict)
    subnets: dict[str, Subnet] = field(default_factory=dict)
    source_failures: dict[str, str] = field(default_factory=dict)
    skipped_hosts: dict[str, str] = field(default_factory=dict)
    runs: dict[tuple[str, str], Run] = field(default_factory=dict)
    component_report: ComponentReport = field(default_factory=ComponentReport)
    indexes: Any = None
    by_reference: dict[str, set[str]] = field(default_factory=dict)
    ips_by_asset: dict[str, set[str]] = field(default_factory=dict)
    by_name: dict[str, set[str]] = field(default_factory=dict)
    by_ip: dict[str, set[str]] = field(default_factory=dict)
    by_mac: dict[str, set[str]] = field(default_factory=dict)
    by_serial: dict[str, set[str]] = field(default_factory=dict)
    by_branch: dict[str, set[str]] = field(default_factory=dict)
    # Source evidence and connection locators are side tables. They do not add
    # fields to Host/Hardware/Network records or change graph2.json's structure.
    inventory_observations: dict = field(default_factory=dict)
    inventory_lldp: dict = field(default_factory=dict)
    inventory_origins: dict = field(default_factory=dict)
    inventory_report: dict = field(default_factory=dict)
    connection_targets: dict[str, dict] = field(default_factory=dict)

    async def request(self, reader, consumer, *args, **kwargs):
        """Evaluate a function with ordinary static and request-local live properties."""
        from .live import request
        return await request(self, reader, consumer, *args, **kwargs)

    def host_names(self) -> dict[str, str]:
        return {host.name: asset for asset, host in self.hosts.items() if host.name}

