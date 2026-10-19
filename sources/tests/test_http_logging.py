"""Verify real SDK request measurements using local transports only."""

import asyncio
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import SecretStr

from nerdush.config import ConnectionSettings, LLMDefaults, LLMLoggingSettings, ModelDefinition
from nerdush.models import ModelRegistry
from nerdush.observability.http_logging import (
    LLMHTTPMetricsCallback,
    instrument_chat_http_clients,
)
from nerdush.observability.llm_logging import (
    LLMTokenUsage,
    current_llm_usage,
    llm_request_context,
    model_call_context,
)


def _events(caplog, event):
    """Read only the transport events, excluding ordinary prompt diagnostics."""
    result = []
    for record in caplog.records:
        if record.name == "nerdush.llm" and record.getMessage().startswith("{"):
            decoded = json.loads(record.getMessage())
            if decoded.get("event") == event:
                result.append(decoded)
    return result


def _reply(index=1):
    """Return a minimal completed Responses result with provider usage details."""
    return {
        "id": f"resp_test_{index}", "object": "response", "created_at": 1790000000,
        "status": "completed", "model": "gpt-6-luna",
        "output": [{"id": f"msg_test_{index}", "type": "message", "role": "assistant",
                    "status": "completed", "content": [
                        {"type": "output_text", "text": "OK", "annotations": []}]}],
        "usage": {"input_tokens": 120, "output_tokens": 4, "total_tokens": 124,
                  "input_tokens_details": {"cached_tokens": 80, "cache_write_tokens": 20},
                  "output_tokens_details": {"reasoning_tokens": 0}},
    }


def _registry(*, enabled=True, metrics=True):
    """Build the production registry with a dummy key and no network calls."""
    return ModelRegistry(
        {"test": ConnectionSettings(driver="openai", api_key=SecretStr("test-only"),
                                    base_url="https://transport.invalid/v1")},
        {"test": ModelDefinition(capability="chat", model="gpt-6-luna", connections=["test"],
                                 options={"use_responses_api": True, "max_retries": 0})},
        LLMDefaults(), LLMLoggingSettings(enabled=enabled, http_metrics_enabled=metrics),
    )


@pytest.mark.asyncio
async def test_registry_measures_real_sdk_body_and_preserves_requests(caplog):
    captured = []

    async def handle(request):
        captured.append(request.content)
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client})
        assert model.root_async_client._client is client
        original_timeout, original_transport = client.timeout, client._transport
        tools = [{"type": "function", "name": "lookup", "description": "доступные поля",
                  "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
                  "strict": True}]
        with caplog.at_level("INFO", logger="nerdush.llm"), llm_request_context("wire-test"), \
                model_call_context(model_call_index=2, candidate_index=0, provider_attempt=1):
            response = await model.bind(tools=tools).ainvoke([
                SystemMessage(content="Схема не меняется"),
                HumanMessage(content="private body: password=do-not-log-this"),
            ])
            usage = current_llm_usage()
            # Shared SDK clients must not attribute unrelated later requests
            # to a completed model invocation.
            await client.post("https://transport.invalid/v1/responses", json={"input": "outside scope"})
            assert current_llm_usage()["http_requests"] == 1
        assert response.text == "OK"
        assert client.timeout is original_timeout and client._transport is original_transport

    request, = _events(caplog, "llm_http_request")
    completed, = _events(caplog, "llm_http_response")
    assert request["http_body_bytes"] == len(captured[0])
    assert len(captured[0]) > len(captured[0].decode("utf-8"))
    assert request["http_body_sha256"] == hashlib.sha256(captured[0]).hexdigest()
    assert request["full_body_bytes"] == request["http_body_bytes"]
    assert request["continuation_mode"] == "full"
    assert request["sent_input_items"] == 2
    assert request["previous_response_id_present"] is False
    assert (request["request_id"], request["model_call_index"], request["provider_attempt"]) == (
        "wire-test", 2, 1)
    assert completed["http_request_id"] == request["http_request_id"]
    assert completed["status_code"] == 200 and completed["response_headers_ms"] >= 0
    assert json.loads(captured[0])["tools"] == tools
    assert "previous_response_id" not in json.loads(captured[0])
    assert "do-not-log-this" not in json.dumps([request, completed])
    assert "Схема" not in json.dumps([request, completed], ensure_ascii=False)
    assert usage["http_requests"] == usage["http_full_baseline_requests"] == 1
    assert usage["http_body_bytes"] == len(captured[0])
    assert usage["calls"] == 1 and usage["cached_prompt_tokens"] == 80
    assert usage["cache_write_measured_calls"] == 1 and usage["cache_write_prompt_tokens"] == 20


@pytest.mark.asyncio
async def test_manual_continuation_is_measured_without_inventing_full_baseline(caplog):
    captured = []

    async def handle(request):
        captured.append(request.content)
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client,
                                                "use_previous_response_id": True})
        with caplog.at_level("INFO", logger="nerdush.llm"), llm_request_context("delta-test"):
            first = await model.ainvoke([HumanMessage(content="old source")])
            await model.ainvoke([HumanMessage(content="old source"), first,
                                HumanMessage(content="new question")])
            usage = current_llm_usage()
    first, second = _events(caplog, "llm_http_request")
    assert first["continuation_mode"] == "full"
    assert second["continuation_mode"] == "previous_response"
    assert second["previous_response_id_present"] is True
    assert second["sent_input_items"] == 1
    assert second["full_body_bytes"] is None
    assert second["full_body_basis"] == "unavailable"
    assert second["previous_response_id_sha256"] == hashlib.sha256(b"resp_test_1").hexdigest()
    assert "resp_test_1" not in json.dumps(second)
    assert usage["http_requests"] == 2 and usage["http_continuation_requests"] == 1
    assert usage["http_full_baseline_requests"] == 1
    assert usage["http_body_bytes"] == sum(map(len, captured))


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,metrics", [(False, True), (True, False)])
async def test_disabled_metrics_do_not_emit_or_count(caplog, enabled, metrics):
    async def handle(request):
        return httpx.Response(200, json=_reply())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry(enabled=enabled, metrics=metrics).chat(
            "test", options={"http_async_client": client})
        with caplog.at_level("INFO", logger="nerdush.llm"), llm_request_context("disabled"):
            await model.ainvoke("hello")
            assert current_llm_usage()["http_requests"] == 0
    assert not _events(caplog, "llm_http_request")


