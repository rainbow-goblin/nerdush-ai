"""Full model-boundary diagnostics preserve schemas, provenance and isolation."""

import hashlib
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_openai import ChatOpenAI

from nerdush.config import LLMLoggingSettings, load_settings
from nerdush.observability.llm_logging import (
    LLMLoggingCallback,
    llm_request_context,
    prompt_component_context,
    prompt_log_fields,
)
from nerdush.prompts import compose_prompt_files, prompt_component

from test_agent_service import runtime as runtime


@pytest.mark.parametrize(
    "spec,mode",
    [
        ({}, "summary"),
        ({"content": True}, "content"),
        ({"content": True, "verbosity": "summary"}, "summary"),
        ({"content": False, "verbosity": "full"}, "full"),
    ],
)
def test_verbosity_precedence_and_legacy_compatibility(spec, mode):
    settings = LLMLoggingSettings.model_validate(spec)
    assert settings.effective_verbosity == mode
    assert settings.log_content == (mode != "summary")
    assert (settings.content_limit is None) == (mode == "full")


def test_unknown_verbosity_is_rejected():
    with pytest.raises(ValueError):
        LLMLoggingSettings(verbosity="unbounded-ish")


@pytest.mark.parametrize("mode", ["summary", "content", "full"])
def test_long_multilingual_prompt_and_structured_tool_history(mode):
    text = "גרף — граф — topology " * 9000 + " END-OF-PROMPT"
    schema = {
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "query_infrastructure",
                    "description": text,
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                    },
                },
            }
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": {"type": "object"}},
        },
    }
    messages = [
        [
            SystemMessage(content=text),
            HumanMessage(content="Inventory"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "q1",
                        "name": "query_infrastructure",
                        "args": {"query": "MATCH (h:Host) RETURN h.name"},
                    }
                ],
            ),
            ToolMessage(content=text, tool_call_id="q1"),
        ]
    ]
    component = {**prompt_component("base.yml", text), "section": "system"}
    with prompt_component_context([component]):
        fields = prompt_log_fields(
            messages, schema, LLMLoggingSettings(verbosity=mode, max_content_chars=100)
        )
    assert fields["component_trace_matches_system_prefix"]
    assert fields["message_manifest"][0][0]["utf8_bytes"] == len(text.encode())
    if mode == "summary":
        assert "messages" not in fields and "invocation_params" not in fields
        assert "content" not in fields["prompt_components"][0]
        assert "END-OF-PROMPT" not in json.dumps(fields)
    else:
        assert fields["messages"][0][2]["tool_calls"][0]["id"] == "q1"
        assert fields["messages"][0][3]["tool_call_id"] == "q1"
        if mode == "full":
            assert fields["messages"][0][0]["content"] == text
            assert fields["invocation_params"] == schema
            assert fields["prompt_components"][0]["content"] == text
            assert "[truncated " not in json.dumps(fields)
        else:
            assert "[truncated " in fields["messages"][0][0]["content"]
            assert (
                "[truncated "
                in fields["invocation_params"]["tools"][0]["function"]["description"]
            )


def test_redaction_preserves_structures_and_masks_json_credentials():
    secret = 'credential with spaces and "quotes"'
    text = json.dumps({"password": secret, "ordinary": "retained"})
    fields = prompt_log_fields(
        [[HumanMessage(content=text)]],
        {
            "api_key": secret,
            "headers": {"Authorization": secret, "Cookie": secret},
            "response_format": {
                "schema": {"properties": {"password": {"type": "string"}}}
            },
        },
        LLMLoggingSettings(verbosity="full"),
    )
    assert secret not in json.dumps(fields)
    decoded = json.loads(fields["messages"][0][0]["content"])
    assert decoded == {"password": "[REDACTED]", "ordinary": "retained"}
    assert fields["invocation_params"]["headers"] == {
        "Authorization": "[REDACTED]",
        "Cookie": "[REDACTED]",
    }
    assert fields["invocation_params"]["response_format"]["schema"]["properties"][
        "password"
    ] == {"type": "string"}


def test_component_snapshot_preserves_include_order_and_original_loaded_bytes(tmp_path):
    (tmp_path / "base.yml").write_text("prompt: Root\nincludes: [child.yml]\n")
    (tmp_path / "child.yml").write_text("prompt: Child\n")
    components = []
    rendered = compose_prompt_files(
        ["base.yml"], relative_to=tmp_path, components=components
    )
    assert (
        rendered
        == "\n\n".join(part["content"] for part in components)
        == "Root\n\nChild"
    )
    assert [Path(part["source"]).name for part in components] == [
        "base.yml",
        "child.yml",
    ]
    original = components[1]["source_sha256"]
    (tmp_path / "child.yml").write_text("prompt: Changed\n")
    assert components[1]["content"] == "Child"
    assert original == hashlib.sha256(b"prompt: Child\n").hexdigest()


