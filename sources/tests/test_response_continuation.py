"""Exercise continuation through real SDK serialization and local transports."""

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from openai import BadRequestError, NotFoundError
from pydantic import SecretStr

from nerdush.agent.model_pipeline import ModelCallCandidate, ModelCallPipelineMiddleware
from nerdush.config import (
    ConnectionSettings, ConversationSegmentSettings, LLMDefaults, LLMLoggingSettings,
    ModelDefinition, ResponseContinuationSettings,
)
from nerdush.models import ModelRegistry
from nerdush.models.response_continuation import (
    CONTINUATION_METADATA, response_continuation_scope,
)
from nerdush.observability.llm_logging import (
    current_llm_usage, llm_request_context, model_call_context,
)


TOOLS = [{"type": "function", "name": "lookup", "description": "Schema неизменна",
          "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}]


def _registry(*, logging=True, metrics=True, responses=True,
              base_url="https://continuation.invalid/v1"):
    """Use production model construction with dummy credentials."""
    return ModelRegistry(
        {"test": ConnectionSettings(driver="openai", api_key=SecretStr("test-only"),
                                    base_url=base_url)},
        {"test": ModelDefinition(capability="chat", model="gpt-6-luna", connections=["test"],
                                 options={"use_responses_api": responses, "max_retries": 0})},
        LLMDefaults(), LLMLoggingSettings(enabled=logging, http_metrics_enabled=metrics),
    )


def _reply(index, *, owner="test", final=False, reasoning=False):
    """Return provider IDs, function calls and optional reasoning as real API items."""
    output = [{"id": f"msg_{owner}_{index}", "type": "message", "role": "assistant",
               "status": "completed", "content": [
                   {"type": "output_text", "text": "OK", "annotations": []}]}] if final else [
        {"id": f"fc_{owner}_{index}", "type": "function_call", "name": "lookup",
         "arguments": "{}", "call_id": f"call_{owner}_{index}", "status": "completed"}]
    if reasoning:
        output.insert(0, {"id": f"rs_{owner}_{index}", "type": "reasoning",
                          "summary": [{"type": "summary_text", "text": "Inspect the evidence."}]})
    return {"id": f"resp_{owner}_{index}", "object": "response", "created_at": 1790000000,
            "status": "completed", "model": "gpt-6-luna", "output": output,
            "usage": {"input_tokens": 100, "output_tokens": 8, "total_tokens": 108,
                      "input_tokens_details": {"cached_tokens": 80},
                      "output_tokens_details": {"reasoning_tokens": 0}}}


def _messages(owner="test"):
    """Keep a substantial immutable prefix so body reduction is observable."""
    return [SystemMessage(content="Topology schema: " + "field " * 1000),
            HumanMessage(content=f"Inspect {owner}")]


async def _invoke(model, messages, index):
    """Enter the same E0 call context used by the production middleware."""
    with model_call_context(model_call_index=index, candidate_index=0, provider_attempt=1):
        return await model.ainvoke(messages)


def _append(messages, response, *, content="verified result"):
    """Append the actual returned assistant message and its matching tool result."""
    messages.extend([response, ToolMessage(content=content, tool_call_id=response.tool_calls[0]["id"])])


@asynccontextmanager
async def _loopback_responses(reply_builder):
    """Read real TCP bodies, exercising the SDK's actual HTTP transport."""
    captured, failures, pending = [], [], set()

    async def serve(reader, writer):
        """Handle one length-delimited SDK request and close the connection."""
        task = asyncio.current_task()
        pending.add(task)
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            lines = head.decode("iso-8859-1").split("\r\n")
            assert lines[0] == "POST /v1/responses HTTP/1.1"
            headers = {key.lower(): value for line in lines[1:] if line
                       for key, value in [line.split(": ", 1)]}
            body = await asyncio.wait_for(reader.readexactly(int(headers["content-length"])), timeout=5)
            captured.append((body, headers))
            status, payload = reply_builder(len(captured), json.loads(body))
            content = json.dumps(payload).encode()
            writer.write((f"HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\n"
                          f"Content-Length: {len(content)}\r\nConnection: close\r\n"
                          "Retry-After: 0.001\r\n\r\n").encode() + content)
            await writer.drain()
        except Exception as exc:
            failures.append(exc)
        finally:
            writer.close()
            await writer.wait_closed()
            pending.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}/v1", captured
    finally:
        server.close()
        await server.wait_closed()
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), timeout=5)
        assert not failures, failures


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["httpx", "httpx2", "default_sdk"])
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_real_tcp_continuation_preserves_sdk_transport_family(family, asynchronous, monkeypatch):
    """Cover native/default clients as well as explicitly injected legacy HTTPX."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    prepared = []

    def observe(request):
        """Compare the cached hook body with bytes received by the TCP server."""
        prepared.append((request.content, dict(request.headers)))

    async def async_observe(request):
        """Use the same observer with the async SDK client's hook protocol."""
        observe(request)

    def respond(index, payload):
        """Return a real Responses item to continue the same tool lineage."""
        return 200, _reply(index)

    async with _loopback_responses(respond) as (base_url, captured):
        options = {"timeout": 5, "default_headers": {"x-test-owner": "unchanged"}}
        if family != "default_sdk":
            module = pytest.importorskip(family)
            client_type = module.AsyncClient if asynchronous else module.Client
            options["http_async_client" if asynchronous else "http_client"] = client_type(trust_env=False)
        base = _registry(base_url=base_url).chat("test", options=options)
        sync_client, async_client = base.root_client._client, base.root_async_client._client
        client = async_client if asynchronous else sync_client
        client.event_hooks["request"].append(async_observe if asynchronous else observe)
        transport, timeout = client._transport, client.timeout
        model = base.bind(tools=TOOLS)
        messages = _messages()

        def sync_question():
            """Run sync calls off the server's event loop, retaining scoped state."""
            with llm_request_context("tcp-sync"), response_continuation_scope(enabled=True):
                with model_call_context(model_call_index=1, candidate_index=0, provider_attempt=1):
                    first = model.invoke(messages)
                _append(messages, first, content="данные инструмента 🧪")
                with model_call_context(model_call_index=2, candidate_index=0, provider_attempt=1):
                    model.invoke(messages)
            with response_continuation_scope(enabled=True), \
                    model_call_context(model_call_index=1, candidate_index=0, provider_attempt=1):
                model.invoke(_messages("fresh"))

        try:
            if asynchronous:
                with llm_request_context("tcp-async"), response_continuation_scope(enabled=True):
                    first = await _invoke(model, messages, 1)
                    _append(messages, first, content="данные инструмента 🧪")
                    await _invoke(model, messages, 2)
                with response_continuation_scope(enabled=True):
                    await _invoke(model, _messages("fresh"), 1)
            else:
                await asyncio.to_thread(sync_question)
            assert base.root_client._client is sync_client
            assert base.root_async_client._client is async_client
            assert client._transport is transport and client.timeout == timeout
        finally:
            sync_client.close()
            await async_client.aclose()
    assert len(captured) == len(prepared) == 3
    assert captured == prepared
    decoded = [json.loads(body) for body, _ in captured]
    assert "previous_response_id" not in decoded[0]
    assert decoded[1]["previous_response_id"] == "resp_test_1"
    assert decoded[1]["input"] == [{"type": "function_call_output", "call_id": "call_test_1",
                                     "output": "данные инструмента 🧪"}]
    assert "previous_response_id" not in decoded[2]
    assert len(decoded[2]["input"]) == 2
    assert all(payload["tools"] == decoded[0]["tools"] for payload in decoded)
    for body, headers in captured:
        assert int(headers["content-length"]) == len(body)
        assert headers["authorization"] == "Bearer test-only"
        assert headers["x-test-owner"] == "unchanged"
        assert headers["content-type"] == "application/json"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "sdk_retry", "reference_rejected"])