@pytest.mark.asyncio
async def test_shared_client_hooks_are_idempotent_and_profiles_are_task_local(caplog):
    async def handle(request):
        await asyncio.sleep(0)
        return httpx.Response(200, json=_reply())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        registry = _registry()
        a = registry.chat("test", options={"http_async_client": client}, log_profile="a")
        b = registry.chat("test", options={"http_async_client": client}, log_profile="b")
        assert instrument_chat_http_clients(a) and instrument_chat_http_clients(b)
        from nerdush.models.response_continuation import instrument_response_continuation_clients

        assert instrument_response_continuation_clients(a) and instrument_response_continuation_clients(b)
        # One continuation hook precedes one measurement hook; rebuilding a
        # profile on the same SDK client must not add either hook twice.
        assert len(client.event_hooks["request"]) == 2
        assert len(client.event_hooks["response"]) == 1

        async def call(model, request_id):
            with llm_request_context(request_id):
                await model.ainvoke("private")
                return current_llm_usage()["http_requests"]

        with caplog.at_level("INFO", logger="nerdush.llm"):
            assert await asyncio.gather(call(a, "scope-a"), call(b, "scope-b")) == [1, 1]
    assert {(x["request_id"], x["profile"]) for x in _events(caplog, "llm_http_request")} == {
        ("scope-a", "a"), ("scope-b", "b")}


def test_sync_client_hooks_preserve_streams_and_handle_unknown_bodies(caplog):
    callback = LLMHTTPMetricsCallback(profile="sync", provider="openai", model="test")
    run_id = uuid4()

    def handle(request):
        return httpx.Response(200, stream=httpx.ByteStream(b"streamed response"))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        model = SimpleNamespace(root_client=SimpleNamespace(_client=client))
        assert instrument_chat_http_clients(model)
        with caplog.at_level("INFO", logger="nerdush.llm"), llm_request_context("sync"):
            callback.on_chat_model_start({}, [], run_id=run_id)
            with client.stream("POST", "https://test.invalid/v1/responses",
                               content=iter([b'{"input":', b'"x"}'])) as response:
                assert not response.is_stream_consumed
                assert response.read() == b"streamed response"
            callback.on_llm_end(None, run_id=run_id)
            assert current_llm_usage()["http_measured_requests"] == 0
            # A non-model request and a request outside the callback scope are ignored.
            client.post("https://test.invalid/v1/responses", json={"input": "ignored"})
    event, = _events(caplog, "llm_http_request")
    assert event["http_body_bytes"] is None and event["continuation_mode"] == "unmeasured"


@pytest.mark.asyncio
async def test_sdk_retries_are_counted_as_http_attempts_not_extra_model_calls(caplog):
    captured = []

    async def handle(request):
        captured.append(request.content)
        if len(captured) == 1:
            return httpx.Response(503, headers={"retry-after": "0.001"},
                                  json={"error": {"message": "temporary", "type": "server_error"}})
        return httpx.Response(200, json=_reply())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client, "max_retries": 1})
        with caplog.at_level("INFO", logger="nerdush.llm"), llm_request_context("retry"):
            assert (await model.ainvoke("hello")).text == "OK"
            usage = current_llm_usage()
    assert [x["http_attempt"] for x in _events(caplog, "llm_http_request")] == [1, 2]
    assert [x["status_code"] for x in _events(caplog, "llm_http_response")] == [503, 200]
    assert usage["http_requests"] == 2 and usage["calls"] == 1
    assert usage["http_body_bytes"] == sum(map(len, captured))


@pytest.mark.asyncio
async def test_measurement_failure_does_not_fail_a_model_call(monkeypatch):
    import nerdush.observability.http_logging as metrics

    def unavailable(*args, **kwargs):
        raise RuntimeError("logging unavailable")

    async def handle(request):
        return httpx.Response(200, json=_reply())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client})
        monkeypatch.setattr(metrics, "_emit", lambda *args: None)
        # Fail inside measurement rather than the transport or the model.
        monkeypatch.setattr(metrics, "record_llm_http_request", unavailable)
        with llm_request_context("logging-failed"):
            assert (await model.ainvoke("hello")).text == "OK"


def test_usage_distinguishes_unknown_cache_write_from_measured_zero():
    usage = LLMTokenUsage()
    usage.add({"input_tokens": 10, "output_tokens": 1,
               "input_tokens_details": {"cached_tokens": 4, "cache_write_tokens": 0}})
    assert usage.as_dict()["last_cache_write_prompt_tokens"] == 0
    assert usage.cache_write_measured_calls == 1 and usage.cached_prompt_tokens == 4
    usage.add({"input_tokens": 10, "output_tokens": 1})
    assert usage.as_dict()["last_cache_write_prompt_tokens"] is None
    assert usage.cache_write_measured_calls == 1
    usage.add({"input_tokens": 10, "output_tokens": 1,
               "input_tokens_details": {"cache_write_tokens": None}})
    assert usage.as_dict()["last_cache_write_prompt_tokens"] is None
    assert usage.cache_write_measured_calls == 1
