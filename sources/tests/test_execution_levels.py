"""Main executor policy and provider compatibility, without paid model calls."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from nerdush.agent.e0_core import E0Nodes
from nerdush.config import load_settings
from nerdush.models import ModelRegistry


@pytest.fixture
def registry(monkeypatch):
    """Load the operator policy with fake credentials for candidate resolution."""
    for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "FIREWORKS_API_KEY",
                 "NERDUSH_TELEGRAM_BOT_TOKEN"):
        monkeypatch.setenv(name, "test-placeholder")
    settings = load_settings(Path(__file__).parents[1] / "config.yml")
    return settings, ModelRegistry(settings.llm.connections, settings.llm.models,
                                   settings.llm.defaults)


def test_stage_assignments_and_disabled_switches(registry):
    """Assignments change while every previously disabled feature stays off."""
    settings, models = registry
    broker = settings.agent.context_broker
    assert broker.classifier_models == ["gemini_38_flash", "openai_gpt6_luna",
                                        "fireworks_deepseek-v4p1-flash"]
    assert not broker.classifier_enabled
    assert not broker.semantic_cache.enabled
    assert not broker.semantic_cache.background_validation_enabled
    assert not settings.llm.chat_warmup.enabled
    assert not settings.llm.embedding_warmup.enabled
    assert not settings.agent.conversation_segments.session_passport.enabled
    assert not models.defaults.level_routing_enabled
    assert settings.agent.conversation_segments.segment_summary.models == [
        "openai_gpt6_luna", "gemini_38_flash", "fireworks_deepseek-v4p1-flash"]
    assert not hasattr(settings.agent, "delegation")


@pytest.mark.parametrize("level, primary, reserve, third", [
    ("E0", "openai_gpt6_luna", "gemini_38_flash", "fireworks_deepseek-v4p1-flash"),
    ("E1", "openai_gpt61_sol", "gemini_38_flash_thinking", "fireworks_deepseek-v4p1-flash_thinking"),
    ("E2", "openai_gpt6_astra", "gemini_31_pro", "fireworks_deepseek_v4_pro_0813"),
])
def test_execution_policy_binds_level_models_to_matching_prompt(registry, level, primary, reserve, third):
    """A level selects one full failover pipeline with its own stable instructions."""
    _, models = registry
    nodes = SimpleNamespace(models=models, system_prompt=models.defaults.system_prompt)
    state = {"request_understanding": {"conversation_level": level}}
    # Disabled routing cannot escalate even if an old cached interpretation says E2.
    selected, _, prompt = E0Nodes._execution_policy(nodes, state)
    assert selected == "E0"
    assert "# Nerdush E0" in prompt
    models.defaults.level_routing_enabled = True
    selected, candidates, prompt = E0Nodes._execution_policy(nodes, state)
    assert selected == level
    assert [candidate.model_name for candidate in candidates] == [primary, reserve, third]
    assert f"# Nerdush {level}" in prompt
    assert prompt.count("# Nerdush answer contract") == 1


@pytest.mark.parametrize("profile", ["openai_gpt6_luna", "openai_gpt61_sol", "openai_gpt6_astra"])
def test_gpt6_profiles_remove_incompatible_summary_overrides(registry, monkeypatch, profile):
    """Summary temperature is removed before SDK construction, not rejected remotely."""
    _, models = registry
    captured = {}
    def build(**kwargs):
        captured.update(kwargs["options"])
        return object()
    monkeypatch.setattr(models, "_build", build)
    models.chat(profile, options={"temperature": 0.0, "top_p": 1.0,
                                  "top_logprobs": 3, "max_tokens": 8192})
    assert not {"temperature", "top_p", "top_logprobs"} & captured.keys()
    assert captured["use_responses_api"] is True
    assert captured["max_tokens"] == 8192