async def test_native_sdk_tcp_graph_preserves_answer_and_bounded_replay(failure, monkeypatch):
    """Exercise named E0-style tool loops with the SDK's unmodified clients."""
    from langchain.agents import create_agent
    from langchain.agents.structured_output import ToolStrategy
    from langchain_core.tools import tool
    from pydantic import BaseModel

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    class FinalAnswer(BaseModel):
        """Require a structured answer after the single inventory acquisition."""

        text: str

    tool_calls = []

    @tool
    async def lookup() -> str:
        """Return one deterministic inventory, including non-ASCII evidence."""
        tool_calls.append("lookup")
        return "проверенный инвентарь 🧪: " + "row " * 500

    def respond(index, payload):
        """Model an SDK retry or an unavailable provider-side response record."""
        if index == 2 and failure == "sdk_retry":
            return 503, {"error": {"type": "server_error", "message": "retry later"}}
        if index == 2 and failure == "reference_rejected":
            return 404, {"error": {"type": "invalid_request_error",
                "param": "previous_response_id", "code": "previous_response_not_found",
                "message": "reference unavailable"}}
        reply = _reply(index, reasoning=True)
        if index > 1:
            reply["output"][-1].update(name="FinalAnswer", arguments=json.dumps({"text": "OK"}))
        return 200, reply

    async with _loopback_responses(respond) as (base_url, captured):
        model = _registry(base_url=base_url).chat("test", options={
            "timeout": 5, "max_retries": 1 if failure == "sdk_retry" else 0})
        sync_client, async_client = model.root_client._client, model.root_async_client._client
        messages = _messages()
        candidate = ModelCallCandidate(label="test@test", model_name="test", connection_name="test",
                                       model=model, static_system_message=messages[0],
                                       context_length=1_000_000, max_output_tokens=4096)
        agent = create_agent(model=model, tools=[lookup], name="nerdush-test-pipeline",
                             response_format=ToolStrategy(FinalAnswer, handle_errors=False),
                             middleware=[ModelCallPipelineMiddleware([candidate], tools=[lookup],
                                 answer_schema=FinalAnswer, budget_settings=ConversationSegmentSettings())])
        try:
            with llm_request_context("native-tcp-graph"), response_continuation_scope(enabled=True):
                result = await agent.ainvoke({"messages": messages}, config={"recursion_limit": 8})
            assert model.root_client._client is sync_client
            assert model.root_async_client._client is async_client
        finally:
            sync_client.close()
            await async_client.aclose()
    assert result["structured_response"].text == "OK"
    assert tool_calls == ["lookup"]
    assert len(captured) == (3 if failure else 2)
    decoded = [json.loads(body) for body, _ in captured]
    assert decoded[1]["previous_response_id"] == "resp_test_1"
    assert len(decoded[1]["input"]) == 1
    assert decoded[1]["input"][0]["output"].startswith("проверенный инвентарь 🧪")
    assert all(payload["tools"] == decoded[0]["tools"] for payload in decoded)
    assert all(int(headers["content-length"]) == len(body) for body, headers in captured)
    if failure == "sdk_retry":
        assert captured[1][0] == captured[2][0]
    elif failure == "reference_rejected":
        assert "previous_response_id" not in decoded[2]
        assert len(decoded[2]["input"]) > 1
        assert all("id" not in item and item.get("type") != "reasoning" for item in decoded[2]["input"])
        assert any(item.get("type") == "function_call_output" and
                   item["output"].startswith("проверенный инвентарь 🧪") for item in decoded[2]["input"])


