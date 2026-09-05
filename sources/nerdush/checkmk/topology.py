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

    async def problem_services(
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
        return self._decorate(rows, kind="service")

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
                ["host_name", "description", "state", "groups"],
                [
                    f"host_name ~~ {pattern}",
                    f"description ~~ {pattern}",
                ],
                filter_or=2,
                limit=bounded_limit,
                order_by=["host_name", "description"],
            ),
        )
        return {
            "query": search,
            "hosts": self._decorate(hosts, kind="host"),
            "services": self._decorate(services, kind="service"),
        }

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
            "service": (
                self._decorate(rows, kind="service")[0] if rows else None
            ),
        }

    @staticmethod
    def _bounded_limit(limit: int) -> int:
        return max(1, min(int(limit), 250))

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
