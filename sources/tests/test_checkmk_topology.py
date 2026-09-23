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


def test_service_discovery_searches_all_states_and_check_output() -> None:
    client = FakeLivestatus()
    topology = TopologyService(client)

    result = asyncio.run(topology.find_monitored_objects("NFS"))

    service_query = next(query for query in client.queries if query["table"] == "services")
    assert service_query["filters"] == [
        "host_name ~~ NFS", "description ~~ NFS", "plugin_output ~~ NFS",
        "check_command ~~ NFS",
    ]
    assert service_query["filter_or"] == 4
    assert "state != 0" not in service_query["filters"]
    assert result["coverage"]["complete"] is True


def test_group_hosts_by_problem_service_uses_closed_selector_query() -> None:
    client = FakeLivestatus()
    topology = TopologyService(client)

    result = asyncio.run(
        topology.group_hosts_by_monitoring_selector("monitoring.problem_service")
    )

    assert result["selector"] == "monitoring.problem_service"
    assert result["coverage"]["complete"] is True
    assert result["groups"] == [
        {
            "value": "Memory",
            "host_objects": 0,
            "service_objects": 1,
            "host_count": 1,
            "hosts": ["node2"],
        }
    ]
    assert client.queries[0]["filters"] == ["state != 0"]


def test_group_hosts_rejects_unknown_selector_without_querying_livestatus() -> None:
    client = FakeLivestatus()
    topology = TopologyService(client)

    result = asyncio.run(topology.group_hosts_by_monitoring_selector("os.family"))

    assert result["error"] == "unsupported_monitoring_selector"
    assert client.queries == []