@pytest.mark.asyncio
async def test_exact_sdk_full_body_comparison_and_multi_call_lineage(caplog):
    """Measure the real counterfactual and preserve tool/schema/header contracts."""
    captured, comparisons, headers = [], [], []

    async def handle(request):
        """Capture the outgoing body after both production hooks have executed."""
        captured.append(request.content)
        comparisons.append(request.extensions.get(CONTINUATION_METADATA))
        headers.append(dict(request.headers))
        assert int(request.headers["content-length"]) == len(request.content)
        return httpx.Response(200, json=_reply(len(captured), reasoning=True))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        base = _registry().chat("test", options={"http_async_client": client,
                                                "default_headers": {"x-test-owner": "unchanged"}})
        original_transport, original_timeout = client._transport, client.timeout
        model = base.bind(tools=TOOLS)
        messages = _messages()
        with caplog.at_level("INFO", logger="nerdush.llm"), llm_request_context("question"), \
                response_continuation_scope(enabled=True) as state:
            first = await _invoke(model, messages, 1)
            _append(messages, first, content="данные инструмента")
            second_input = list(messages)
            second = await _invoke(model, messages, 2)
            _append(messages, second)
            await _invoke(model, messages, 3)
            with response_continuation_scope(enabled=False):
                await _invoke(model, second_input, 4)
            usage = current_llm_usage()
            assert state.cursor is not None
        assert state.closed and state.cursor is None
        assert client._transport is original_transport and client.timeout == original_timeout
        assert base.root_async_client._client is client
    decoded = [json.loads(body) for body in captured]
    assert "previous_response_id" not in decoded[0]
    assert decoded[1]["previous_response_id"] == "resp_test_1"
    assert decoded[2]["previous_response_id"] == "resp_test_2"
    assert decoded[1]["input"] == [{"type": "function_call_output", "call_id": "call_test_1",
                                     "output": "данные инструмента"}]
    assert decoded[1]["tools"] == decoded[0]["tools"]
    assert all(h["x-test-owner"] == "unchanged" for h in headers)
    assert comparisons[1]["full_body_bytes"] == len(captured[3])
    assert comparisons[1]["full_body_bytes"] > len(captured[1])
    assert comparisons[1]["full_body_basis"] == "prepared_before_continuation"
    assert comparisons[1]["rebase_reason"] is None
    assert usage["http_requests"] == usage["http_full_baseline_requests"] == 4
    assert usage["http_continuation_requests"] == 2
    assert usage["http_body_bytes"] == sum(map(len, captured))
    events = [json.loads(r.getMessage()) for r in caplog.records
              if r.name == "nerdush.llm" and r.getMessage().startswith("{")]
    transport = [e for e in events if e["event"].startswith("llm_http_")]
    assert "resp_test_" not in json.dumps(transport)
    assert len([e for e in transport if e["event"] == "llm_http_request"]) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["system", "old_tool", "old_assistant", "tools"])
