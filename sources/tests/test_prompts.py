from pathlib import Path

import yaml
from nerdush.config import load_settings
from nerdush.prompts import render_prompt


def test_render_prompt_builds_markdown_sections() -> None:
    rendered = render_prompt(
        {
            "title": "Combined",
            "sections": [
                {"heading": "Rules", "bullets": ["One", "Two"]},
            ],
        }
    )
    assert rendered.startswith("# Combined")
    assert "## Rules" in rendered
    assert "- One" in rendered


def test_combined_prompt_is_single_yaml_source(monkeypatch) -> None:
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    root = Path(__file__).parents[1]
    config_path = root / "config.yml"
    if not config_path.exists():
        config_path = root / "config.example.yml"
    settings = load_settings(config_path)
    prompt = settings.llm.defaults.system_prompt

    assert prompt.startswith("# Nerdush AI Combined Operating Prompt")
    assert "## Technical and incident-analysis behavior" in prompt
    assert "## Critical evaluation" in prompt
    assert "## Creative and literary behavior" in prompt
    assert "## Presentation adaptation" in prompt
    assert not (root / "routes").exists()
    assert not (root / "styles").exists()


def test_prompt_yaml_has_prompt_root() -> None:
    root = Path(__file__).parents[1]
    payload = yaml.safe_load((root / "prompts" / "default.yml").read_text(encoding="utf-8"))
    assert isinstance(payload["prompt"], dict)


def test_combined_prompt_requires_compact_default_response_formats(monkeypatch) -> None:
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    root = Path(__file__).parents[1]
    settings = load_settings(root / "config.yml")
    prompt = settings.llm.defaults.system_prompt

    assert "## Compact response policy" in prompt
    assert "Choose the smallest response format" in prompt
    assert "Finding:" in prompt
    assert "Missing evidence:" in prompt
    assert "Telegram is not a report surface" in prompt
    assert "roughly 1400 characters or less" in prompt
    assert "## Short monitoring status contract" in prompt
    assert "no more than 600 characters" in prompt
    assert "English\nUser: What happens with" in prompt
    assert "Hebrew\nUser: מה קרה" in prompt
    assert "Russian\nUser: Что случилось" in prompt
    assert "Spanish\nUser: ¿Qué pasa" in prompt
    assert "Portuguese\nUser: O que aconteceu" in prompt
    assert "## Single-host status-card parity contract" in prompt
    assert "sections=summary" in prompt
    assert "time_range_minutes=60" in prompt
    assert '"Show me what you know about host01"' in prompt
    assert "**Services:** **OK 41**" in prompt


def test_fireworks_reasoning_is_explicit_not_inferred(monkeypatch) -> None:
    # Was named _use_low_reasoning and asserted "low" for both models. Both
    # assumptions turned out wrong: Nemotron's "low" was silently ignored by
    # the nemotron_v3 reasoning parser (full, unbounded chain-of-thought ran
    # regardless -- confirmed live, it once burned an entire 2048-token
    # budget narrating the RequestUnderstanding JSON schema back to itself
    # for a five-word greeting and never reached an answer). DeepSeek V4's
    # "low" is silently promoted to "high" by Fireworks' own documented
    # per-model behavior (not a parser bug, just a coarser semantic than the
    # field name suggests). Each fix targets its own failure mode rather
    # than reusing the other's: Nemotron bypasses reasoning_effort entirely
    # via the native chat_template_kwargs the buggy translation was supposed
    # to produce; deepseek-v4p1-flash sets both, redundantly, since Fireworks
    # documents that an explicit chat_template_kwargs is preserved rather
    # than overwritten; deepseek_v4_pro_0813 (E3's deep-analysis candidate)
    # keeps full thinking, just written as "high" instead of a "low" that
    # only worked by accident.
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-fireworks-key")
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    root = Path(__file__).parents[1]
    settings = load_settings(root / "config.yml")
    nemotron = settings.llm.models[
        "fireworks_nemotron_lightning_3p5_30b_a3b"
    ].options
    deepseek_flash = settings.llm.models["fireworks_deepseek-v4p1-flash"].options
    deepseek_pro = settings.llm.models["fireworks_deepseek_v4_pro_0813"].options

    assert nemotron["extra_body"] == {
        "chat_template_kwargs": {"enable_thinking": False},
    }
    assert nemotron["temperature"] == 1.0
    assert nemotron["top_p"] == 0.95
    assert nemotron["timeout"] == 120
    assert deepseek_flash["extra_body"] == {
        "reasoning_effort": "none",
        "chat_template_kwargs": {"enable_thinking": False},
    }
    assert deepseek_flash["timeout"] == 120
    assert deepseek_pro["extra_body"] == {"reasoning_effort": "high"}
    assert deepseek_pro["timeout"] == 360
