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


def test_fireworks_chat_candidates_use_low_reasoning(monkeypatch) -> None:
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-fireworks-key")
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    root = Path(__file__).parents[1]
    settings = load_settings(root / "config.yml")
    nemotron = settings.llm.models[
        "fireworks_nemotron_lightning_3p5_30b_a3b"
    ].options
    deepseek = settings.llm.models["fireworks_deepseek_v4_flash_0731"].options

    assert nemotron["extra_body"] == {
        "reasoning_effort": "low",
        "chat_template_kwargs": {"force_nonempty_content": True},
    }
    assert nemotron["temperature"] == 1.0
    assert nemotron["top_p"] == 0.95
    assert nemotron["timeout"] == 120
    assert deepseek["extra_body"] == {"reasoning_effort": "low"}
    assert deepseek["timeout"] == 120