async def test_changed_history_or_tools_rebases_then_can_continue(changed):
    """Never hide edits to an earlier tool result, system message or assistant call."""
    captured, reasons = [], []

    async def handle(request):
        """Observe both the full replay and the subsequent new chain."""
        captured.append(json.loads(request.content))
        reasons.append(request.extensions[CONTINUATION_METADATA]["rebase_reason"])
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        base = _registry().chat("test", options={"http_async_client": client})
        model = base.bind(tools=TOOLS)
        messages = _messages()
        with response_continuation_scope(enabled=True):
            first = await _invoke(model, messages, 1)
            _append(messages, first)
            second = await _invoke(model, messages, 2)
            _append(messages, second)
            if changed == "system":
                messages[0] = SystemMessage(content="new schema")
            elif changed == "old_tool":
                messages[3] = messages[3].model_copy(update={"content": "rewritten old tool result"})
            elif changed == "old_assistant":
                messages[2] = messages[2].model_copy(update={"content": "modified assistant"})
            else:
                model = base.bind(tools=[{**TOOLS[0], "description": "new tool schema"}])
            third = await _invoke(model, messages, 3)
            _append(messages, third)
            await _invoke(model, messages, 4)
    assert captured[1]["previous_response_id"] == "resp_test_1"
    assert "previous_response_id" not in captured[2]
    assert len(captured[2]["input"]) > 1
    assert reasons[2] == ("request_parameters_changed" if changed == "tools" else "history_changed")
    assert captured[3]["previous_response_id"] == "resp_test_3"


@pytest.mark.asyncio
async def test_repair_feedback_and_history_shortening():
    """Append plain repair feedback, but rebase when an earlier repair is removed."""
    captured, reasons = [], []

    async def handle(request):
        """Return text outputs so the next request may carry repair feedback."""
        captured.append(json.loads(request.content))
        reasons.append(request.extensions[CONTINUATION_METADATA]["rebase_reason"])
        return httpx.Response(200, json=_reply(len(captured), final=True))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client})
        messages = _messages()
        with response_continuation_scope(enabled=True):
            first = await _invoke(model, messages, 1)
            messages += [first, HumanMessage(content="Correct the answer using this evidence.")]
            second = await _invoke(model, messages, 2)
            messages = [*messages[:2], second, HumanMessage(content="Replace earlier feedback.")]
            await _invoke(model, messages, 3)
    assert captured[1]["previous_response_id"] == "resp_test_1"
    assert len(captured[1]["input"]) == 1 and captured[1]["input"][0]["role"] == "user"
    assert "previous_response_id" not in captured[2]
    assert reasons[2] == "history_shortened_or_no_delta"


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,logging,metrics", [(False, True, True), (True, False, False),
                                                    (True, True, False)])
async def test_switch_and_logging_are_independent(enabled, logging, metrics):
    """Disabling metrics must not silently disable the explicitly enabled feature."""
    captured = []

    async def handle(request):
        """Inspect actual payloads even when every diagnostic logger is disabled."""
        captured.append(json.loads(request.content))
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry(logging=logging, metrics=metrics).chat(
            "test", options={"http_async_client": client}).bind(tools=TOOLS)
        messages = _messages()
        with response_continuation_scope(enabled=enabled):
            first = await _invoke(model, messages, 1)
            _append(messages, first)
            await _invoke(model, messages, 2)
    assert ("previous_response_id" in captured[1]) is enabled
    assert ResponseContinuationSettings().enabled is False


@pytest.mark.asyncio
@pytest.mark.parametrize("options,reason", [({"store": False}, "storage_disabled"),
                                         ({"truncation": "auto"}, "server_truncation_unsupported")])
async def test_unsupported_storage_or_server_truncation_stays_full(options, reason):
    """Keep operator-owned storage policy and full-input behavior unchanged."""
    captured, reasons = [], []

    async def handle(request):
        """Record the actual request policy alongside continuation decisions."""
        captured.append(json.loads(request.content))
        reasons.append(request.extensions[CONTINUATION_METADATA]["rebase_reason"])
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client, **options}).bind(tools=TOOLS)
        messages = _messages()
        with response_continuation_scope(enabled=True):
            first = await _invoke(model, messages, 1)
            _append(messages, first)
            await _invoke(model, messages, 2)
    assert all("previous_response_id" not in p for p in captured)
    assert all(p.get(key) == value for p in captured for key, value in options.items())
    assert reasons == [reason, reason]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,param,expected", [(400, "previous_response_id", True),
                                                 (404, "previous_response_id", True),
                                                 (400, "tools", False)])
