# Project monitored hosts, services, and relations into discovery evidence.

from __future__ import annotations

import asyncio
import time
from typing import Any, Literal

from .client import LivestatusClient

HOST_STATES = {
    0: "UP",
    1: "DOWN",
    2: "UNREACHABLE",
    3: "PENDING",
}
SERVICE_STATES = {
    0: "OK",
    1: "WARN",
    2: "CRIT",
    3: "UNKNOWN",
}

HOST_PROBLEM_COLUMNS = [
    "name",
    "alias",
    "address",
    "state",
    "state_type",
    "plugin_output",
    "parents",
    "groups",
    "last_check",
    "last_state_change",
    "acknowledged",
    "scheduled_downtime_depth",
    "notifications_enabled",
    "is_flapping",
]
SERVICE_PROBLEM_COLUMNS = [
    "host_name",
    "description",
    "state",
    "state_type",
    "plugin_output",
    "check_command",
    "last_check",
    "last_state_change",
    "acknowledged",
    "scheduled_downtime_depth",
    "notifications_enabled",
    "is_flapping",
    "groups",
]
HOST_CONTEXT_SERVICE_COLUMNS = [*SERVICE_PROBLEM_COLUMNS, "perf_data"]


class TopologyService:
    # Initialize TopologyService from the supplied settings and collaborators.
    def __init__(self, client: LivestatusClient) -> None:
        self.client = client

    async def inventory_snapshot(self) -> dict[str, Any]:
        """Return the authoritative Check_MK host and service catalogue.

        This is intentionally a read-only Livestatus snapshot.  Names,
        criticality labels and monitoring ownership from this source take
        precedence when the canonical topology is compiled.
        """
        host_columns = [
            "name",
            "display_name",
            "parents",
            "address",
            "groups",
            "labels",
            "state",
            "hard_state",
        ]
        service_columns = [
            "host_name",
            "description",
            "display_name",
            "groups",
            "labels",
            "state",
            "hard_state",
            "check_command",
            # Without the check text a service state says that something is
            # wrong but never what: "zpool status WARN" instead of the device
            # that failed and the command that clears it.
            "plugin_output",
            "last_state_change",
        ]
        hosts, services = await asyncio.gather(
            self.client.query("hosts", host_columns),
            self.client.query("services", service_columns),
        )
        return {
            "source": "checkmk_livestatus",
            "observed_at": int(time.time()),
            "hosts": hosts,
            "services": services,
        }

    async def monitoring_summary(self) -> dict[str, Any]:
        """Return compact current host/service state counts."""
        host_stats, service_stats = await asyncio.gather(
            self.client.stats(
                "hosts",
                {
                    "up": "state = 0",
                    "down": "state = 1",
                    "unreachable": "state = 2",
                    "pending": "state = 3",
                },
            ),
            self.client.stats(
                "services",
                {
                    "ok": "state = 0",
                    "warn": "state = 1",
                    "crit": "state = 2",
                    "unknown": "state = 3",
                },
            ),
        )
        return {
            "queried_at": int(time.time()),
            "hosts": {
                **host_stats,
                "problem": sum(
                    int(host_stats.get(name, 0))
                    for name in ("down", "unreachable", "pending")
                ),
            },
            "services": {
                **service_stats,
                "problem": sum(
                    int(service_stats.get(name, 0))
                    for name in ("warn", "crit", "unknown")
                ),
            },
        }

    async def group_hosts_by_monitoring_selector(
        self,
        selector: str,
    ) -> dict[str, Any]:
        """Group monitored hosts by one code-owned selector.

        The selector vocabulary is deliberately closed. This is a fleet
        grouping query, not arbitrary Livestatus expression execution.
        """

        selected = str(selector).strip().casefold()
        supported = {
            "monitoring.host_state",
            "monitoring.service_state",
            "monitoring.problem_service",
            "monitoring.acknowledged",
            "monitoring.downtime",
        }
        if selected not in supported:
            return {
                "error": "unsupported_monitoring_selector",
                "selector": selected,
                "supported_selectors": sorted(supported),
            }

        host_rows: list[dict[str, Any]] = []
        service_rows: list[dict[str, Any]] = []
        if selected == "monitoring.host_state":
            host_rows = await self.client.query("hosts", ["name", "state"])
        elif selected == "monitoring.service_state":
            service_rows = await self.client.query(
                "services", ["host_name", "description", "state"]
            )
        elif selected == "monitoring.problem_service":
            service_rows = await self.client.query(
                "services",
                ["host_name", "description", "state"],
                ["state != 0"],
            )
        elif selected == "monitoring.acknowledged":
            host_rows, service_rows = await asyncio.gather(
                self.client.query(
                    "hosts", ["name", "state", "acknowledged"], ["acknowledged > 0"]
                ),
                self.client.query(
                    "services",
                    ["host_name", "description", "state", "acknowledged"],
                    ["acknowledged > 0"],
                ),
            )
        else:
            host_rows, service_rows = await asyncio.gather(
                self.client.query(
                    "hosts",
                    ["name", "state", "scheduled_downtime_depth"],
                    ["scheduled_downtime_depth > 0"],
                ),
                self.client.query(
                    "services",
                    ["host_name", "description", "state", "scheduled_downtime_depth"],
                    ["scheduled_downtime_depth > 0"],
                ),
            )

        grouped: dict[str, dict[str, Any]] = {}

        # Add the requested value.
        def add(group: str, host: str, *, object_kind: str) -> None:
            bucket = grouped.setdefault(
                group,
                {
                    "value": group,
                    "hosts": set(),
                    "host_objects": 0,
                    "service_objects": 0,
                },
            )
            bucket["hosts"].add(host)
            bucket[f"{object_kind}_objects"] += 1

        for row in host_rows:
            if selected == "monitoring.host_state":
                group = HOST_STATES.get(int(row.get("state", 3)), "PENDING")
            elif selected == "monitoring.acknowledged":
                group = "acknowledged"
            else:
                group = "downtime"
            add(group, str(row.get("name") or "?"), object_kind="host")

        for row in service_rows:
            state = SERVICE_STATES.get(int(row.get("state", 3)), "UNKNOWN")
            if selected == "monitoring.service_state":
                group = state
            elif selected == "monitoring.problem_service":
                group = str(row.get("description") or "unknown service")
            elif selected == "monitoring.acknowledged":
                group = "acknowledged"
            else:
                group = "downtime"
            add(group, str(row.get("host_name") or "?"), object_kind="service")

        groups = []
        for value, bucket in sorted(grouped.items()):
            hosts = sorted(bucket.pop("hosts"))
            groups.append(
                {**bucket, "value": value, "host_count": len(hosts), "hosts": hosts}
            )
        return {
            "selector": selected,
            "queried_at": int(time.time()),
            "group_count": len(groups),
            "host_count": len({host for group in groups for host in group["hosts"]}),
            "object_count": len(host_rows) + len(service_rows),
            "groups": groups,
            "coverage": {"complete": True, "source": "checkmk_livestatus"},
        }

    # Produce problem hosts for monitoring evidence.
    async def problem_hosts(
        self,
        host: str = "",
        *,
        hard_state_only: bool = False,
        unacknowledged_only: bool = False,
        exclude_downtime: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        filters = ["state != 0"]
        if host:
            filters.append(f"name = {self.client.safe_value(host)}")
        if hard_state_only:
            filters.append("state_type = 1")
        if unacknowledged_only:
            filters.append("acknowledged = 0")
        if exclude_downtime:
            filters.append("scheduled_downtime_depth = 0")
        rows = await self.client.query(
            "hosts",
            HOST_PROBLEM_COLUMNS,
            filters,
            limit=self._bounded_limit(limit),
            order_by=["last_state_change desc"],
        )
        return self._decorate(rows, kind="host")

    # Produce critical services for monitoring evidence.
    async def critical_services(
        self,
        host: str = "",
        *,
        hard_state_only: bool = True,
        unacknowledged_only: bool = True,
        exclude_downtime: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        filters = ["state = 2"]
        if host:
            filters.append(f"host_name = {self.client.safe_value(host)}")
        if hard_state_only:
            filters.append("state_type = 1")
        if unacknowledged_only:
            filters.append("acknowledged = 0")
        if exclude_downtime:
            filters.append("scheduled_downtime_depth = 0")
        rows = await self.client.query(
            "services",
            SERVICE_PROBLEM_COLUMNS,
            filters,
            limit=self._bounded_limit(limit),
            order_by=["last_state_change desc"],
        )
        return self._decorate(rows, kind="service")

    # Produce problem services for monitoring evidence.
    async def problem_services(
        self,
        host: str = "",
        *,
        states: str | list[str] = "",
        hard_state_only: bool = False,
        unacknowledged_only: bool = False,
        exclude_downtime: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        requested_states = (
            [item.strip().upper() for item in states.split(",") if item.strip()]
            if isinstance(states, str)
            else [str(item).strip().upper() for item in states if str(item).strip()]
        )
        state_numbers = {
            name: number for number, name in SERVICE_STATES.items() if name != "OK"
        }
        selected = sorted(
            {state_numbers[name] for name in requested_states if name in state_numbers}
        )
        filters = [f"state = {selected[0]}"] if len(selected) == 1 else ["state != 0"]
        if host:
            filters.append(f"host_name = {self.client.safe_value(host)}")
        if hard_state_only:
            filters.append("state_type = 1")
        if unacknowledged_only:
            filters.append("acknowledged = 0")
        if exclude_downtime:
            filters.append("scheduled_downtime_depth = 0")
        rows = await self.client.query(
            "services",
            SERVICE_PROBLEM_COLUMNS,
            filters,
            limit=self._bounded_limit(limit),
            order_by=["state desc", "last_state_change desc"],
        )
        if len(selected) > 1:
            rows = [row for row in rows if int(row.get("state", -1)) in selected]
        return self._decorate(rows, kind="service")

    # Produce recent state changes for monitoring evidence.
    async def recent_state_changes(
        self,
        minutes: int = 60,
        host: str = "",
        *,
        problems_only: bool = True,
        limit: int = 50,
    ) -> dict[str, Any]:
        bounded_minutes = max(1, min(int(minutes), 10_080))
        changed_after = int(time.time()) - bounded_minutes * 60
        host_filters = [f"last_state_change >= {changed_after}"]
        service_filters = [f"last_state_change >= {changed_after}"]
        if problems_only:
            host_filters.append("state != 0")
            service_filters.append("state != 0")
        if host:
            safe_host = self.client.safe_value(host)
            host_filters.append(f"name = {safe_host}")
            service_filters.append(f"host_name = {safe_host}")

        bounded_limit = self._bounded_limit(limit)
        host_rows, service_rows = await asyncio.gather(
            self.client.query(
                "hosts",
                HOST_PROBLEM_COLUMNS,
                host_filters,
                limit=bounded_limit,
                order_by=["last_state_change desc"],
            ),
            self.client.query(
                "services",
                SERVICE_PROBLEM_COLUMNS,
                service_filters,
                limit=bounded_limit,
                order_by=["last_state_change desc"],
            ),
        )
        return {
            "window_minutes": bounded_minutes,
            "changed_after": changed_after,
            "problems_only": problems_only,
            "hosts": self._decorate(host_rows, kind="host"),
            "services": self._decorate(service_rows, kind="service"),
        }

    # Produce downtime problems for monitoring evidence.
    async def downtime_problems(
        self,
        host: str = "",
        *,
        limit: int = 100,
    ) -> dict[str, Any]:
        host_filters = ["state != 0", "scheduled_downtime_depth > 0"]
        service_filters = ["state != 0", "scheduled_downtime_depth > 0"]
        if host:
            safe_host = self.client.safe_value(host)
            host_filters.append(f"name = {safe_host}")
            service_filters.append(f"host_name = {safe_host}")
        bounded_limit = self._bounded_limit(limit)
        host_rows, service_rows = await asyncio.gather(
            self.client.query(
                "hosts",
                HOST_PROBLEM_COLUMNS,
                host_filters,
                limit=bounded_limit,
                order_by=["last_state_change desc"],
            ),
            self.client.query(
                "services",
                SERVICE_PROBLEM_COLUMNS,
                service_filters,
                limit=bounded_limit,
                order_by=["last_state_change desc"],
            ),
        )
        return {
            "hosts": self._decorate(host_rows, kind="host"),
            "services": self._decorate(service_rows, kind="service"),
        }

    # Group problems.
    async def group_problems(
        self,
        group: str,
        *,
        group_kind: Literal["host", "service"] = "host",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        safe_group = self.client.safe_value(group)
        group_column = "host_groups" if group_kind == "host" else "groups"
        rows = await self.client.query(
            "services",
            SERVICE_PROBLEM_COLUMNS,
            ["state != 0", f"{group_column} >= {safe_group}"],
            limit=self._bounded_limit(limit),
            order_by=["state desc", "last_state_change desc"],
        )
        return self._decorate(rows, kind="service")

    # Find monitored objects.
    async def find_monitored_objects(
        self,
        query: str,
        *,
        limit: int = 20,
    ) -> dict[str, Any]:
        search = query.strip()
        if len(search) < 2:
            raise ValueError("Search text must contain at least two characters")
        pattern = self.client.safe_regex(search)
        bounded_limit = max(1, min(int(limit), 50))
        hosts, services = await asyncio.gather(
            self.client.query(
                "hosts",
                ["name", "alias", "address", "state", "groups"],
                [f"name ~~ {pattern}", f"alias ~~ {pattern}"],
                filter_or=2,
                limit=bounded_limit,
                order_by=["name"],
            ),
            self.client.query(
                "services",
                [
                    "host_name", "description", "state", "groups",
                    "plugin_output", "check_command",
                ],
                [
                    f"host_name ~~ {pattern}",
                    f"description ~~ {pattern}",
                    f"plugin_output ~~ {pattern}",
                    f"check_command ~~ {pattern}",
                ],
                filter_or=4,
                limit=bounded_limit,
                order_by=["host_name", "description"],
            ),
        )
        return {
            "query": search,
            "hosts": self._decorate(hosts, kind="host"),
            "services": self._decorate(services, kind="service"),
            "coverage": {
                "complete": len(hosts) < bounded_limit and len(services) < bounded_limit,
                "limit_per_kind": bounded_limit,
            },
        }

    # Produce host context for monitoring evidence.
    async def host_context(self, host: str) -> dict[str, Any]:
        safe_host = self.client.safe_value(host)
        hosts = await self.client.query(
            "hosts",
            HOST_PROBLEM_COLUMNS,
            [f"name = {safe_host}"],
            limit=1,
        )
        if not hosts:
            return {"host": host, "found": False}
        services = await self.client.query(
            "services",
            HOST_CONTEXT_SERVICE_COLUMNS,
            [f"host_name = {safe_host}"],
            limit=251,
            order_by=["state desc", "description"],
        )
        children = await self.client.query(
            "hosts",
            HOST_PROBLEM_COLUMNS,
            [f"parents >= {safe_host}"],
            limit=100,
            order_by=["name"],
        )
        return {
            "found": True,
            "host": self._decorate(hosts, kind="host")[0],
            "services": self._decorate(services[:250], kind="service"),
            "services_truncated": len(services) > 250,
            "children": self._decorate(children, kind="host"),
        }

    # Produce service context for monitoring evidence.
    async def service_context(self, host: str, service: str) -> dict[str, Any]:
        safe_host = self.client.safe_value(host)
        safe_service = self.client.safe_value(service)
        rows = await self.client.query(
            "services",
            [
                "host_name",
                "description",
                "state",
                "state_type",
                "plugin_output",
                "long_plugin_output",
                "perf_data",
                "check_command",
                "last_check",
                "last_state_change",
                "groups",
                "acknowledged",
                "scheduled_downtime_depth",
                "notifications_enabled",
                "is_flapping",
                "current_attempt",
                "max_check_attempts",
            ],
            [f"host_name = {safe_host}", f"description = {safe_service}"],
            limit=1,
        )
        return {
            "found": bool(rows),
            "service": (self._decorate(rows, kind="service")[0] if rows else None),
        }

    # Produce bounded limit for monitoring evidence.
    @staticmethod
    def _bounded_limit(limit: int) -> int:
        return max(1, min(int(limit), 250))

    # Produce decorate for monitoring evidence.
    @staticmethod
    def _decorate(
        rows: list[dict[str, Any]],
        *,
        kind: Literal["host", "service"],
    ) -> list[dict[str, Any]]:
        now = int(time.time())
        state_names = HOST_STATES if kind == "host" else SERVICE_STATES
        decorated: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["state_name"] = state_names.get(
                    int(item.get("state", -1)),
                    "UNKNOWN_STATE",
                )
            except (TypeError, ValueError):
                item["state_name"] = "UNKNOWN_STATE"
            for source, target in (
                ("last_state_change", "state_age_seconds"),
                ("last_check", "last_check_age_seconds"),
            ):
                try:
                    timestamp = int(item.get(source, 0))
                except (TypeError, ValueError):
                    timestamp = 0
                item[target] = max(0, now - timestamp) if timestamp > 0 else None
            decorated.append(item)
        return decorated
