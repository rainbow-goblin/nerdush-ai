from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from nerdush.config import LLMLoggingSettings
from nerdush.observability.llm_logging import (
    LLMLoggingCallback,
    LLMTokenUsage,
    current_llm_usage,
    llm_request_context,
    record_understanding_usage,
)


# Regression case: observability public api preserves llm logging and profiling exports.
def test_observability_public_api_preserves_llm_logging_and_profiling_exports() -> None:
    init_path = Path(__file__).parents[1] / "nerdush" / "observability" / "__init__.py"
    tree = ast.parse(init_path.read_text(encoding="utf-8"))

    imported: set[str] = set()
    exported: set[str] = set()

    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Assign):
            if any(
                isinstance(target, ast.Name) and target.id == "__all__"
                for target in node.targets
            ):
                exported.update(
                    element.value
                    for element in node.value.elts
                    if isinstance(element, ast.Constant)
                    and isinstance(element.value, str)
                )

    required = {
        "LLMLoggingCallback",
        "current_request_id",
        "llm_request_context",
        "record_understanding_usage",
        "redact_log_content",
        "ProfileReport",
        "ProfileStatus",
        "ProfilerService",
        "RequestTiming",
        "RequestTimingRegistry",
    }
    assert required <= imported
    assert required <= exported


# Regression case: llm usage attributes delegate tokens by level and model.
def test_llm_usage_attributes_delegate_tokens_by_level_and_model() -> None:
    usage = LLMTokenUsage()
    usage.add(
        {
            "prompt_tokens": 100,
            "completion_tokens": 25,
            "total_tokens": 125,
        },
        model="accounts/fireworks/models/nemotron-ultra",
        profile="delegated-final:E3",
    )

    payload = usage.as_dict()
    bucket = payload["delegation_usage"]["E3|accounts/fireworks/models/nemotron-ultra"]
    assert bucket["calls"] == 1
    assert bucket["prompt_tokens"] == 100
    assert bucket["completion_tokens"] == 25
    assert bucket["total_tokens"] == 125


# Regression case: understanding cache usage is accumulated per request.
def test_understanding_cache_usage_is_accumulated_per_request() -> None:
    with llm_request_context("request-1"):
        record_understanding_usage("semantic_cache")
        record_understanding_usage("llm")
        record_understanding_usage("runtime")
        payload = current_llm_usage()

    assert payload["understanding_requests"] == 2
    assert payload["understanding_cache_hits"] == 1
    assert payload["last_understanding_source"] == "llm"


# Regression case: prompt volume counts utf8 content by prefix and dynamic tail.
def test_prompt_volume_counts_utf8_content_by_prefix_and_dynamic_tail() -> None:
    callback = LLMLoggingCallback(
        profile="combined:test",
        provider="openai",
        model="test-model",
        settings=LLMLoggingSettings(enabled=False),
    )
    run_id = uuid4()
    messages = [[
        SystemMessage(
            content=[{
                "type": "text",
                "text": "גרף",
                "prompt_cache_breakpoint": {"mode": "explicit"},
            }]
        ),
        SystemMessage(content="frozen catalog"),
        HumanMessage(content="найди диски"),
        ToolMessage(content='{"disk":"NVMe"}', tool_call_id="tool-1"),
    ]]
    with llm_request_context("request-1"):
        callback.on_chat_model_start({}, messages, run_id=run_id)
        callback.on_llm_end(
            SimpleNamespace(
                llm_output={"token_usage": {"input_tokens": 100, "output_tokens": 3}},
                generations=[],
            ),
            run_id=run_id,
        )
        payload = current_llm_usage()

    assert payload["prompt_size_measured_calls"] == 1
    assert payload["stable_prompt_bytes"] == len("גרףfrozen catalog".encode())
    assert payload["dynamic_prompt_bytes"] == len(
        ('найди диски' + '{"disk":"NVMe"}').encode()
    )


# Regression case: understanding generated catalog is dynamic.
def test_understanding_generated_catalog_is_dynamic() -> None:
    callback = LLMLoggingCallback(
        profile="request-understanding:test",
        provider="google",
        model="test-model",
        settings=LLMLoggingSettings(enabled=False),
    )
    run_id = uuid4()
    with llm_request_context("request-2"):
        callback.on_chat_model_start(
            {},
            [[
                SystemMessage(content="rules"),
                HumanMessage(content="catalog"),
                HumanMessage(content="request"),
            ]],
            run_id=run_id,
        )
        callback.on_llm_end(
            SimpleNamespace(
                llm_output={"token_usage": {"input_tokens": 50, "output_tokens": 1}},
                generations=[],
            ),
            run_id=run_id,
        )
        payload = current_llm_usage()
    assert payload["stable_prompt_bytes"] == len("rules")
    assert payload["dynamic_prompt_bytes"] == len("catalogrequest")