async def test_pipeline_rejected_id_gets_one_full_replay(status, param, expected):
    """A missing previous response falls back without rerunning deterministic tools."""
    captured, metadata, attempts = [], [], []

    async def handle(request):
        """Reject only the first continuation and then accept a full request."""
        captured.append(json.loads(request.content))
        metadata.append(request.extensions[CONTINUATION_METADATA])
        if len(captured) == 2:
            return httpx.Response(status, json={"error": {"type": "invalid_request_error",
                "code": "invalid_request_error", "param": param, "message": "rejected parameter"}})
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client})
        messages = _messages()
        candidate = ModelCallCandidate(label="test@test", model_name="test", connection_name="test",
                                       model=model, static_system_message=messages[0],
                                       context_length=1_000_000, max_output_tokens=4096)
        middleware = ModelCallPipelineMiddleware([candidate], tools=[],
                                                 budget_settings=ConversationSegmentSettings())

        async def handler(request):
            """Use the real model adapter inside the production fallback middleware."""
            from nerdush.observability.llm_logging import current_model_call
            attempts.append(current_model_call()["provider_attempt"])
            return ModelResponse(result=[await request.model.bind(tools=TOOLS).ainvoke(request.messages)])

        with llm_request_context("rejection"), response_continuation_scope(enabled=True):
            first = await middleware.awrap_model_call(ModelRequest(model=model, messages=messages), handler)
            _append(messages, first.result[0])
            request = ModelRequest(model=model, messages=messages)
            if expected:
                replayed = (await middleware.awrap_model_call(request, handler)).result[0]
                assert replayed.tool_calls
                _append(messages, replayed)
                await middleware.awrap_model_call(ModelRequest(model=model, messages=messages), handler)
            else:
                with pytest.raises(BadRequestError if status == 400 else NotFoundError):
                    await middleware.awrap_model_call(request, handler)
    assert captured[1]["previous_response_id"] == "resp_test_1"
    if expected:
        assert len(captured) == 4 and "previous_response_id" not in captured[2]
        assert metadata[2]["rebase_reason"] == "previous_response_rejected"
        assert metadata[2]["full_body_basis"] == "prepared_self_contained_replay"
        assert captured[3]["previous_response_id"] == "resp_test_3"
        assert attempts == [1, 1, 2, 1]
    else:
        assert len(captured) == 2


@pytest.mark.asyncio
async def test_sdk_retry_replays_same_delta_and_counts_actual_bytes():
    """SDK transport retries retain the same lineage and a measured full baseline."""
    captured, metadata = [], []

    async def handle(request):
        """Fail one prepared continuation before the SDK's successful retry."""
        captured.append(request.content)
        metadata.append(request.extensions[CONTINUATION_METADATA])
        if len(captured) == 2:
            return httpx.Response(503, headers={"retry-after": "0.001"},
                                  json={"error": {"message": "temporary", "type": "server_error"}})
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client, "max_retries": 1}).bind(tools=TOOLS)
        messages = _messages()
        with llm_request_context("retry"), response_continuation_scope(enabled=True):
            first = await _invoke(model, messages, 1)
            _append(messages, first)
            await _invoke(model, messages, 2)
            usage = current_llm_usage()
    assert captured[1] == captured[2]
    assert json.loads(captured[2])["previous_response_id"] == "resp_test_1"
    assert metadata[1] == metadata[2]
    assert usage["http_requests"] == 3 and usage["calls"] == 2
    assert usage["http_continuation_requests"] == 2
    assert usage["http_body_bytes"] == sum(map(len, captured))


@pytest.mark.asyncio
async def test_shared_clients_keep_concurrent_questions_isolated():
    """Every owner gets its own provider chain even with one cached SDK client."""
    captured = []

    async def handle(request):
        """Correlate an owner through the first user input or the new tool output."""
        payload = json.loads(request.content)
        captured.append(payload)
        if "previous_response_id" in payload:
            owner = payload["input"][0]["output"]
            assert payload["previous_response_id"].startswith(f"resp_{owner}_")
            assert payload["input"][0]["call_id"].startswith(f"call_{owner}_")
        else:
            owner = payload["input"][-1]["content"].removeprefix("Inspect ")
        await asyncio.sleep(0)
        return httpx.Response(200, json=_reply(len(captured), owner=owner))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client}).bind(tools=TOOLS)

        async def question(owner):
            """Run three sequential model calls inside a distinct question lifetime."""
            messages = _messages(owner)
            with llm_request_context(owner), response_continuation_scope(enabled=True) as state:
                for index in range(1, 4):
                    response = await _invoke(model, messages, index)
                    _append(messages, response, content=owner)
            assert state.closed and state.cursor is None

        await asyncio.gather(*(question(f"owner{i}") for i in range(5)))
        with response_continuation_scope(enabled=True):
            await _invoke(model, _messages("fresh"), 1)
    assert len(captured) == 16
    assert sum("previous_response_id" in p for p in captured) == 10
    assert "previous_response_id" not in captured[-1]


