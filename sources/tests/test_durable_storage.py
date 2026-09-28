"""What describes the machine must outlive one discovery generation."""

import asyncio
import json

import pytest
from nerdush.config import TopologySettings
from nerdush.topology.repository import TopologyRepository


class _Redis:
    # Initialize _Redis from the supplied settings and collaborators.
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.expirations: dict[str, int] = {}

    # Set the requested value.
    async def set(self, key, value, ex=None, nx=False):
        self.values[key] = value
        if ex is not None:
            self.expirations[key] = ex
        return True

    # Retrieve the requested value.
    async def get(self, key):
        return self.values.get(key)


# Set up the test scenario for repository.
def _repository() -> tuple[TopologyRepository, _Redis]:
    redis = _Redis()
    settings = TopologySettings(
        generation_ttl_seconds=1_209_600, durable_ttl_seconds=15_552_000
    )
    return TopologyRepository(redis, settings), redis


# Set up the test scenario for services.
def _services() -> dict[str, list[dict[str, object]]]:
    return {
        "node1": [
            {
                "host_name": "node1",
                "description": "zpool status",
                "state": 1,
                "plugin_output": "dpool16: unrecoverable error on one device",
            },
            {
                "host_name": "node1",
                "description": "Filesystem /",
                "state": 0,
                "plugin_output": "12.3% used",
            },
        ],
        "node2": [
            {
                "host_name": "node2",
                "description": "Filesystem /",
                "state": 0,
                "plugin_output": "44.0% used",
            },
        ],
    }


# Regression case: service states survive the run that observed them.
def test_service_states_survive_the_run_that_observed_them() -> None:
    # Set up the test scenario for scenario.
    async def scenario() -> None:
        repository, _ = _repository()
        await repository.save_host_services("gen1", _services())

        stored = await repository.get_host_services("node1")
        assert stored is not None
        assert stored["count"] == 2
        assert stored["by_state"] == {"1": 1, "0": 1}
        warning = next(
            item for item in stored["services"] if item["description"] == "zpool status"
        )
        assert "dpool16" in warning["plugin_output"]

    asyncio.run(scenario())


def test_current_service_states_outlive_the_generation() -> None:
    """A host silent for weeks keeps its last known state instead of vanishing."""

    # Set up the test scenario for scenario.
    async def scenario() -> None:
        repository, redis = _repository()
        await repository.save_host_services("gen1", _services())

        assert (
            redis.expirations[repository._key("services", "current", "node1")]
            == 15_552_000
        )
        assert (
            redis.expirations[
                repository._key("generation", "gen1", "services", "node1")
            ]
            == 1_209_600
        )

    asyncio.run(scenario())


# Regression case: service index lists every host with its state counts.
def test_service_index_lists_every_host_with_its_state_counts() -> None:
    # Set up the test scenario for scenario.
    async def scenario() -> None:
        repository, redis = _repository()
        await repository.save_host_services("gen1", _services())

        index = json.loads(
            redis.values[repository._key("services", "current", "index")]
        )
        assert [item["host"] for item in index] == ["node1", "node2"]
        assert index[0]["by_state"] == {"1": 1, "0": 1}

    asyncio.run(scenario())


# Regression case: unknown host returns nothing rather than an empty shape.
def test_unknown_host_returns_nothing_rather_than_an_empty_shape() -> None:
    # Set up the test scenario for scenario.
    async def scenario() -> None:
        repository, _ = _repository()
        assert await repository.get_host_services("absent") is None

    asyncio.run(scenario())


# Regression case: a generation is required.
def test_a_generation_is_required() -> None:
    # Set up the test scenario for scenario.
    async def scenario() -> None:
        repository, _ = _repository()
        with pytest.raises(ValueError):
            await repository.save_host_services("  ", _services())

    asyncio.run(scenario())