@pytest.mark.parametrize(
    "preference",
    [
        {"role": "devops", "style": "neutral"},
        {"role": "diagnostic", "style": "business"},
        {},
    ],
)
def test_loaded_prompt_and_selected_persona_reconstruct_exact_system_text(
    monkeypatch, preference
):
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "trace-test-only")
    settings = load_settings(Path(__file__).parents[1] / "config.yml")
    policy = settings.llm.defaults.execution_levels["E0"]
    assert policy.system_prompt == "\n\n".join(
        part["content"] for part in policy.prompt_components
    )
    persona = settings.agent.persona
    resolved = persona.resolve(preference)
    parts = policy.prompt_components + persona.execution_components(resolved)
    assert persona.execution_prompt(policy.system_prompt, resolved) == "\n\n".join(
        part["content"] for part in parts
    )
    assert any(part["source"].endswith("e0_contract.yml") for part in parts)
    assert not any(part["kind"] == "interface_guide" for part in parts)


def test_full_response_and_disabled_logging(caplog):
    text = "response " * 20000 + " END-OF-RESPONSE"
    callback = LLMLoggingCallback(
        profile="test",
        provider="openai",
        model="model",
        settings=LLMLoggingSettings(verbosity="full", max_content_chars=100),
    )
    run_id = uuid4()
    with (
        caplog.at_level("INFO", logger="nerdush.llm"),
        llm_request_context("trace-response"),
    ):
        callback.on_chat_model_start(
            {}, [[HumanMessage(content="test")]], run_id=run_id
        )
        callback.on_llm_end(
            LLMResult(generations=[[ChatGeneration(message=AIMessage(content=text))]]),
            run_id=run_id,
        )
    event = json.loads(caplog.records[-1].message)
    assert event["response"] == event["response_message"]["content"] == text
    assert event["request_id"] == "trace-response"
    caplog.clear()
    callback.settings.enabled = False
    callback.on_chat_model_start({}, [[HumanMessage(content=text)]], run_id=uuid4())
    assert not caplog.records


@pytest.mark.asyncio
async def test_real_openai_adapter_logs_bound_tools_schema_and_effective_options(
    caplog,
):
    captured = []
    description = "declared catalogue " * 8000 + " LAST-FIELD"
    tools = [
        {
            "type": "function",
            "function": {
                "name": "query_infrastructure",
                "strict": True,
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                },
            },
        }
    ]
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": "answer", "schema": {"type": "object"}},
    }

    async def transport(request):
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-trace",
                "object": "chat.completion",
                "created": 1790000000,
                "model": "trace-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    callback = LLMLoggingCallback(
        profile="adapter",
        provider="openai",
        model="trace-model",
        settings=LLMLoggingSettings(verbosity="full", max_content_chars=100),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        model = ChatOpenAI(
            model="trace-model",
            api_key="test-only",
            base_url="https://trace.invalid/v1",
            http_async_client=client,
            callbacks=[callback],
            max_retries=0,
            temperature=0.2,
        )
        with (
            caplog.at_level("INFO", logger="nerdush.llm"),
            llm_request_context("actual-adapter"),
        ):
            await model.bind(
                tools=tools, response_format=response_format, tool_choice="auto"
            ).ainvoke(
                [
                    SystemMessage(content="Actual system"),
                    HumanMessage(content="Actual user"),
                ]
            )
    start = next(
        json.loads(record.message)
        for record in caplog.records
        if record.name == "nerdush.llm"
        and json.loads(record.message).get("event") == "llm_start"
    )
    params = start["invocation_params"]
    assert params["tools"] == captured[0]["tools"] == tools
    assert (
        params["response_format"] == captured[0]["response_format"] == response_format
    )
    assert params["temperature"] == captured[0]["temperature"] == 0.2
    assert start["messages"][0][0]["content"] == captured[0]["messages"][0]["content"]
    assert start["request_id"] == "actual-adapter"


@pytest.mark.asyncio
async def test_real_agent_loop_logs_each_call_and_clears_component_context(
    runtime, caplog
):
    agent, model, _, _ = runtime
    parts = []
    root = Path(__file__).parents[1]
    agent.system_prompt = compose_prompt_files(
        [
            "YAML/prompts/base.yml",
            "YAML/prompts/interpret.yml",
            "YAML/prompts/e0.yml",
            "YAML/prompts/answer.yml",
        ],
        relative_to=root,
        components=parts,
    )
    agent.models.defaults.system_prompt = agent.system_prompt
    agent.models.defaults.prompt_components = parts
    model.query = model.repeat_query = True
    model.callbacks = [
        LLMLoggingCallback(
            profile="agent",
            provider="scripted",
            model="scripted-model",
            settings=LLMLoggingSettings(verbosity="full"),
        )
    ]
    with caplog.at_level("INFO", logger="nerdush.llm"):
        answer = await agent.respond(
            "telegram:trace", "Inventory", request_id="agent-prompt-trace"
        )
    assert all(host in answer for host in ("alpha", "beta", "gamma"))
    events = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "nerdush.llm"
    ]
    starts = [event for event in events if event["event"] == "llm_start"]
    assert len(starts) == 3 and len({event["run_id"] for event in starts}) == 3
    for event in starts:
        assert event["component_trace_matches_system_prefix"]
        assert event["request_id"] == "agent-prompt-trace"
        assert any(
            part["source"] == "runtime_messages.conversation_context"
            for part in event["prompt_components"]
        )
        assert any(
            part["source"] == "runtime_identity_and_static_prefix"
            for part in event["prompt_components"]
        )
    assert (
        prompt_log_fields(
            [[HumanMessage(content="next")]], {}, LLMLoggingSettings(verbosity="full")
        )["prompt_components"]
        == []
    )


