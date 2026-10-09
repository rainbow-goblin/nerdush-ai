import asyncio
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from nerdush.config import (
    ConnectionSettings,
    LLMDefaults,
    LLMLoggingSettings,
    ModelDefinition,
    load_settings,
)
from nerdush.models import ModelRegistry
from nerdush.models.registry import GeminiInteractionStatusError
from pydantic import SecretStr


# Set up the test scenario for config path.
def _config_path() -> Path:
    root = Path(__file__).parents[1]
    runtime = root / "config.yml"
    return runtime if runtime.exists() else root / "config.example.yml"


# Set up the test scenario for registry.
def _registry(monkeypatch) -> ModelRegistry:
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-fireworks-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    settings = load_settings(_config_path())
    return ModelRegistry(
        settings.llm.connections,
        settings.llm.models,
        settings.llm.defaults,
        settings.logging.llm,
    )


# Set up the test scenario for google registry.
def _google_registry() -> ModelRegistry:
    return ModelRegistry(
        {
            "gemini_primary": ConnectionSettings(
                driver="google",
                priority=10,
                api_key=SecretStr("test-gemini-key"),
            )
        },
        {
            "gemini_31_pro": ModelDefinition(
                capability="chat",
                model="gemini-3.1-pro-preview",
                connections=["gemini_primary"],
                mode="plain_chat",
                options={"timeout": 90, "max_retries": 0, "thinking_level": "high"},
            )
        },
        LLMDefaults(chat_models=[]),
    )


# Set up the test scenario for ollama registry.
def _ollama_registry() -> ModelRegistry:
    return ModelRegistry(
        {
            "ollama_local": ConnectionSettings(
                driver="ollama",
                priority=10,
                base_url="http://192.168.10.111:11434",
            )
        },
        {
            "ollama_qwen3_14b": ModelDefinition(
                capability="chat",
                model="qwen3:14b",
                connections=["ollama_local"],
                mode="tool_agent",
                options={"num_ctx": 24_576},
            )
        },
        LLMDefaults(chat_models=["ollama_qwen3_14b"]),
    )


# Regression case: explicit default candidates preserve configured order.
def test_explicit_default_candidates_preserve_configured_order(monkeypatch) -> None:
    registry = _registry(monkeypatch)
    candidates = registry.resolve_chat_candidates([], append_defaults=True)
    assert [candidate.label for candidate in candidates] == [
        "openai_gpt6_luna@openai_primary",
        "gemini_38_flash@gemini_primary",
        "fireworks_deepseek-v4p1-flash@fireworks_primary",
    ]


# Regression case: implicit default candidates use model priority.
def test_implicit_default_candidates_use_model_priority() -> None:
    registry = ModelRegistry(
        {
            "openai_primary": ConnectionSettings(
                driver="openai",
                priority=10,
                api_key=SecretStr("test-openai-key"),
            )
        },
        {
            "lower_priority": ModelDefinition(
                capability="chat",
                model="lower-priority",
                connections=["openai_primary"],
                priority=20,
                mode="plain_chat",
            ),
            "higher_priority": ModelDefinition(
                capability="chat",
                model="higher-priority",
                connections=["openai_primary"],
                priority=10,
                mode="plain_chat",
            ),
        },
        LLMDefaults(chat_models=[]),
    )

    candidates = registry.resolve_chat_candidates([], append_defaults=True)

    assert [candidate.label for candidate in candidates] == [
        "higher_priority@openai_primary",
        "lower_priority@openai_primary",
    ]


# Regression case: deepseek chat passes fireworks reasoning options.
def test_deepseek_chat_passes_fireworks_reasoning_options(monkeypatch) -> None:
    registry = _registry(monkeypatch)
    captured = {}

    class FakeChatOpenAI:
        # Initialize FakeChatOpenAI from the supplied settings and collaborators.
        def __init__(self, **kwargs):
            captured.update(kwargs)

    # Inspect constructor arguments without importing the external SDK.
    adapter = ModuleType("langchain_openai")
    adapter.ChatOpenAI = FakeChatOpenAI
    monkeypatch.setitem(sys.modules, "langchain_openai", adapter)
    registry.chat(
        "fireworks_deepseek-v4p1-flash",
        "fireworks_primary",
    )

    assert captured["model"] == "accounts/fireworks/models/deepseek-v4p1-flash"
    assert captured["extra_body"] == {
        "reasoning_effort": "none",
        "chat_template_kwargs": {"enable_thinking": False},
    }


# Regression case: local ollama connection requires no api key.
def test_local_ollama_connection_requires_no_api_key(monkeypatch) -> None:
    registry = _ollama_registry()
    assert registry.configured_connection("ollama_local") is True


