"""A fleet list must stay short while detailed facts remain retrievable."""

import asyncio

from nerdush.config import TopologySettings
from nerdush.config import ConversationSegmentSettings
from nerdush.context_budget import calculate_input_budget
from nerdush.agent.budget_middleware import ModelInputBudgetMiddleware
from nerdush.topology.repository import TopologyRepository


# Regression case: host ip summary and complete details pagination.
def test_host_ip_summary_and_complete_details_pagination() -> None:
    repo = TopologyRepository(None, TopologySettings(inventory_details_page_hosts=3))
    graph = {
        "nodes": [
            {
                "id": f"host:{number}",
                "name": f"server-{number}",
                "type": "host",
                "attributes": {
                    "address": f"192.0.2.{number}",
                    "identity": {"verified_ips": [f"192.0.2.{number}"]},
                },
            }
            for number in range(1, 8)
        ],
        "edges": [],
    }

    # Retrieve graph.
    async def get_graph():
        return graph

    # Set up the test scenario for hardware document.
    async def hardware_document(_node_id):
        return None

    repo.get_graph = get_graph
    repo._hardware_document = hardware_document

    # Check the requested value.
    async def check() -> None:
        summary = await repo.get_network_inventory(
            fields="address,addresses", limit=500, view="summary"
        )
        assert summary["coverage"]["complete"] is True
        assert summary["available_hosts"] == 7
        assert [row["canonical_host"] for row in summary["hosts"]] == [
            f"server-{number}" for number in range(1, 8)
        ]
        assert all(
            row["primary_ip"] == f"192.0.2.{number}"
            and row["addresses"] == [f"192.0.2.{number}"]
            for number, row in enumerate(summary["hosts"], start=1)
        )

        offset = 0
        seen = []
        while True:
            page = await repo.get_network_inventory(
                view="details", limit=500, offset=offset
            )
            assert page["count"] <= 3
            seen.extend(row["host"]["name"] for row in page["hosts"])
            if page["next_offset"] is None:
                assert page["coverage"]["complete"] is True
                break
            assert page["coverage"]["complete"] is False
            offset = page["next_offset"]
        assert seen == [f"server-{number}" for number in range(1, 8)]

    asyncio.run(check())


# Regression case: large provider window does not raise the per call input budget.
def test_large_provider_window_does_not_raise_the_per_call_input_budget() -> None:
    settings = ConversationSegmentSettings(
        context_length=131_072,
        model_call_context_cap_tokens=196_608,
        max_model_tool_result_tokens=16_384,
        prefetch_model_budget_tokens=16_384,
    )
    guard = ModelInputBudgetMiddleware(settings, [], context_length=1_000_000)
    plan = calculate_input_budget(
        settings, system_prompt="", tools=[], model_context_length=1_000_000
    )
    assert guard.context_length == plan.model_context_length == 196_608
    assert settings.max_model_tool_result_tokens > settings.tool_result_reserve_tokens
    assert settings.prefetch_model_budget_tokens == 16_384