@pytest.mark.asyncio
async def test_calls_outside_pipeline_and_after_question_do_not_reuse_state():
    """Background work cannot arm or inherit an interactive chain."""
    captured = []

    async def handle(request):
        """Observe that uncontrolled requests retain their original complete input."""
        captured.append(json.loads(request.content))
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client}).bind(tools=TOOLS)
        messages = _messages()
        with response_continuation_scope(enabled=True):
            background = await model.ainvoke(messages)
            _append(messages, background)
            first = await _invoke(model, messages, 1)
            _append(messages, first)
        await _invoke(model, messages, 2)
    assert all("previous_response_id" not in p for p in captured)


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_reference", [False, True])
@pytest.mark.parametrize("encrypted_reasoning", [False, True])
@pytest.mark.parametrize("agent_name", [None, "nerdush-test-pipeline"])
async def test_real_langgraph_tool_loop_preserves_answer_and_executes_tool_once(reject_reference, encrypted_reasoning, agent_name):
    """Verify named/unnamed graphs, structured answers and bounded full replay."""
    from langchain.agents import create_agent
    from langchain.agents.structured_output import ToolStrategy
    from langchain_core.tools import tool
    from pydantic import BaseModel

    class FinalAnswer(BaseModel):
        """Use a small real structured-answer contract in the agent loop."""

        text: str

    tool_calls, captured = [], []

    @tool
    async def lookup() -> str:
        """Return the observed inventory through a deterministic tool."""
        tool_calls.append("lookup")
        return "verified inventory: " + "row " * 500

    async def handle(request):
        """Return one acquisition call followed by a structured final answer."""
        payload = json.loads(request.content)
        captured.append(payload)
        if reject_reference and len(captured) == 2:
            return httpx.Response(400, json={"error": {"type": "invalid_request_error",
                "param": "previous_response_id", "code": "previous_response_not_found",
                "message": "reference unavailable"}})
        if reject_reference and len(captured) > 2:
            # Reusing old msg_/fc_/rs_ objects could fail for the same reason as
            # the response ID. Full replay must preserve evidence without them.
            assert all("id" not in item or item.get("type") == "reasoning" and item.get("encrypted_content")
                       for item in payload["input"])
            reasoning = [i for i in payload["input"] if i.get("type") == "reasoning"]
            assert len(reasoning) == (1 if encrypted_reasoning else 0)
        reply = _reply(len(captured), reasoning=True)
        if encrypted_reasoning:
            reply["output"][0]["encrypted_content"] = "opaque-test-encrypted-reasoning"
        if len(captured) > 1:
            reply["output"][-1].update(name="FinalAnswer", arguments=json.dumps({"text": "OK"}))
        return httpx.Response(200, json=reply)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client})
        messages = _messages()
        candidate = ModelCallCandidate(label="test@test", model_name="test", connection_name="test",
                                       model=model, static_system_message=messages[0],
                                       context_length=1_000_000, max_output_tokens=4096)
        agent = create_agent(model=model, tools=[lookup], name=agent_name,
                             response_format=ToolStrategy(FinalAnswer, handle_errors=False),
                             middleware=[ModelCallPipelineMiddleware([candidate], tools=[lookup],
                                 answer_schema=FinalAnswer, budget_settings=ConversationSegmentSettings())])
        with llm_request_context("graph"), response_continuation_scope(enabled=True):
            result = await agent.ainvoke({"messages": messages}, config={"recursion_limit": 8})
    assert result["structured_response"].text == "OK"
    assert tool_calls == ["lookup"]
    assert captured[1]["previous_response_id"] == "resp_test_1"
    assert len(captured[1]["input"]) == 1
    assert len(captured) == (3 if reject_reference else 2)
    if reject_reference:
        assert "previous_response_id" not in captured[2]
        assert len(captured[2]["input"]) > 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["content", "arguments", "call_id", "response_id", "message_id"])