# Regression case: chat ollama translates provider neutral options.
def test_chat_ollama_translates_provider_neutral_options(monkeypatch) -> None:
    registry = _ollama_registry()
    captured = {}

    class FakeChatOllama:
        # Initialize FakeChatOllama from the supplied settings and collaborators.
        def __init__(self, **kwargs):
            captured.update(kwargs)

    module = ModuleType("langchain_ollama")
    module.ChatOllama = FakeChatOllama
    monkeypatch.setitem(sys.modules, "langchain_ollama", module)

    registry.chat(
        "ollama_qwen3_14b",
        "ollama_local",
        options={"max_tokens": 1234, "timeout": 17, "max_retries": 0},
    )

    assert captured["model"] == "qwen3:14b"
    assert captured["base_url"] == "http://192.168.10.111:11434"
    assert captured["num_predict"] == 1234
    assert captured["client_kwargs"]["timeout"] == 17.0
    assert "max_tokens" not in captured
    assert "max_retries" not in captured


# Regression case: google interactions json uses native interactions.
def test_google_interactions_json_uses_native_interactions(monkeypatch, caplog) -> None:
    registry = _google_registry()
    registry.llm_logging = LLMLoggingSettings(verbosity="full")
    caplog.set_level("INFO", logger="nerdush.llm")
    captured = {}

    class FakeInteractions:
        # Create the requested value.
        def create(self, **kwargs):
            captured["request"] = kwargs
            return SimpleNamespace(
                status="completed",
                output_text='{"mutations": []}',
                usage=SimpleNamespace(
                    model_dump=lambda **kwargs: {
                        "total_input_tokens": 10,
                        "total_output_tokens": 4,
                    }
                ),
            )

    class FakeClient:
        # Initialize FakeClient from the supplied settings and collaborators.
        def __init__(self, *, api_key, http_options):
            captured["api_key"] = api_key
            captured["http_options"] = http_options
            self.interactions = FakeInteractions()

        # Close the requested value.
        def close(self):
            captured["closed"] = True

    google_module = ModuleType("google")
    genai_module = ModuleType("google.genai")
    genai_module.Client = FakeClient
    google_module.genai = genai_module
    monkeypatch.setitem(sys.modules, "google", google_module)
    monkeypatch.setitem(sys.modules, "google.genai", genai_module)

    schema = {
        "type": "object",
        "properties": {"mutations": {"type": "array", "items": {"type": "string"}}},
        "required": ["mutations"],
    }
    result = asyncio.run(
        registry.google_interactions_json(
            "gemini_31_pro",
            "gemini_primary",
            input_text='{"evidence": []}',
            system_instruction="Synthesize state.",
            response_schema=schema,
            options={
                "timeout": 17,
                "max_retries": 0,
                "max_tokens": 1234,
                "thinking_level": "high",
            },
            log_profile="semantic_synthesizer:test",
        )
    )

    assert result == '{"mutations": []}'
    assert captured["api_key"] == "test-gemini-key"
    assert captured["http_options"]["timeout"] == 17_000
    assert captured["http_options"]["retry_options"] == {"attempts": 1}
    assert captured["request"]["generation_config"] == {
        "thinking_level": "high",
        "max_output_tokens": 1234,
    }
    assert captured["request"]["response_format"]["schema"] == schema
    assert captured["request"]["store"] is False
    assert captured["closed"] is True
    logged = next(json.loads(record.message) for record in caplog.records
                  if record.name == "nerdush.llm" and json.loads(record.message)["event"] == "llm_start")
    assert logged["invocation_params"]["response_format"] == captured["request"]["response_format"]
    assert logged["invocation_params"]["generation_config"] == captured["request"]["generation_config"]
    assert logged["messages"][0][0]["content"] == captured["request"]["system_instruction"]
    assert logged["messages"][0][1]["content"] == captured["request"]["input"]


# Regression case: google interactions json rejects incomplete output.
def test_google_interactions_json_rejects_incomplete_output(monkeypatch, caplog) -> None:
    registry = _google_registry()

    class FakeInteractions:
        # Create the requested value.
        def create(self, **kwargs):
            return SimpleNamespace(
                status="incomplete",
                output_text='{"mutations": [{"section": "decisions"',
                usage=SimpleNamespace(
                    model_dump=lambda **kwargs: {
                        "total_output_tokens": 150,
                        "total_thought_tokens": 3932,
                    }
                ),
            )

    class FakeClient:
        # Initialize FakeClient from the supplied settings and collaborators.
        def __init__(self, *, api_key, http_options):
            self.interactions = FakeInteractions()

        # Close the requested value.
        def close(self):
            pass

    google_module = ModuleType("google")
    genai_module = ModuleType("google.genai")
    genai_module.Client = FakeClient
    google_module.genai = genai_module
    monkeypatch.setitem(sys.modules, "google", google_module)
    monkeypatch.setitem(sys.modules, "google.genai", genai_module)

    caplog.set_level("ERROR", logger="nerdush.llm")
    with pytest.raises(GeminiInteractionStatusError, match="status=incomplete"):
        asyncio.run(
            registry.google_interactions_json(
                "gemini_31_pro",
                "gemini_primary",
                input_text='{"evidence": []}',
                system_instruction="Synthesize state.",
                response_schema={
                    "type": "object",
                    "properties": {"mutations": {"type": "array"}},
                    "required": ["mutations"],
                },
                options={"max_tokens": 16_384},
            )
        )

    events = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "nerdush.llm" and record.levelname == "ERROR"
    ]
    assert events[-1]["interaction_status"] == "incomplete"
    assert events[-1]["max_output_tokens"] == 16_384
