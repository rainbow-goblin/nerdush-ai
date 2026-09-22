from __future__ import annotations

import ast
from pathlib import Path

from nerdush.observability.llm_logging import (
    LLMTokenUsage,
    current_llm_usage,
    llm_request_context,
    record_understanding_usage,
)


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


def test_understanding_cache_usage_is_accumulated_per_request() -> None:
    with llm_request_context("request-1"):
        record_understanding_usage("semantic_cache")
        record_understanding_usage("llm")
        record_understanding_usage("runtime")
        payload = current_llm_usage()

    assert payload["understanding_requests"] == 2
    assert payload["understanding_cache_hits"] == 1
    assert payload["last_understanding_source"] == "llm"
