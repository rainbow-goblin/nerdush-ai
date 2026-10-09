"""TTL policy, immutable evidence and actual repeated infrastructure calls."""

import asyncio
import json
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from nerdush.agent.infrastructure_tool import register_infrastructure_tool
from nerdush.agent.tool_execution import execute_tool
from nerdush.agent.topology2_tool import graph_scope
from nerdush.config import ToolCacheSettings, ToolLoggingSettings
from nerdush.data_integrity import DataIntegrityError, assert_payload_hash
from nerdush.tool_runtime import lookup_entry, tool_request_scope

from test_cypher import service as service
from test_topology2_query import environment as environment
from test_infrastructure_engine import settings as settings


@pytest.mark.parametrize(
    "policy,expected",
    [
        ({}, (True, 120)),
        ({"enabled": False}, (False, 120)),
        ({"live_freshness_seconds": 17}, (True, 17)),
        ({"tools": {"sample": {"ttl_seconds": 30}}}, (True, 30)),
        ({"tools": {"sample": {"enabled": False}}}, (False, 120)),
        ({"tools": {"sample": {"ttl_seconds": 0}}}, (False, 0)),
        (
            {
                "enabled": False,
                "tools": {"sample": {"enabled": True, "ttl_seconds": 30}},
            },
            (False, 30),
        ),
    ],
)
def test_global_and_tool_policy(policy, expected):
    assert ToolCacheSettings.model_validate(policy).resolve("sample", None) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_reacquisition_keeps_each_payload_and_hash(enabled):
    policy = ToolCacheSettings(enabled=enabled)
    count = 0

    async def operation():
        nonlocal count
        count += 1
        return {"value": count}

    with tool_request_scope(
        "reacquire", tool_cache=policy, max_identical_model_tool_calls=6
    ) as state:
        first = await execute_tool(
            "sample", {}, operation, ToolLoggingSettings(enabled=False), "json"
        )
        original = lookup_entry("sample", {})
        if enabled:
            original.fetched_monotonic -= 121
        second = await execute_tool(
            "sample", {}, operation, ToolLoggingSettings(enabled=False), "json"
        )
        current = lookup_entry("sample", {})
        assert json.loads(first) == {"value": 1} and json.loads(second) == {"value": 2}
        assert current.evidence_id != original.evidence_id
        assert any(entry is original for entry in state.entries.values())
        assert_payload_hash(first, original.payload_hash)
        assert_payload_hash(second, current.payload_hash)


@pytest.mark.asyncio
async def test_expiry_renews_ttl_even_for_identical_bytes():
    operation = AsyncMock(return_value={"value": 1})
    with tool_request_scope("same-bytes", max_identical_model_tool_calls=6) as state:
        first = await execute_tool(
            "sample", {}, operation, ToolLoggingSettings(enabled=False), "json"
        )
        original = lookup_entry("sample", {})
        original.fetched_monotonic -= 121
        second = await execute_tool(
            "sample", {}, operation, ToolLoggingSettings(enabled=False), "json"
        )
        current = lookup_entry("sample", {})
        assert first == second and original.evidence_id != current.evidence_id
        await execute_tool(
            "sample", {}, operation, ToolLoggingSettings(enabled=False), "json"
        )
        assert operation.await_count == 2 and state.calls[-1].cache_hit


@pytest.mark.asyncio
async def test_failed_result_is_retried_and_corrupted_cache_is_rejected():
    operation = AsyncMock(
        side_effect=[
            {"execution_status": "failed", "rows": []},
            {"rows": [{"value": 1}]},
        ]
    )
    with tool_request_scope("failure-recovery", max_identical_model_tool_calls=6):
        await execute_tool(
            "sample", {}, operation, ToolLoggingSettings(enabled=False), "json"
        )
        assert lookup_entry("sample", {}).status == "error"
        await execute_tool(
            "sample", {}, operation, ToolLoggingSettings(enabled=False), "json"
        )
        assert operation.await_count == 2
        lookup_entry("sample", {}).payload = '{"rows":[]}'
        with pytest.raises(DataIntegrityError, match="payload hash mismatch"):
            await execute_tool(
                "sample", {}, operation, ToolLoggingSettings(enabled=False), "json"
            )


@pytest.mark.asyncio
async def test_concurrent_identical_calls_acquire_once():
    started, proceed = asyncio.Event(), asyncio.Event()

    async def acquire():
        started.set()
        await proceed.wait()
        return {"rows": [{"value": 1}]}

    operation = AsyncMock(side_effect=acquire)

    async def call():
        return await execute_tool(
            "sample",
            {},
            operation,
            ToolLoggingSettings(enabled=False),
            "json",
            cache_return_reference=False,
        )

    with tool_request_scope("parallel", max_identical_model_tool_calls=6):
        first = asyncio.create_task(call())
        await started.wait()
        second = asyncio.create_task(call())
        proceed.set()
        results = await asyncio.gather(first, second)
        assert results[0] == results[1] and operation.await_count == 1


