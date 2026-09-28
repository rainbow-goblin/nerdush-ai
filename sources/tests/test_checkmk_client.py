import asyncio

from nerdush.checkmk.client import LivestatusClient


class CapturingClient(LivestatusClient):
    # Initialize CapturingClient from the supplied settings and collaborators.
    def __init__(self, response):
        super().__init__("/unused", timeout_seconds=2.5)
        self.response = response
        self.lines = []

    # Set up the test scenario for request.
    async def _request(self, lines):
        self.lines = lines
        return self.response


# Regression case: query builds bounded read only lql.
def test_query_builds_bounded_read_only_lql() -> None:
    client = CapturingClient([["node2", 2]])

    rows = asyncio.run(
        client.query(
            "services",
            ["host_name", "state"],
            ["host_name ~~ node", "description ~~ node"],
            filter_or=2,
            limit=20,
            order_by=["host_name", "state desc"],
        )
    )

    assert rows == [{"host_name": "node2", "state": 2}]
    assert client.lines[0] == "GET services"
    assert "Or: 2" in client.lines
    assert "Limit: 20" in client.lines
    assert "Timelimit: 3" in client.lines
    assert all(not line.startswith("COMMAND") for line in client.lines)


# Regression case: stats maps names to values.
def test_stats_maps_names_to_values() -> None:
    client = CapturingClient([[10, 2, 1]])

    result = asyncio.run(
        client.stats(
            "services",
            {
                "ok": "state = 0",
                "warn": "state = 1",
                "crit": "state = 2",
            },
        )
    )

    assert result == {"ok": 10, "warn": 2, "crit": 1}
    assert "Stats: state = 2" in client.lines


# Regression case: filter value rejects header injection.
def test_filter_value_rejects_header_injection() -> None:
    try:
        LivestatusClient.safe_value("node1\nCommand: STOP_EXECUTING_SVC_CHECKS")
    except ValueError:
        pass
    else:
        raise AssertionError("newline injection must be rejected")


# Regression case: queries obey concurrency limit.
def test_queries_obey_concurrency_limit() -> None:
    class BlockingClient(LivestatusClient):
        # Initialize BlockingClient from the supplied settings and collaborators.
        def __init__(self) -> None:
            super().__init__("/unused", max_concurrent_queries=2)
            self.running = 0
            self.high_watermark = 0

        # Set up the test scenario for request.
        async def _request(self, lines):
            self.running += 1
            self.high_watermark = max(self.high_watermark, self.running)
            await asyncio.sleep(0.01)
            self.running -= 1
            return [["node"]]

    # Run queries.
    async def run_queries() -> int:
        client = BlockingClient()
        await asyncio.gather(
            *(client.query("hosts", ["name"]) for _ in range(6))
        )
        return client.high_watermark

    assert asyncio.run(run_queries()) == 2
