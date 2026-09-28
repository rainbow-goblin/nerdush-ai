import asyncio
from types import SimpleNamespace

import pytest
from nerdush.agent.resilience import (
    RequestDeadlineExceeded,
    classify_failure,
    deadline_failure_answer,
    request_deadline_scope,
    retry_async,
)
from nerdush.agent.service import AgentService
from nerdush.config import DeadlineSettings, ResilienceSettings, RetrySettings
from nerdush.observability import RequestTimingRegistry
from nerdush.tool_runtime import remember_entry, tool_request_scope


class ProviderUnavailableError(RuntimeError):
    pass


# Regression case: failure classifier is strict.
def test_failure_classifier_is_strict() -> None:
    assert classify_failure(ConnectionError(), component="tool").retryable is True
    assert classify_failure(TimeoutError(), component="provider").retryable is True
    assert (
        classify_failure(ProviderUnavailableError(), component="provider").retryable
        is True
    )
    assert classify_failure(RuntimeError(), component="provider").retryable is False
    assert (
        classify_failure(
            RuntimeError("OpenSSH NETCONF timed out after 30s"),
            component="tool",
        ).retryable
        is True
    )
    assert classify_failure(ValueError(), component="tool").retryable is False


# Regression case: retry async retries transient failure only.
def test_retry_async_retries_transient_failure_only() -> None:
    calls = 0

    # Set up the test scenario for operation.
    async def operation() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("temporary")
        return "ok"

    result = asyncio.run(
        retry_async(
            operation,
            operation_name="tool.get_host_context",
            component="tool",
            max_attempts=2,
            initial_delay_seconds=0,
            max_delay_seconds=0,
            jitter=False,
        )
    )

    assert result == "ok"
    assert calls == 2


# Regression case: retry is suppressed after completion is observed.
def test_retry_is_suppressed_after_completion_is_observed() -> None:
    calls = 0
    completed = False

    # Set up the test scenario for operation.
    async def operation() -> None:
        nonlocal calls, completed
        calls += 1
        completed = True
        raise ConnectionError("response lost after completion")

    with pytest.raises(ConnectionError):
        asyncio.run(
            retry_async(
                operation,
                operation_name="tool.get_host_context",
                component="tool",
                max_attempts=3,
                initial_delay_seconds=0,
                max_delay_seconds=0,
                completion_check=lambda: completed,
                jitter=False,
            )
        )

    assert calls == 1


# Regression case: request deadline caps retry backoff.
def test_request_deadline_caps_retry_backoff() -> None:
    # Set up the test scenario for operation.
    async def operation() -> None:
        raise ConnectionError("temporary")

    # Set up the test scenario for exercise.
    async def exercise() -> None:
        with request_deadline_scope(0.01), pytest.raises(
            RequestDeadlineExceeded
        ):
            await retry_async(
                operation,
                operation_name="provider.primary",
                component="provider",
                max_attempts=2,
                initial_delay_seconds=1,
                max_delay_seconds=1,
                jitter=False,
            )

    asyncio.run(exercise())


# Set up the test scenario for observed service.
def _observed_service(
    *,
    node_timeout: float,
    node_attempts: int = 1,
) -> AgentService:
    service = AgentService.__new__(AgentService)
    service.resilience = ResilienceSettings(
        deadlines=DeadlineSettings(
            request_timeout_seconds=30,
            default_node_timeout_seconds=node_timeout,
            node_timeout_seconds={"load_context": node_timeout},
            persistence_warning_seconds=1,
        ),
        retries=RetrySettings(
            node_max_attempts=node_attempts,
            provider_max_attempts=1,
            tool_max_attempts=1,
            initial_delay_seconds=0,
            max_delay_seconds=0,
            jitter=False,
            retryable_nodes=("load_context",),
        ),
    )
    service.request_timings = RequestTimingRegistry()
    service.request_timings.start("request-1", "thread-1")
    return service


# Regression case: observed read node retries without restarting graph.
def test_observed_read_node_retries_without_restarting_graph() -> None:
    service = _observed_service(node_timeout=1, node_attempts=2)
    calls = 0

    # Set up the test scenario for handler.
    async def handler(_state):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("redis read interrupted")
        return {"context": {}}

    observed = service._observed_node("load_context", handler)
    result = asyncio.run(observed({"request_id": "request-1"}))

    assert result == {"context": {}}
    assert calls == 2


# Regression case: persistence is not cancelled by node timeout.
def test_persistence_is_not_cancelled_by_node_timeout() -> None:
    service = _observed_service(node_timeout=0.001)
    completed = False

    # Persist the requested value.
    async def persist(_state):
        nonlocal completed
        await asyncio.sleep(0.02)
        completed = True
        return {"context": {}}

    observed = service._observed_node("persist", persist)
    result = asyncio.run(observed({"request_id": "request-1"}))

    assert completed is True
    assert result == {"context": {}}