@pytest.mark.asyncio
async def test_real_tool_repeats_replays_and_expires_without_changing_selection(
    service, settings
):
    service.query = AsyncMock(wraps=service.query)
    tool = register_infrastructure_tool(
        service,
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="json",
        standard=service.standard,
        declaration=service.declaration,
        tool_cache=settings.agent.tool_cache,
    )
    arguments = {
        "query": "MATCH (h:Host) RETURN h.name AS host,h.hardware.memory.usable_bytes AS ram ORDER BY toLower(host),host"
    }
    with tool_request_scope(
        "stable-selection",
        interface_standard=service.standard,
        max_identical_model_tool_calls=settings.agent.max_identical_model_tool_calls,
    ) as state:
        first_text = await tool.ainvoke(arguments)
        first = json.loads(first_text)
        original = next(iter(state.entries.values()))
        original.fetched_monotonic -= 29
        assert await tool.ainvoke(arguments) == first_text
        assert service.query.await_count == 1 and state.calls[-1].cache_hit
        original.fetched_monotonic -= 2
        refreshed = json.loads(await tool.ainvoke(arguments))
        assert service.query.await_count == 2 and not state.calls[-1].cache_hit
        assert refreshed["result_ref"] != first["result_ref"]
        left = service.result(first["result_ref"], scope=graph_scope())
        right = service.result(refreshed["result_ref"], scope=graph_scope())
        for key in ("rows", "columns", "coverage", "execution_status", "availability"):
            assert left[key] == right[key]
        assert any(entry is original for entry in state.entries.values())


@pytest.mark.asyncio
async def test_tool_disable_override_and_parameters_remain_effective(service, settings):
    policy = deepcopy(settings.agent.tool_cache)
    policy.tools["query_infrastructure"].enabled = False
    service.query = AsyncMock(wraps=service.query)
    tool = register_infrastructure_tool(
        service,
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="json",
        standard=service.standard,
        declaration=service.declaration,
        tool_cache=policy,
    )
    arguments = {
        "query": "MATCH (h:Host {name:$host}) RETURN h.name AS host",
        "parameters": {"host": "alpha"},
    }
    with tool_request_scope(
        "disabled-reuse",
        interface_standard=service.standard,
        max_identical_model_tool_calls=settings.agent.max_identical_model_tool_calls,
    ) as state:
        first = json.loads(await tool.ainvoke(arguments))
        second = json.loads(await tool.ainvoke(arguments))
        assert first["rows"] == second["rows"] == [{"host": "alpha"}]
        arguments["parameters"] = {"host": "beta"}
        assert json.loads(await tool.ainvoke(arguments))["rows"] == [{"host": "beta"}]
        assert service.query.await_count == 3 and len(state.entries) == 3


@pytest.mark.asyncio
async def test_cache_hit_precedes_duplicate_guard_and_budget_failure_has_own_hash():
    operation = AsyncMock(return_value={"value": 1})
    with tool_request_scope(
        "one-acquisition", max_identical_model_tool_calls=1
    ) as state:
        first = await execute_tool(
            "sample",
            {},
            operation,
            ToolLoggingSettings(enabled=False),
            "json",
            cache_return_reference=False,
        )
        original = lookup_entry("sample", {})
        assert (
            await execute_tool(
                "sample",
                {},
                operation,
                ToolLoggingSettings(enabled=False),
                "json",
                cache_return_reference=False,
            )
            == first
        )
        assert state.calls[-1].cache_hit and operation.await_count == 1
        original.fetched_monotonic -= 121
        failure = await execute_tool(
            "sample", {}, operation, ToolLoggingSettings(enabled=False), "json"
        )
        assert json.loads(failure)["error"] == "identical_model_tool_call_limit"
        assert operation.await_count == 1
        assert_payload_hash(failure, lookup_entry("sample", {}).payload_hash)
        assert_payload_hash(first, original.payload_hash)
        assert any(entry is original for entry in state.entries.values())


@pytest.mark.asyncio
async def test_force_refresh_keeps_old_evidence_and_requests_do_not_share_results():
    operation = AsyncMock(return_value={"value": 1})
    policy = ToolCacheSettings.model_validate(
        {"tools": {"sample": {"ttl_seconds": 30}}}
    )
    with tool_request_scope(
        "refresh", tool_cache=policy, max_identical_model_tool_calls=3
    ) as state:
        await execute_tool(
            "sample",
            {},
            operation,
            ToolLoggingSettings(enabled=False),
            "json",
            cache_freshness_seconds=1,
        )
        original = lookup_entry("sample", {})
        original.fetched_monotonic -= 2
        await execute_tool(
            "sample",
            {},
            operation,
            ToolLoggingSettings(enabled=False),
            "json",
            cache_freshness_seconds=1,
        )
        assert state.calls[-1].cache_hit  # configured TTL overrides caller default
        await execute_tool(
            "sample",
            {},
            operation,
            ToolLoggingSettings(enabled=False),
            "json",
            force_refresh=True,
        )
        assert operation.await_count == 2 and not state.calls[-1].cache_hit
        assert lookup_entry("sample", {}).evidence_id != original.evidence_id
        assert any(entry is original for entry in state.entries.values())
    with tool_request_scope("other-request", tool_cache=policy) as state:
        await execute_tool(
            "sample", {}, operation, ToolLoggingSettings(enabled=False), "json"
        )
        assert operation.await_count == 3 and not state.calls[-1].cache_hit
