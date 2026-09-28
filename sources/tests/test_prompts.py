from pathlib import Path

import yaml
from nerdush.config import load_settings
from nerdush.prompts import render_prompt


# Regression case: render prompt builds markdown sections.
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


# Regression case: combined prompt is single yaml source.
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


# Regression case: prompt yaml has prompt root.
def test_prompt_yaml_has_prompt_root() -> None:
    root = Path(__file__).parents[1]
    payload = yaml.safe_load((root / "prompts" / "default.yml").read_text(encoding="utf-8"))
    assert isinstance(payload["prompt"], dict)


# Regression case: combined prompt requires compact default response formats.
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


# Regression case: fireworks reasoning is explicit not inferred.
def test_fireworks_reasoning_is_explicit_not_inferred(monkeypatch) -> None:
    # DeepSeek V4 promotes "low" to "high", so the non-thinking profile uses
    # explicit provider-native switches while the deep-analysis profile asks
    # for "high" directly.
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-fireworks-key")
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    root = Path(__file__).parents[1]
    settings = load_settings(root / "config.yml")
    deepseek_flash = settings.llm.models["fireworks_deepseek-v4p1-flash"].options
    deepseek_pro = settings.llm.models["fireworks_deepseek_v4_pro_0813"].options

    assert deepseek_flash["extra_body"] == {
        "reasoning_effort": "none",
        "chat_template_kwargs": {"enable_thinking": False},
    }
    assert deepseek_flash["timeout"] == 120
    assert deepseek_pro["extra_body"] == {"reasoning_effort": "high"}
    assert deepseek_pro["timeout"] == 360
