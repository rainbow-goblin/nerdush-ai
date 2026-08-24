import asyncio

from nerdush.checkmk.topology import TopologyService


class FakeLivestatus:
    def __init__(self) -> None:
        self.queries = []

    @staticmethod
    def safe_value(value: str) -> str:
        return value

    @staticmethod
    def safe_regex(value: str) -> str:
        return value

    async def stats(self, table, expressions, filters=None):
        if table == "hosts":
            return {"up": 5, "down": 1, "unreachable": 0, "pending": 0}
        return {"ok": 40, "warn": 2, "crit": 1, "unknown": 0}

    async def query(
        self,
        table,
        columns,
        filters=None,
        *,
        filter_or=None,
        limit=None,
        order_by=None,
    ):
        self.queries.append(
            {
                "table": table,
                "columns": columns,
                "filters": filters or [],
                "filter_or": filter_or,
                "limit": limit,
                "order_by": order_by,
            }
        )
        return [
            {
                "host_name": "node2",
                "description": "Memory",
                "state": 2,
                "last_state_change": 1,
                "last_check": 1,
            }
        ]


def test_critical_services_default_to_actionable_problems() -> None:
    client = FakeLivestatus()
    topology = TopologyService(client)

    rows = asyncio.run(topology.critical_services(host="node2", limit=500))

    query = client.queries[0]
    assert query["filters"] == [
        "state = 2",
        "host_name = node2",
        "state_type = 1",
        "acknowledged = 0",
        "scheduled_downtime_depth = 0",
    ]
    assert query["limit"] == 250
    assert rows[0]["state_name"] == "CRIT"
    assert rows[0]["state_age_seconds"] is not None


def test_monitoring_summary_adds_problem_totals() -> None:
    topology = TopologyService(FakeLivestatus())

    summary = asyncio.run(topology.monitoring_summary())

    assert summary["hosts"]["problem"] == 1
    assert summary["services"]["problem"] == 3