# Regression case: non persistence node timeout has controlled exception.
def test_non_persistence_node_timeout_has_controlled_exception() -> None:
    service = _observed_service(node_timeout=0.01)

    # Set up the test scenario for blocked.
    async def blocked(_state):
        await asyncio.sleep(1)
        return {}

    observed = service._observed_node("load_context", blocked)
    with request_deadline_scope(1), pytest.raises(RequestDeadlineExceeded):
        asyncio.run(observed({"request_id": "request-1"}))


# Regression case: deadline failure answer preserves script.
def test_deadline_failure_answer_preserves_script() -> None:
    assert "request_deadline_exceeded" in deadline_failure_answer("hello")
    assert "Запрос превысил" in deadline_failure_answer("Проверь node3")
    assert "הבקשה" in deadline_failure_answer("בדוק את node3")


# Regression case: resilience defaults are bounded and allow listed.
def test_resilience_defaults_are_bounded_and_allow_listed() -> None:
    settings = ResilienceSettings()

    assert settings.deadlines.request_timeout_seconds == 900
    assert settings.retries.provider_max_attempts == 2
    assert "collect_evidence" in settings.retries.retryable_nodes
    assert "get_host_context" in settings.retries.retryable_tools
    assert "consult_model" not in settings.retries.retryable_tools


# Regression case: runtime tool retry does not repeat completed evidence.
def test_runtime_tool_retry_does_not_repeat_completed_evidence() -> None:
    calls = 0

    # Invoke the requested value.
    async def invoke(arguments):
        nonlocal calls
        calls += 1
        remember_entry(
            name="get_host_context",
            arguments={"host": arguments["host"]},
            payload='{"found":true}',
            payload_chars=14,
            baseline_chars=14,
            encoding="json",
            visible_to_model=True,
        )
        raise ConnectionError("transport closed after response")

    service = AgentService.__new__(AgentService)
    service._tools_by_name = {
        "get_host_context": SimpleNamespace(ainvoke=invoke),
    }
    service.resilience = ResilienceSettings(
        retries=RetrySettings(
            tool_max_attempts=3,
            node_max_attempts=1,
            provider_max_attempts=1,
            initial_delay_seconds=0,
            max_delay_seconds=0,
            jitter=False,
        )
    )

    # Set up the test scenario for exercise.
    async def exercise() -> None:
        with tool_request_scope("request-1"), pytest.raises(ConnectionError):
            await service._invoke_retryable_tool(
                "get_host_context",
                {"host": "node3", "force_refresh": True},
                cache_arguments={"host": "node3"},
                origin="runtime-evidence",
            )

    asyncio.run(exercise())
    assert calls == 1


# Regression case: runtime tool retries retryable error envelope.
def test_runtime_tool_retries_retryable_error_envelope() -> None:
    calls = 0

    # Invoke the requested value.
    async def invoke(_arguments):
        nonlocal calls
        calls += 1
        if calls == 1:
            return (
                '{"error":"tool_execution_failed",'
                '"error_type":"ConnectionError","retryable":true}'
            )
        return '{"found":true}'

    service = AgentService.__new__(AgentService)
    service._tools_by_name = {
        "get_host_context": SimpleNamespace(ainvoke=invoke),
    }
    service.resilience = ResilienceSettings(
        retries=RetrySettings(
            tool_max_attempts=2,
            node_max_attempts=1,
            provider_max_attempts=1,
            initial_delay_seconds=0,
            max_delay_seconds=0,
            jitter=False,
        )
    )

    # Set up the test scenario for exercise.
    async def exercise() -> str:
        with tool_request_scope("request-1"):
            return await service._invoke_retryable_tool(
                "get_host_context",
                {"host": "node3", "force_refresh": True},
                cache_arguments={"host": "node3"},
                origin="runtime-evidence",
            )

    assert asyncio.run(exercise()) == '{"found":true}'
    assert calls == 2


# Regression case: deadline wait is controlled and thread locks are reclaimed.
def test_deadline_wait_is_controlled_and_thread_locks_are_reclaimed() -> None:
    service = AgentService.__new__(AgentService)
    service.resilience = SimpleNamespace(
        deadlines=SimpleNamespace(
            enabled=True,
            request_timeout_seconds=0.05,
            thread_lock_timeout_seconds=0.01,
        )
    )
    service.request_timings = RequestTimingRegistry()
    service._locks = {}
    service._lock_users = {}
    service._locks_guard = asyncio.Lock()

    # Set up the test scenario for exercise.
    async def exercise() -> str:
        entered = asyncio.Event()
        release = asyncio.Event()

        # Set up the test scenario for holder.
        async def holder() -> None:
            async with service._thread_execution_lock("thread-1"):
                entered.set()
                await release.wait()

        task = asyncio.create_task(holder())
        await entered.wait()
        answer = await service.respond(
            "thread-1",
            "Проверь node3",
            request_id="request-timeout",
        )
        release.set()
        await task
        return answer

    answer = asyncio.run(exercise())

    assert "request_deadline_exceeded" in answer
    assert service._locks == {}
    assert service._lock_users == {}