async def test_named_output_still_rebases_when_provider_content_or_identity_changes(changed):
    """A local name must not hide edits to the actual preceding model output."""
    captured, reasons = [], []

    async def handle(request):
        """Observe the real SDK body after a stamped output is edited."""
        captured.append(json.loads(request.content))
        reasons.append(request.extensions[CONTINUATION_METADATA]["rebase_reason"])
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client}).bind(tools=TOOLS)
        messages = _messages()
        with response_continuation_scope(enabled=True):
            first = await _invoke(model, messages, 1)
            first = first.model_copy(deep=True)
            first.name = "nerdush-test-pipeline"
            if changed == "content":
                first.content = "changed output"
            elif changed == "arguments":
                first.tool_calls[0]["args"] = {"changed": True}
            elif changed == "call_id":
                first.tool_calls[0]["id"] = "call_changed"
            elif changed == "response_id":
                first.response_metadata["id"] = "resp_changed"
            else:
                first.id = "changed-message"
            _append(messages, first)
            await _invoke(model, messages, 2)
    assert "previous_response_id" not in captured[1]
    assert reasons[1] == "previous_output_changed"


@pytest.mark.asyncio
async def test_serialized_assistant_name_cannot_be_ignored_as_local_metadata():
    """Keep full input if a future adapter makes an assistant name provider-visible."""
    captured, reasons = [], []

    async def serialize_name(request):
        """Simulate an adapter revision that sends the local assistant name."""
        payload = json.loads(request.content)
        for item in payload.get("input", []):
            if item.get("role") == "assistant":
                item["name"] = "provider-visible-agent"
        body = json.dumps(payload).encode()
        request.stream = httpx.ByteStream(body)
        request._content = body
        request.headers["content-length"] = str(len(body))

    async def handle(request):
        """Observe that a provider-visible label survives complete transmission."""
        captured.append(json.loads(request.content))
        reasons.append(request.extensions[CONTINUATION_METADATA]["rebase_reason"])
        return httpx.Response(200, json=_reply(len(captured), final=True))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client})
        client.event_hooks["request"].insert(0, serialize_name)
        messages = _messages()
        with response_continuation_scope(enabled=True):
            first = await _invoke(model, messages, 1)
            first.name = "nerdush-test-pipeline"
            messages.extend([first, HumanMessage(content="repair feedback")])
            await _invoke(model, messages, 2)
    assert "previous_response_id" not in captured[1]
    assert any(i.get("name") == "provider-visible-agent" for i in captured[1]["input"])
    assert reasons[1] == "serialized_previous_output_unsupported"


@pytest.mark.asyncio
async def test_parallel_calls_within_one_question_disable_chaining():
    """Completion order cannot silently choose a previous-response lineage."""
    captured, reasons = [], []
    release = asyncio.Event()

    async def handle(request):
        """Hold both first calls in flight so their scopes necessarily overlap."""
        captured.append(json.loads(request.content))
        index = len(captured)
        reasons.append(request.extensions[CONTINUATION_METADATA]["rebase_reason"])
        if index <= 2:
            if index == 2:
                release.set()
            await asyncio.wait_for(release.wait(), timeout=5)
        return httpx.Response(200, json=_reply(index))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client}).bind(tools=TOOLS)
        messages = _messages()
        with response_continuation_scope(enabled=True) as state:
            first, _ = await asyncio.gather(_invoke(model, list(messages), 1),
                                           _invoke(model, list(messages), 2))
            _append(messages, first)
            await _invoke(model, messages, 3)
            assert state.blocked and state.cursor is None
    assert len(captured) == 3 and all("previous_response_id" not in p for p in captured)
    assert reasons[-1] == "concurrent_model_calls"


