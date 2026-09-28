from __future__ import annotations

import asyncio

from nerdush.checkmk.topology import TopologyService


class _Client:
    # Initialize _Client from the supplied settings and collaborators.
    def __init__(self) -> None:
        self.calls: list[dict] = []

    # Set up the test scenario for safe value.
    @staticmethod
    def safe_value(value: str) -> str:
        return value

    # Set up the test scenario for query.
    async def query(
        self,
        table: str,
        columns: list[str],
        filters: list[str],
        *,
        limit: int,
        order_by: list[str],
    ) -> list[dict]:
        self.calls.append(
            {
                "table": table,
                "columns": columns,
                "filters": filters,
                "limit": limit,
                "order_by": order_by,
            }
        )
        rows = [
            {"host_name": "warn-host", "description": "disk", "state": 1},
            {"host_name": "crit-host", "description": "memory", "state": 2},
        ]
        if "state = 1" in filters:
            return [rows[0]]
        if "state = 2" in filters:
            return [rows[1]]
        return rows


# Regression case: problem services filters one requested state at source.
def test_problem_services_filters_one_requested_state_at_source() -> None:
    client = _Client()
    topology = TopologyService(client)

    result = asyncio.run(topology.problem_services(states=["CRIT"]))

    assert client.calls[0]["filters"] == ["state = 2"]
    assert [item["state_name"] for item in result] == ["CRIT"]


# Regression case: problem services keeps or semantics for multiple states.
def test_problem_services_keeps_or_semantics_for_multiple_states() -> None:
    client = _Client()
    topology = TopologyService(client)

    result = asyncio.run(topology.problem_services(states="WARN,CRIT"))

    assert client.calls[0]["filters"] == ["state != 0"]
    assert [item["state_name"] for item in result] == ["WARN", "CRIT"]
