import asyncio
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from pydantic import SecretStr

from nerdush.config import (
    ConnectionSettings,
    LLMDefaults,
    ModelDefinition,
    load_settings,
)
from nerdush.models import ModelRegistry
from nerdush.models.registry import GeminiInteractionStatusError


def _config_path() -> Path:
    root = Path(__file__).parents[1]
    runtime = root / "config.yml"
    return runtime if runtime.exists() else root / "config.example.yml"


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


def test_default_candidates_use_luna_then_deepseek_fallback(monkeypatch) -> None:
    registry = _registry(monkeypatch)
    candidates = registry.resolve_chat_candidates([], append_defaults=True)
    assert [candidate.label for candidate in candidates] == [
        "openai_gpt56_luna@openai_primary",
        "fireworks_deepseek_v4_flash_0731@fireworks_primary"
    ]


def test_nemotron_chat_passes_fireworks_reasoning_and_sampling_options(
    monkeypatch,
) -> None:
    registry = _registry(monkeypatch)
    captured = {}

    class FakeChatOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    import langchain_openai

    monkeypatch.setattr(langchain_openai, "ChatOpenAI", FakeChatOpenAI)
    registry.chat(
        "fireworks_nemotron_lightning_3p5_30b_a3b",
        "fireworks_primary",
    )

    assert captured["model"] == (
        "accounts/fireworks/models/nemotron-lightning-3p5-30b-a3b"
    )
    assert captured["temperature"] == 1.0
    assert captured["top_p"] == 0.95
    assert captured["extra_body"] == {
        "reasoning_effort": "low",
        "chat_template_kwargs": {"force_nonempty_content": True},
    }


def test_consultation_exposes_configured_profiles(monkeypatch) -> None:
    registry = _registry(monkeypatch)
    assert registry.consultation_profiles() == [
        "openai_gpt56_luna_high",
        "gemini_37_flash",
        "fireworks_minimax_m3",
        "fireworks_qwen3p7_plus",
        "fireworks_qwen38_max",
        "fireworks_deepseek_v4_pro_0813",
        "fireworks_kimi_k3",
        "openai_gpt56_terra",
        "openai_gpt56_sol",
    ]


def test_local_ollama_connection_requires_no_api_key(monkeypatch) -> None:
    registry = _ollama_registry()
    assert registry.configured_connection("ollama_local") is True


def test_chat_ollama_translates_provider_neutral_options(monkeypatch) -> None:
    registry = _ollama_registry()
    captured = {}

    class FakeChatOllama:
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


def test_google_interactions_json_uses_native_interactions(monkeypatch) -> None:
    registry = _google_registry()
    captured = {}

    class FakeInteractions:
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
        def __init__(self, *, api_key, http_options):
            captured["api_key"] = api_key
            captured["http_options"] = http_options
            self.interactions = FakeInteractions()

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


def test_google_interactions_json_rejects_incomplete_output(monkeypatch, caplog) -> None:
    registry = _google_registry()

    class FakeInteractions:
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
        def __init__(self, *, api_key, http_options):
            self.interactions = FakeInteractions()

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