@pytest.mark.asyncio
async def test_fallback_snapshot_uses_selected_system_and_own_run_id(caplog):
    from langchain.agents.middleware import ModelRequest, ModelResponse
    from nerdush.agent.model_pipeline import (
        ModelCallCandidate,
        ModelCallPipelineMiddleware,
    )
    from nerdush.config import ConversationSegmentSettings, RetrySettings

    async def transport(request):
        if "primary.invalid" in str(request.url):
            return httpx.Response(
                503,
                json={
                    "error": {"message": "provider unavailable", "type": "server_error"}
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-fallback",
                "object": "chat.completion",
                "created": 1790000000,
                "model": "fallback-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        candidates = []
        for name in ("primary", "fallback"):
            callback = LLMLoggingCallback(
                profile=name,
                provider="openai",
                model=name,
                settings=LLMLoggingSettings(verbosity="full"),
            )
            candidates.append(
                ModelCallCandidate(
                    label=name,
                    model_name=name,
                    connection_name=name,
                    model=ChatOpenAI(
                        model=name,
                        api_key="test-only",
                        base_url=f"https://{name}.invalid/v1",
                        http_async_client=client,
                        callbacks=[callback],
                        max_retries=0,
                    ),
                    static_system_message=SystemMessage(
                        content=f"Base\n\nRuntime {name}"
                    ),
                    context_length=196608,
                    max_output_tokens=256,
                )
            )
        middleware = ModelCallPipelineMiddleware(
            candidates,
            tools=[],
            budget_settings=ConversationSegmentSettings(),
            retry_settings=RetrySettings(enabled=False),
        )

        async def handler(request):
            return ModelResponse(result=[await request.model.ainvoke(request.messages)])

        with (
            caplog.at_level("INFO", logger="nerdush.llm"),
            llm_request_context("fallback-trace"),
            prompt_component_context(
                [
                    {**prompt_component("base.yml", "Base"), "section": "system"},
                ]
            ),
        ):
            await middleware.awrap_model_call(
                ModelRequest(
                    model=candidates[0].model,
                    messages=[HumanMessage(content="Question")],
                ),
                handler,
            )
    starts = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "nerdush.llm"
        and json.loads(record.message)["event"] == "llm_start"
    ]
    assert [event["messages"][0][0]["content"] for event in starts] == [
        "Base\n\nRuntime primary",
        "Base\n\nRuntime fallback",
    ]
    assert len({event["run_id"] for event in starts}) == 2
    assert all(event["component_trace_matches_system_prefix"] for event in starts)
    assert all(event["request_id"] == "fallback-trace" for event in starts)


@pytest.mark.asyncio
async def test_concurrent_requests_have_isolated_component_provenance():
    import asyncio

    async def snapshot(name):
        with prompt_component_context([prompt_component(name, name)]):
            await asyncio.sleep(0)
            return prompt_log_fields(
                [[HumanMessage(content=name)]], {}, LLMLoggingSettings(verbosity="full")
            )

    left, right = await asyncio.gather(
        snapshot("request-left"), snapshot("request-right")
    )
    assert [item["source"] for item in left["prompt_components"]] == ["request-left"]
    assert [item["source"] for item in right["prompt_components"]] == ["request-right"]


@pytest.mark.parametrize("mode", ["summary", "content", "full"])
def test_error_verbosity_does_not_echo_payload_in_summary(mode, caplog):
    callback = LLMLoggingCallback(
        profile="error",
        provider="openai",
        model="model",
        settings=LLMLoggingSettings(verbosity=mode, max_content_chars=100),
    )
    error = "provider echoed request " * 20 + " END-OF-ERROR"
    with caplog.at_level("ERROR", logger="nerdush.llm"):
        callback.on_llm_error(ValueError(error), run_id=uuid4())
    event = json.loads(caplog.records[-1].message)
    assert event["error_type"] == "ValueError"
    if mode == "summary":
        assert event["error"] is None
    elif mode == "content":
        assert "[truncated " in event["error"]
    else:
        assert event["error"] == error