@pytest.mark.asyncio
async def test_cancellation_erases_chain_before_a_fresh_question():
    """Cancelled provider work cannot retain a cursor for the next question."""
    captured, holder = [], []
    pending = asyncio.Event()

    async def handle(request):
        """Cancel only the in-flight continuation, leaving fresh work usable."""
        captured.append(json.loads(request.content))
        if len(captured) == 2:
            pending.set()
            await asyncio.Event().wait()
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client}).bind(tools=TOOLS)

        async def question():
            """Keep the cleanup boundary around the entire interactive attempt."""
            messages = _messages()
            with response_continuation_scope(enabled=True) as state:
                holder.append(state)
                first = await _invoke(model, messages, 1)
                _append(messages, first)
                await _invoke(model, messages, 2)

        task = asyncio.create_task(question())
        await asyncio.wait_for(pending.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert holder[0].closed and holder[0].cursor is None
        with response_continuation_scope(enabled=True):
            await _invoke(model, _messages(), 1)
    assert captured[1]["previous_response_id"] == "resp_test_1"
    assert "previous_response_id" not in captured[2]


@pytest.mark.asyncio
async def test_model_profile_switch_discards_previous_lineage():
    """Profiles sharing one SDK client still count as separate model identities."""
    captured, reasons = [], []

    async def handle(request):
        """Record explicit model-change rebases across cached profile instances."""
        captured.append(json.loads(request.content))
        reasons.append(request.extensions[CONTINUATION_METADATA]["rebase_reason"])
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        registry = _registry()
        a = registry.chat("test", options={"http_async_client": client}, log_profile="a").bind(tools=TOOLS)
        b = registry.chat("test", options={"http_async_client": client}, log_profile="b").bind(tools=TOOLS)
        messages = _messages()
        with response_continuation_scope(enabled=True):
            first = await _invoke(a, messages, 1)
            _append(messages, first)
            second = await _invoke(b, messages, 2)
            _append(messages, second)
            await _invoke(a, messages, 3)
    assert all("previous_response_id" not in p for p in captured)
    assert reasons[1:] == ["model_changed", "model_changed"]


@pytest.mark.asyncio
async def test_partial_rewrite_failure_restores_complete_sdk_request(monkeypatch):
    """An internal controller failure cannot send half-modified input or length."""
    import nerdush.models.response_continuation as continuation

    captured, metadata = [], []

    async def handle(request):
        """Verify the body and header visible to the real transport after failure."""
        captured.append(request.content)
        metadata.append(request.extensions.get(CONTINUATION_METADATA))
        assert int(request.headers["content-length"]) == len(request.content)
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client}).bind(tools=TOOLS)
        messages = _messages()
        with response_continuation_scope(enabled=True) as state:
            first = await _invoke(model, messages, 1)
            _append(messages, first)

            def broken_apply(request, scope):
                """Fail after changing the stream, reproducing an incomplete commit."""
                request.stream = httpx.ByteStream(b"broken partial replacement")
                request._content = b"broken partial replacement"
                raise RuntimeError("controller commit failed")

            with monkeypatch.context() as patch:
                patch.setattr(continuation, "_apply", broken_apply)
                await _invoke(model, messages, 2)
            assert state.cursor is None
            with response_continuation_scope(enabled=False):
                await _invoke(model, messages, 3)
    assert captured[1] == captured[2]
    assert metadata[1]["rebase_reason"] == "continuation_preparation_failed"


@pytest.mark.asyncio
async def test_explicit_external_reference_is_preserved_and_not_used_as_baseline():
    """A caller-owned chain is passed through without replacement or invented bytes."""
    captured, metadata = [], []

    async def handle(request):
        """Observe the original full input with the caller's explicit reference."""
        captured.append(json.loads(request.content))
        metadata.append(request.extensions[CONTINUATION_METADATA])
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client}).bind(tools=TOOLS)
        messages = _messages()
        with response_continuation_scope(enabled=True) as state:
            first = await _invoke(model, messages, 1)
            _append(messages, first)
            await _invoke(model.bind(previous_response_id="resp_external"), messages, 2)
            assert state.cursor is None
    assert captured[1]["previous_response_id"] == "resp_external"
    assert len(captured[1]["input"]) > 1
    assert metadata[1]["full_body_bytes"] is None
    assert metadata[1]["rebase_reason"] == "external_continuation"


@pytest.mark.asyncio
async def test_runtime_answer_node_opens_one_chain_per_question(monkeypatch):
    """Activate the production boundary only where model work actually begins."""
    from types import SimpleNamespace
    from nerdush.agent.e0_core import E0Nodes

    captured = []

    async def handle(request):
        """Observe that two consecutive answer nodes start separate provider chains."""
        captured.append(json.loads(request.content))
        return httpx.Response(200, json=_reply(len(captured)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client}).bind(tools=TOOLS)
        node = E0Nodes()
        node.settings = SimpleNamespace(response_continuation=ResponseContinuationSettings(enabled=True))

        async def respond(state):
            """Exercise SDK calls inside the actual node-owned lifecycle wrapper."""
            messages = _messages(state["owner"])
            first = await _invoke(model, messages, 1)
            _append(messages, first)
            await _invoke(model, messages, 2)
            return {"done": True}

        monkeypatch.setattr(node, "_respond_with_continuation", respond)
        assert await node._respond_node({"owner": "one"}) == {"done": True}
        assert await node._respond_node({"owner": "two"}) == {"done": True}
    assert "previous_response_id" not in captured[0] and "previous_response_id" not in captured[2]
    assert captured[1]["previous_response_id"] == "resp_test_1"
    assert captured[3]["previous_response_id"] == "resp_test_3"
